#!/usr/bin/env sh
# Installs, repairs, updates or starts Zevs on Linux and macOS. Safe to run again: it never deletes strategies,
# data or keys.
#   sh install.sh
# start.sh, uninstall.sh and the tests load the functions with ZEVS_INSTALL_LOAD_ONLY=1.

ROOT=${ZEVS_ROOT:-$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)}
LOG="$ROOT/zevs-install.log"
STATE="$ROOT/zevs-install.state"
TERMS_URL="https://www.docker.com/legal/docker-subscription-service-agreement/"
MAC_PAGE="https://docs.docker.com/desktop/setup/install/mac-install/"
# The computer's memory for each way. "download": ready-made images, the normal way. "build": compile them here.
MIN_MEMORY_GB_DOWNLOAD=8
MIN_MEMORY_GB_BUILD=16
# What Docker itself must have (Docker Desktop normally gets half of the computer's memory).
MIN_DOCKER_MEMORY_GB_DOWNLOAD=4
MIN_DOCKER_MEMORY_GB_BUILD=12
FULL_FORECAST_GB=5.5
MIN_DISK_GB_DOWNLOAD=10
MIN_DISK_GB_BUILD=30
DOWNLOAD_SIZE="about 600 MB"
BUILD_TIME="1 to 2 hours"
# Fixed image digests of a release (tools/publish_images.py writes the first file; the second is the copy in use).
LOCK="$ROOT/images.lock.yml"
PINS_NAME="docker-compose.images.yml"
PINS="$ROOT/$PINS_NAME"
OWN_LABEL="label=com.docker.compose.project=zevs-free"
FOLDER_FORMAT='{{.Label `com.docker.compose.project.working_dir`}}'
NEW_KEYS_WORD="NEW KEYS"
ENGINE_WAIT_SECONDS=300
WEB_WAIT_SECONDS=300
NODE_WAIT_SECONDS=180
SERVICES="node node-mainnet"
OVERRIDE_NAMES="compose.override.yml compose.override.yaml docker-compose.override.yml docker-compose.override.yaml"
# Values the installer works out from what Docker has; it marks the ones it set, so that it can change them again.
SIZED_NAMES="FORECASTER_BATCH_WORKERS FORECASTER_CPUS BACKTESTER_CPUS BACKTESTER_MEM FORECASTER_MEM PREMIUM_LAB_CPUS PREMIUM_LAB_MEM"
MARKER="# installer-set "
pins_saved=no
up_begun=no
existing=no
new_keys_confirmed=no
built=no
nodes_before=""
asked=no

say() {
  printf '%s\n' "$1"
  printf '%s  %s\n' "$(date +%Y-%m-%dT%H:%M:%S)" "$1" >>"$LOG"
}

# stop_install "what happened" "what to do"
stop_install() {
  restore_pins
  echo
  say "Stopped: $1"
  say "What to do: $2"
  echo "Log: $LOG"
  # the nodes may be replaced already: whether their strategies run is said last
  if [ "$up_begun" = yes ]; then
    up_begun=no
    echo
    check_returned
  fi
  exit 1
}

version() { head -n 1 "$ROOT/VERSION" | tr -d '\r'; }
# The version of the ready-made images. A release that only changes the Windows setup keeps those of an earlier one.
images_version() { head -n 1 "$ROOT/IMAGES_VERSION" | tr -d '\r'; }

# ------------------------------------------------------------------ what the computer has
os_name() { uname -s; }
is_64bit() { case "$(uname -m)" in x86_64 | amd64 | arm64 | aarch64) return 0 ;; *) return 1 ;; esac; }
arm_processor() { case "$(uname -m)" in arm64 | aarch64) return 0 ;; *) return 1 ;; esac; }
memory_gb() {
  if [ "$(os_name)" = Darwin ]; then
    echo $(($(sysctl -n hw.memsize) / 1073741824))
  else
    awk '/^MemTotal:/ { printf "%d", $2 / 1048576 + 0.5 }' /proc/meminfo
  fi
}
free_disk_gb() {
  dir=/var/lib/docker
  [ -d "$dir" ] || dir=$HOME
  df -Pk "$dir" | awk 'NR == 2 { printf "%d", $4 / 1048576 }'
}
port_free() {
  if command -v lsof >/dev/null 2>&1; then
    ! lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1
  elif command -v ss >/dev/null 2>&1; then
    [ -z "$(ss -ltnH "sport = :$1" 2>/dev/null)" ]
  else
    return 0 # no tool to look with: docker reports a used port itself
  fi
}

# ------------------------------------------------------------------ programs (the tests replace these)
have() { command -v "$1" >/dev/null 2>&1; }
find_docker() { have docker; }
docker_running() { docker info >/dev/null 2>&1; }
# Why docker does not answer (used to recognise missing rights).
docker_complaint() { docker info 2>&1 >/dev/null; }
# Asks Docker something; fails when Docker answered with an error.
ask_docker() { docker "$@" 2>/dev/null; }
# Runs docker, copies its output to the screen and the log, returns docker's exit code.
run_docker() {
  status_file="$ROOT/.docker-status"
  DOCKER_OUTPUT="$ROOT/.docker-output"
  { docker "$@" 2>&1; echo $? >"$status_file"; } | tee "$DOCKER_OUTPUT"
  cat "$DOCKER_OUTPUT" >>"$LOG"
  status=$(cat "$status_file")
  rm -f "$status_file"
  return "$status"
}
# Downloads the images. Not copied to the log, so that Docker shows its progress bars.
pull_images() { docker compose --profile forecast pull; }
start_docker() {
  if [ "$(os_name)" = Darwin ]; then
    open -a Docker
  else
    # Docker Desktop for Linux runs as a user service; the Docker Engine needs root and is left to the person.
    systemctl --user start docker-desktop >/dev/null 2>&1
  fi
}
brew_install_docker() { brew install --cask docker-desktop; }
open_page() {
  if [ "$(os_name)" = Darwin ]; then
    open "$1" >/dev/null 2>&1
  elif have xdg-open; then
    xdg-open "$1" >/dev/null 2>&1
  else
    return 1
  fi
}
# Opens the page with a one-time link while no own password was chosen; fails when there is none to give. The link
# never goes into the log, and it is shown only when no browser can be opened.
show_first_page() {
  value=$(ask_docker compose exec -T platform-api python -m platform_api.sign_in first-link) || return 1
  value=$(printf '%s' "$value" | tr -d '\r')
  case "$value" in *[!A-Za-z0-9_-]*) return 1 ;; esac
  [ "${#value}" -eq 43 ] || return 1
  link="http://127.0.0.1:$1/welcome#once=$value"
  say "   Choose your own password on the page that opens. The link works once, for 10 minutes."
  open_page "$link" || echo "No browser could be opened. Open this address yourself: $link"
}
read_answer() {
  printf '%s ' "$1"
  answer=""
  read -r answer || answer=""
}
wait_seconds() { sleep "$1"; }
web_up() {
  if have curl; then
    curl -fsS -m 5 "http://127.0.0.1:$1/api/health" >/dev/null 2>&1
  else
    wget -q -T 5 -O /dev/null "http://127.0.0.1:$1/api/health"
  fi
}
initialize_env() { sh "$ROOT/start.sh" env checked; }

said_yes() { case "$answer" in y | Y | yes | Yes | YES) return 0 ;; *) return 1 ;; esac; }

# ------------------------------------------------------------------ the file .env
# env_value NAME [folder]
env_value() {
  [ -f "${2:-$ROOT}/.env" ] || return 0
  sed -n "s/^$1=//p" "${2:-$ROOT}/.env" | head -n 1 | tr -d '\r'
}
# A file is never emptied and then filled: the new content is written next to it, checked and only then put in
# its place. A full disk or a break leaves the old file as it was.
# copy_file from to
copy_file() {
  if [ ! -d "$2.new" ] && cp "$1" "$2.new" && [ "$(cat "$1")" = "$(cat "$2.new")" ] && mv -f "$2.new" "$2"; then
    return 0
  fi
  rm -f "$2.new" 2>/dev/null
  return 1
}

# set_env_value NAME value [mark]: writes the line NAME=value into .env; an empty value removes the line.
# "mark" notes that the installer set it. Fails, with .env unchanged, when it cannot be written.
set_env_value() {
  [ -f "$ROOT/.env" ] || return 0
  if [ -n "$2" ]; then
    marked=no
    ! grep -qxF "$MARKER$1=$2" "$ROOT/.env" || marked=mark
    [ "$(grep -c "^$1=" "$ROOT/.env")" != 1 ] || [ "$(env_value "$1")" != "$2" ] || [ "$marked" != "${3:-no}" ] || return 0
  else
    grep -q -e "^$1=" -e "^$MARKER$1=" "$ROOT/.env" || return 0
  fi
  if [ ! -d "$ROOT/.env.new" ] && (umask 077 && cp -p "$ROOT/.env" "$ROOT/.env.new") &&
    (
      umask 077
      grep -v -e "^$1=" -e "^$MARKER$1=" "$ROOT/.env"
      [ $? -le 1 ] || exit 1
      [ -n "$2" ] || exit 0
      [ -z "$3" ] || printf '%s\n' "$MARKER$1=$2" || exit 1
      printf '%s=%s\n' "$1" "$2"
    ) >"$ROOT/.env.new" &&
    [ "$(sed -e "/^$1=/d" -e "/^$MARKER$1=/d" "$ROOT/.env")" = "$(sed -e "/^$1=/d" -e "/^$MARKER$1=/d" "$ROOT/.env.new")" ] &&
    [ "$(sed -n "s/^$1=//p" "$ROOT/.env.new" | tr -d '\r')" = "$2" ] &&
    [ "$(sed -n '/^PLATFORM_SECRETS_KEY=/p' "$ROOT/.env")" = "$(sed -n '/^PLATFORM_SECRETS_KEY=/p' "$ROOT/.env.new")" ]; then
    chmod 600 "$ROOT/.env.new" 2>/dev/null || :
    ! mv -f "$ROOT/.env.new" "$ROOT/.env" || return 0
  fi
  rm -f "$ROOT/.env.new" 2>/dev/null
  return 1
}
env_write_failed() {
  stop_install "Could not write the file .env; it is unchanged." "Free some disk space, then run the installer again."
}

# At every run: a copied .env keeps the rights it was copied with.
protect_env() {
  [ -f "$ROOT/.env" ] || return 0
  chmod 600 "$ROOT/.env" 2>/dev/null || say "Other users of this computer may be able to read .env"
}

# ------------------------------------------------------------------ steps
web_port() {
  port=$(env_value PLATFORM_WEB_PORT | sed -n 's/^\([0-9][0-9]*\).*/\1/p')
  echo "${port:-3400}"
}

check_computer() {
  say "1 of 5: looking at this computer (nothing is changed yet)."
  case "$(os_name)" in
    Linux | Darwin) ;;
    *) stop_install "This installer is for Linux and macOS." "On Windows, double-click 'Install Zevs.cmd'." ;;
  esac
  is_64bit || stop_install "Zevs needs a 64-bit computer." "Use a 64-bit computer."
  arm_processor || check_needs download
}

# Has this version been installed here before?
installed() { [ -f "$STATE" ] && [ "$(head -n 1 "$STATE" | tr -d '\r')" = "installed $(version)" ]; }

# Were the images of this version installed here before? A line "images X" of the state file names them when
# they are not those of the installed version.
same_images() {
  [ -f "$STATE" ] || return 1
  had=$(head -n 1 "$STATE" | tr -d '\r' | sed -n 's/^installed //p')
  [ -n "$had" ] || return 1
  named=$(tr -d '\r' <"$STATE" | sed -n 's/^images //p')
  [ "${named:-$had}" = "$(images_version)" ]
}

# The computer's memory and free disk for the way that is about to be taken.
check_needs() {
  what="Zevs"
  least=$MIN_MEMORY_GB_DOWNLOAD
  need=$MIN_DISK_GB_DOWNLOAD
  if [ "$1" = build ]; then
    what="building Zevs here"
    least=$MIN_MEMORY_GB_BUILD
    need=$MIN_DISK_GB_BUILD
  fi
  memory=$(memory_gb)
  [ "$memory" -ge "$least" ] || stop_install "This computer has $memory GB of memory; $what needs a computer with at least $least GB." "Use a computer with more memory."
  disk=$(free_disk_gb)
  if ! same_images && [ "$disk" -lt "$need" ]; then
    stop_install "There are $disk GB free on the disk; $what needs about $need GB." "Free some space, then run the installer again."
  fi
}

# "bytes processors", or nothing
docker_figures() { ask_docker info --format '{{.MemTotal}} {{.NCPU}}' | head -n 1; }

check_docker_memory() {
  figures=$(docker_figures)
  [ -n "$figures" ] || return 0
  least=$MIN_DOCKER_MEMORY_GB_DOWNLOAD
  what="Zevs"
  if [ "$1" = build ]; then
    least=$MIN_DOCKER_MEMORY_GB_BUILD
    what="building Zevs here"
  fi
  # Docker reports a little less than it was given
  has=$(echo "$figures" | awk '{ printf "%.1f", $1 / 1073741824 }')
  if ! awk -v has="$has" -v least="$least" 'BEGIN { exit !(has >= least - 0.7) }'; then
    stop_install "Docker has $has GB of memory; $what needs at least $least GB." "Give Docker more memory (Docker Desktop, Settings, Resources), or use a computer with more memory."
  fi
}

# What the installer wants to have in .env for the Docker there is ("" = no line). Docker refuses a container that
# asks for more processors than there are; with little memory the forecaster gets two batch workers instead of
# six and both large parts get lower memory limits.
# planned_value NAME "bytes processors"
planned_value() {
  echo "$2" | awk -v name="$1" -v full="$FULL_FORECAST_GB" '{
    small = $1 / 1073741824 < full
    if (name == "FORECASTER_BATCH_WORKERS" && small) print 2
    if (name == "FORECASTER_CPUS" && $2 >= 1 && $2 < 4) print $2
    if (name == "BACKTESTER_CPUS" && $2 == 1) print 1
    if (name == "BACKTESTER_MEM" && small) print "1536m"
    if (name == "FORECASTER_MEM" && small) print "2560m"
    if (name == "PREMIUM_LAB_CPUS" && $2 == 1) print 1
    if (name == "PREMIUM_LAB_MEM") {
      gb = $1 / 1073741824
      mb = int((gb - 6) * 1024); if (mb < 2048) mb = 2048; if (mb > 6144) mb = 6144
      print (gb < 7 ? "1g" : mb "m")
    }
  }'
}
# A value the person wrote is left alone.
own_value() {
  value=$(env_value "$1")
  [ -z "$value" ] || grep -qxF "$MARKER$1=$value" "$ROOT/.env"
}

set_processor_limits() {
  figures=$(docker_figures)
  [ -n "$(echo "$figures" | awk '{ print $2 }')" ] || return 0
  for name in $SIZED_NAMES; do
    own_value "$name" || continue
    set_env_value "$name" "$(planned_value "$name" "$figures")" mark || env_write_failed
  done
}


install_docker() {
  if find_docker; then
    say "2 of 5: Docker is installed."
    return 0
  fi
  say "2 of 5: Docker is not installed."
  if [ "$(os_name)" != Darwin ]; then
    distribution=$( (. /etc/os-release && echo "$ID") 2>/dev/null)
    case "$distribution" in
      ubuntu | debian | fedora | rhel | centos) page="https://docs.docker.com/engine/install/$distribution/" ;;
      *) page="https://docs.docker.com/engine/install/" ;;
    esac
    stop_install "Docker is not installed. This installer does not run scripts from the internet as root." "Follow Docker's instructions for your system, including the Compose plugin: $page , then run the installer again."
  fi
  echo
  echo "Zevs needs Docker Desktop, a free program for personal use and small companies."
  echo "Larger companies need a paid Docker subscription. Docker's terms: $TERMS_URL"
  echo "This installer does not accept them for you: Docker Desktop asks you when it starts."
  read_answer "Install Docker Desktop now? (yes/no)"
  said_yes || stop_install "Docker Desktop was not installed, as you chose." "Zevs cannot run without it. Run the installer again when you want to install it."
  if have brew; then
    say "   Installing Docker Desktop with Homebrew (it may ask for your password)."
    brew_install_docker || stop_install "Homebrew could not install Docker Desktop." "Install it from $MAC_PAGE , then run the installer again."
    echo docker-installed >"$STATE"
  else
    say "   Homebrew is not installed. Opening Docker's download page."
    open_page "$MAC_PAGE"
    read_answer "Install Docker Desktop from that page, start it once, then press Enter here"
  fi
}

check_rights() {
  case "$(docker_complaint)" in
    *"permission denied"*)
      stop_install "Your user may not use Docker." "Run: sudo usermod -aG docker \$USER , sign out and in again, then run the installer again."
      ;;
  esac
}

# start.sh uses it too, with words of its own.
start_engine() {
  if find_docker && docker_running; then
    say "${1:-3 of 5: Docker is running.}"
    return 0
  fi
  ! find_docker || check_rights
  # only Docker Desktop can be started from here: the Docker Engine of Linux needs root
  if start_docker || [ "$(os_name)" = Darwin ]; then
    say "${2:-3 of 5: starting Docker. Docker Desktop shows its terms in its own window the first time: read and answer there.}"
  else
    stop_install "Docker is not running." "Start it: sudo systemctl start docker , then run this again."
  fi
  waited=0
  while [ "$waited" -lt "$ENGINE_WAIT_SECONDS" ]; do
    wait_seconds 5
    waited=$((waited + 5))
    if find_docker && docker_running; then return 0; fi
  done
  stop_install "Docker did not start within $((ENGINE_WAIT_SECONDS / 60)) minutes." "Start Docker, finish what it asks, check that 'docker info' works for your user, then run the installer again."
}

# confirm_new_keys "what" "what to do"
confirm_new_keys() {
  say "   $1 $2"
  echo
  echo "To go on with new keys instead, type $NEW_KEYS_WORD."
  echo "Zevs can then no longer use the stored exchange keys; you must save them again."
  read_answer "Type $NEW_KEYS_WORD to go on with new keys, or press Enter to stop"
  [ "$answer" = "$NEW_KEYS_WORD" ] || stop_install "$1" "$2"
  new_keys_confirmed=yes
}

# The first folder of an existing installation that is not this one.
other_folder() {
  printf '%s\n' "$1" | while IFS= read -r folder; do
    folder=${folder%/}
    if [ -n "$folder" ] && [ "$folder" != "$ROOT" ]; then
      printf '%s\n' "$folder"
      break
    fi
  done
}

# A second folder must not take over an installation: its keys would not open what is stored.
check_installation() {
  unsaid="Docker did not say whether Zevs is installed already."
  volumes=$(ask_docker volume ls -q --filter "$OWN_LABEL") || stop_install "$unsaid" "Check that Docker is running, then try again."
  folders=$(ask_docker ps -a --filter "$OWN_LABEL" --format "$FOLDER_FORMAT") || stop_install "$unsaid" "Check that Docker is running, then try again."
  other=$(other_folder "$folders")
  [ -z "$volumes" ] || existing=yes
  if [ ! -f "$ROOT/.env" ]; then
    [ -n "$volumes" ] || return 0
    where="on this computer"
    [ -z "$other" ] || where="in $other"
    confirm_new_keys "Zevs is already installed $where." "Copy the file .env from the old folder into this folder, then run the installer again."
    return 0
  fi
  [ -n "$other" ] || return 0
  old=$(env_value PLATFORM_SECRETS_KEY "$other")
  if [ -n "$old" ] && [ "$old" != "$(env_value PLATFORM_SECRETS_KEY)" ]; then
    confirm_new_keys "Zevs was installed from $other, and the file .env here has other keys." "Copy the file .env from there into this folder, then run the installer again."
    return 0
  fi
  say "   Zevs on this computer was installed from another folder: $other"
  read_answer "Go on from this folder? (yes/no)"
  said_yes || stop_install "Nothing was changed." "Use the folder $other, or run the installer here again and answer yes."
}

# images.lock.yml of another version (left over when a release was unpacked over an older one).
check_lock_version() {
  [ -f "$LOCK" ] || return 0
  if grep -E '^[[:space:]]+image: ' "$LOCK" | grep -qvF ":$(images_version)@sha256:"; then
    stop_install "images.lock.yml in this folder belongs to another version than $(version)." "Unpack the release into an empty folder, copy your .env into it and run the installer there."
  fi
}

target_node_image() {
  image=""
  if [ -f "$LOCK" ] && ! arm_processor; then
    image=$(sed -n 's|^[[:space:]]*image: \([^[:space:]]*/zevs-node:[^[:space:]]*\).*|\1|p' "$LOCK" | head -n 1)
  fi
  echo "${image:-ghcr.io/alertx1978/zevs-node:$(images_version)}"
}

# The files the next `up` of the installer reads, in order: the fixed images come last and win.
own_files() {
  for own in $OVERRIDE_NAMES; do
    [ ! -f "$ROOT/$own" ] || echo "$own"
  done
}
next_files() {
  echo docker-compose.yml
  own_files
  [ ! -f "$LOCK" ] || arm_processor || built_here || echo images.lock.yml
}

# "id|settings hash|folder" of a running node, or nothing; fails when Docker did not say.
node_container() {
  rows=$(ask_docker ps --filter "$OWN_LABEL" --filter "label=com.docker.compose.service=$1" --format "{{.ID}}|{{.Label \`com.docker.compose.config-hash\`}}|$FOLDER_FORMAT") || return 1
  printf '%s\n' "$rows" | head -n 1
}

# The settings hash each node would have after `up`, as "service hash" lines.
# next_hashes installer|start
next_hashes() {
  (
    way=$1
    set -- compose
    if [ "$way" = installer ]; then
      for file in $(next_files); do set -- "$@" -f "$file"; done
    fi
    ask_docker "$@" config --hash node,node-mainnet
  )
}

# The strategies of a node, as deployment_report.py says them; fails when it cannot say. A strategy is loaded only
# when all its coins are.
deployments_of() {
  report=$(ask_docker exec "$1" python /app/deployment_report.py) || return 1
  report=$(printf '%s\n' "$report" | tr -d '\r')
  printf '%s\n' "$report" | grep -q '^report wanted=[0-9]* loaded=[0-9]*' || return 1
  printf '%s\n' "$report"
}

# join_names: "id name" lines -> "name, name"
join_names() { awk '{ sub(/^[^ ]* /, ""); line = line (NR > 1 ? ", " : "") $0 } END { print line }'; }

# Compose makes a node again when its settings hash differs: strategies stop. Ask before anything is changed or
# downloaded. Also notes what runs now, for check_returned. Used by the installer and by start.
# check_running_strategies installer|start
check_running_strategies() {
  nodes_before=""
  asked=no
  hashes=""
  asked_hashes=no
  change=no
  unknown=no
  real=""
  for service in $SERVICES; do
    if ! row=$(node_container "$service"); then
      unknown=yes
      nodes_before="$nodes_before
$service|kind|unread"
      continue
    fi
    if [ -z "$row" ]; then
      [ "$existing" != yes ] || nodes_before="$nodes_before
$service|kind|absent"
      continue
    fi
    id=${row%%|*}
    rest=${row#*|}
    hash=${rest%%|*}
    folder=${rest#*|}
    if [ "$asked_hashes" = no ]; then
      hashes=$(next_hashes "$1" | tr -d '\r')
      asked_hashes=yes
    fi
    next=$(printf '%s\n' "$hashes" | sed -n "s/^$service //p")
    again=yes
    if [ -z "$next" ]; then
      unknown=yes
    elif [ "$next" = "$hash" ] && [ "${folder%/}" = "$ROOT" ]; then
      again=no
    fi
    found=""
    if found=$(deployments_of "$id"); then
      nodes_before="$nodes_before
$service|kind|read
$(printf '%s\n' "$found" | sed -n -e "s/^loaded /$service|loaded|/p" -e "s/^missing /$service|missing|/p")"
    else
      nodes_before="$nodes_before
$service|kind|unread"
    fi
    [ "$again" = yes ] || continue
    change=yes
    if [ -z "$found" ]; then
      unknown=yes
    elif [ "$service" = node-mainnet ] && ! printf '%s\n' "$found" | grep -q '^report wanted=0 '; then
      real=$(printf '%s\n' "$found" | sed -n -e 's/^loaded //p' -e 's/^missing //p' | join_names)
    fi
  done
  if [ "$change" = no ] && [ "$unknown" = no ]; then return 0; fi
  echo
  [ "$unknown" = no ] || say "The installer could not find out which strategies are running, also with real money."
  [ -z "$real" ] || say "A REAL-MONEY strategy (mainnet) is active: $real"
  does="The update"
  not="The update was not started, as you chose. Nothing was changed."
  later="Run the installer again when the strategies may stop."
  if [ "$1" = start ]; then
    does="Starting it again"
    not="Zevs was not started again, as you chose. Nothing was changed."
    later="Run sh start.sh again when the strategies may stop."
  fi
  asked=yes
  read_answer "Zevs is running. $does stops all strategies for some minutes. Open positions stay open on the exchange. Go on? (yes/no)"
  said_yes || stop_install "$not" "$later"
}

# before_of service loaded|missing: "id name" lines
before_of() { printf '%s\n' "$nodes_before" | sed -n "s/^$1|$2|//p"; }

# not_loaded "id name lines" "report": the lines whose strategy the report does not name as loaded
not_loaded() {
  printf '%s\n' "$1" | while read -r id name; do
    [ -n "$id" ] || continue
    printf '%s\n' "$2" | grep -q "^loaded $id " || printf '%s %s\n' "$id" "$name"
  done
}

# After `up`: do the nodes run what they ran before? Says it also when that cannot be found out.
check_returned() {
  good=yes
  [ -z "$nodes_before" ] || say "Looking whether your strategies run again (up to 3 minutes for each part). Leave this window open."
  for service in $SERVICES; do
    kind=$(before_of "$service" kind)
    [ -n "$kind" ] || continue
    name=paper
    [ "$service" != node-mainnet ] || name=real-money
    found=""
    gone=no
    waited=0
    while [ "$waited" -lt "$NODE_WAIT_SECONDS" ]; do
      found=""
      gone=no
      if row=$(node_container "$service"); then
        if [ -z "$row" ]; then
          gone=yes
        elif found=$(deployments_of "${row%%|*}"); then
          if [ -z "$(not_loaded "$(before_of "$service" loaded)" "$found")" ]; then
            if [ "$kind" = read ] || ! printf '%s\n' "$found" | grep -q '^missing '; then break; fi
          fi
        else
          found=""
        fi
      fi
      wait_seconds 5
      waited=$((waited + 5))
    done
    if [ -z "$found" ]; then
      if [ "$gone" = yes ]; then
        say "ATTENTION: the $name node did not come back. Its strategies are NOT running."
      else
        say "Could not find out whether the $name node runs its strategies again: open Monitor and look."
      fi
      good=no
      continue
    fi
    lost=$(not_loaded "$(before_of "$service" loaded)" "$found" | join_names)
    if [ -n "$lost" ]; then
      say "ATTENTION: the $name node no longer runs: $lost"
      good=no
    fi
    # without a question nothing was made again: right after a restart a node may only be coming up
    [ "$kind" != unread ] || [ "$asked" != yes ] || say "What the $name node ran before could not be read: open Monitor and look."
    missing=$(printf '%s\n' "$found" | sed -n 's/^missing //p' | join_names)
    if [ "$kind" != read ] && [ -n "$missing" ]; then
      say "ATTENTION: not running on the $name node: $missing"
      good=no
    fi
    never=$(not_loaded "$(before_of "$service" missing)" "$found" | join_names)
    [ -z "$never" ] || say "Note: already before the update the $name node did not run: $never"
  done
  [ "$good" = yes ] || say "Open Monitor now and check the open positions on the exchange."
  [ "$good" = yes ]
}

check_tools() {
  ask_docker compose version >/dev/null || stop_install "Docker's Compose plugin is missing." "Install Docker's Compose plugin ( https://docs.docker.com/compose/install/ ), then run the installer again."
}

# The files compose reads, written into .env so that every later start uses the same ones. The person's own
# override file stays in use; the fixed images come last and win.
# set_compose_files yes|no   (with the fixed images or not)
set_compose_files() {
  files=""
  if [ "$1" = yes ]; then
    files=docker-compose.yml
    for own in $(own_files); do files="$files;$own"; done
    files="$files;$PINS_NAME"
  fi
  old=$(env_value COMPOSE_FILE)
  [ "$1" != yes ] || set_env_value COMPOSE_PATH_SEPARATOR ";" || env_write_failed
  set_env_value COMPOSE_FILE "$files" || env_write_failed
  [ "$1" = yes ] || set_env_value COMPOSE_PATH_SEPARATOR "" || env_write_failed
  if [ -n "$old" ] && [ "$old" != "$files" ] &&
    ! printf '%s\n' "$old" | grep -Eq '^docker-compose\.yml(;(docker-)?compose\.override\.ya?ml)*;docker-compose\.images\.yml$'; then
    say "   COMPOSE_FILE in .env was replaced; it was: $old"
  fi
}
remove_pins() {
  set_compose_files no
  rm -f "$PINS"
}
set_pins() {
  if [ ! -f "$LOCK" ]; then
    say "   This is a test release without fixed image digests; using the version tags."
    remove_pins
    return 0
  fi
  copy_file "$LOCK" "$PINS" || stop_install "Could not write $PINS_NAME; nothing was replaced." "Free some disk space, then run the installer again."
  set_compose_files yes
}
# The digests and the settings in use before this run, to put back if the run fails.
save_pins() {
  rm -f "$PINS.old"
  [ ! -f "$PINS" ] || copy_file "$PINS" "$PINS.old" || stop_install "Could not write a copy of $PINS_NAME." "Free some disk space, then run the installer again."
  old_files=$(env_value COMPOSE_FILE)
  old_separator=$(env_value COMPOSE_PATH_SEPARATOR)
  pins_saved=yes
}
restore_pins() {
  [ "$pins_saved" = yes ] || return 0
  pins_saved=no
  [ ! -f "$PINS.old" ] || mv -f "$PINS.old" "$PINS"
  if set_env_value COMPOSE_PATH_SEPARATOR "$old_separator" && set_env_value COMPOSE_FILE "$old_files"; then
    case "$old_files" in *"$PINS_NAME"*) ;; *) rm -f "$PINS" ;; esac
  else
    say "Note: the earlier settings could not be put back. Free some disk space and run the installer again."
  fi
}
keep_pins() {
  pins_saved=no
  rm -f "$PINS.old"
}
# Line 2 of the state file: the images of this installed version were built here.
built_here() { same_images && [ "$(sed -n 2p "$STATE" | tr -d '\r')" = built ]; }

image_names() { ask_docker compose --profile forecast config --images; }
images_present() {
  names=$(image_names) || return 1
  [ -n "$names" ] || return 1
  for name in $names; do
    ask_docker image inspect --format '{{.Id}}' "$name" >/dev/null || return 1
  done
}

check_config() {
  ask_docker compose config -q >/dev/null || stop_install "Docker cannot read the settings: the file .env (or an override file of yours) is broken." "Put your copy of .env back (do not delete it, it holds your keys), then run the installer again."
}

stop_after_docker_error() {
  output=$(cat "${DOCKER_OUTPUT:-/dev/null}" 2>/dev/null)
  case "$output" in
    *"Pool overlaps"* | *"networks have overlapping"*)
      stop_install "The network address Zevs uses is taken by another Docker network." "Write other addresses into .env: PLATFORM_NETWORK_SUBNET=172.31.77.0/24, PLATFORM_NETWORK_IP_RANGE=172.31.77.128/25 and PLATFORM_WEB_IP=172.31.77.10, then run the installer again."
      ;;
    *"port is already allocated"* | *"address already in use"* | *"ports are not available"*)
      stop_install "Another program uses the port of Zevs." "Write another number after PLATFORM_WEB_PORT= in the file .env, then run the installer again."
      ;;
    *unhealthy* | *"dependency failed to start"*)
      stop_install "A part of Zevs started but did not become healthy." "Read the lines above. 'docker compose logs' in this folder says more. Then run the installer again."
      ;;
  esac
  stop_install "Docker stopped with an error." "Read Docker's lines above (they are also in the log), then run the installer again; finished parts are kept."
}

docker_step() {
  run_docker "$@" || stop_after_docker_error
}

# confirm_build "why" "what to do after no"
confirm_build() {
  say "   $1"
  echo
  echo "Zevs can build the images on this computer instead. That takes $BUILD_TIME and needs a computer"
  echo "with at least $MIN_MEMORY_GB_BUILD GB of memory, $MIN_DOCKER_MEMORY_GB_BUILD GB of it for Docker, and $MIN_DISK_GB_BUILD GB of free disk."
  read_answer "Build here now? (yes/no)"
  if ! said_yes; then
    before=""
    [ ! -f "$STATE" ] || before=$(head -n 1 "$STATE" | tr -d '\r' | sed -n 's/^installed //p')
    [ -z "$before" ] || stop_install "The update was not made. Version $before keeps running." "$2"
    stop_install "Zevs was not installed: there are no images, and you chose not to build them." "$2"
  fi
}

# Gets the images: they are on the disk already, or are downloaded, or are built here if the person says so.
get_images() {
  save_pins
  built=no
  if ! arm_processor && built_here; then
    # built here earlier: the digests of the release are not the images on this computer
    remove_pins
    if images_present; then
      built=yes
      say "4 of 5: the images of version $(images_version) were built here; nothing to download."
      return 0
    fi
  fi
  if arm_processor; then remove_pins; else set_pins; fi
  check_config
  if images_present; then
    say "4 of 5: the images of version $(images_version) are on this computer; nothing to download."
    return 0
  fi
  if arm_processor; then
    confirm_build "There are ready-made images for Intel and AMD processors only, and this computer has an ARM processor." "Run the installer again and answer yes to build here."
  else
    say "4 of 5: downloading Zevs ($DOWNLOAD_SIZE; less for an update)."
    pull_images && return 0
    code=$?
    ! same_images || stop_install "Images of this installed version are missing and the download did not work (code $code)." "Check the internet connection, then run the installer again."
    remove_pins
    confirm_build "The download did not work (code $code); Docker's messages are above." "Check the internet connection, then run the installer again; finished parts of the download are kept."
  fi
  check_needs build
  check_docker_memory build
  say "4 of 5: building Zevs here ($BUILD_TIME); do not close this window."
  docker_step compose --profile build build node-base
  docker_step compose build
  built=yes
}

newer() { [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -t . -k1,1n -k2,2n -k3,3n | tail -n 1)" = "$1" ]; }

# What is stored: the version that wrote the data (the database is only ever extended, an older Zevs must not open
# what a newer one wrote) and whether the key in .env opens the stored exchange keys. The program in the image
# compares; the key goes to it in the environment, never on the command line.
check_stored_data() {
  unsaid="The installer could not read the stored data."
  again="Check that Docker is running, then run the installer again."
  volumes=$(ask_docker volume ls -q --filter "$OWN_LABEL") || stop_install "$unsaid" "$again"
  case "$volumes" in
    *zevs_free_platform_data*) ;;
    *) return 0 ;;
  esac
  api=$(image_names | grep '/zevs-api:' | head -n 1)
  [ -n "$api" ] || stop_install "$unsaid" "$again"
  found=$(
    PLATFORM_SECRETS_KEY=$(env_value PLATFORM_SECRETS_KEY)
    PLATFORM_SECRETS_KEY_OLD=$(env_value PLATFORM_SECRETS_KEY_OLD)
    export PLATFORM_SECRETS_KEY PLATFORM_SECRETS_KEY_OLD
    ask_docker run --rm --network none -v zevs_free_platform_data:/d:ro -e PLATFORM_SECRETS_KEY -e PLATFORM_SECRETS_KEY_OLD --entrypoint python "$api" -m platform_api.key_fingerprint /d
  ) || stop_install "$unsaid" "$again"
  stored=$(printf '%s\n' "$found" | tr -d '\r' | sed -n 's/^version=//p')
  keys=$(printf '%s\n' "$found" | tr -d '\r' | sed -n 's/^keys=//p')
  case "$keys" in ok | other | none) ;; *) stored="" ;; esac
  [ -n "$stored" ] || stop_install "$unsaid" "$again"
  case "$stored" in
    [0-9]*.[0-9]*.[0-9]*)
      ! newer "$stored" "$(images_version)" || stop_install "The data on this computer was written by Zevs $stored, which is newer than this $(version)." "Install version $stored or a newer one."
      ;;
  esac
  if [ "$keys" = other ] && [ "$new_keys_confirmed" != yes ]; then
    confirm_new_keys "The file .env here does not open the stored exchange keys: they were saved with another PLATFORM_SECRETS_KEY." "Copy the file .env of the installation that saved them into this folder, then run the installer again."
  fi
  # without this no new keys could ever be saved; the old file is renamed, not deleted
  if [ "$keys" = other ]; then
    run_docker run --rm --network none -v zevs_free_platform_data:/d -v zevs_free_platform_secrets:/s --entrypoint python "$api" -m platform_api.key_fingerprint /d --put-aside /s ||
      stop_install "The old exchange keys could not be put aside." "$again"
    say "   The old exchange keys were put aside. Save your keys again in Settings."
  fi
}

# Strategy files of Premium: the API (uid 10001) writes here, and the person must be able to use them too.
prepare_exports() {
  mkdir -p "$ROOT/exports" || stop_install "The folder exports could not be created." "Check that you may write in this folder, then run the installer again."
  [ "$(os_name)" != Darwin ] || return 0
  api=$(image_names | grep '/zevs-api:' | head -n 1)
  run_docker run --rm --pull never --network none --user 0:0 --cap-drop ALL --cap-add CHOWN --cap-add FOWNER --cap-add FSETID -v "$ROOT/exports:/exports" --entrypoint sh "$api" -c "chown 10001:$(id -g) /exports && chmod 2770 /exports" ||
    say "   Note: the folder exports could not be prepared. Saving strategy files into it may not work."
}

build_and_start() {
  check_tools
  initialize_env >>"$LOG" || stop_install "The settings file .env could not be created." "Check that you may write in this folder."
  protect_env
  set_processor_limits
  port=$(web_port)
  if ! port_free "$port" && [ -z "$(ask_docker compose ps -q platform-web)" ]; then
    stop_install "Port $port is already used by another program." "Close that program, or write another number after PLATFORM_WEB_PORT= in the file .env, then run the installer again."
  fi
  get_images
  check_stored_data
  say "   Getting the forecast model (about 115 MB, once) and starting Zevs."
  run_docker compose --profile forecast run --rm forecaster-download || say "   Note: the forecast model could not be downloaded. Zevs runs without it; run the installer again later to get it."
  prepare_exports
  # from here on the new images are in use
  keep_pins
  up_begun=yes
  docker_step compose up -d --no-build
}

wait_web() {
  port=$(web_port)
  say "5 of 5: waiting for Zevs to answer."
  waited=0
  while [ "$waited" -lt "$WEB_WAIT_SECONDS" ]; do
    if web_up "$port"; then
      if ! { {
        echo "installed $(version)"
        [ "$built" != yes ] || echo built
        [ "$(images_version)" = "$(version)" ] || echo "images $(images_version)"
      } >"$STATE.new" && mv -f "$STATE.new" "$STATE"; }; then
        say "Note: zevs-install.state could not be written; sh start.sh needs it. Free some disk space and run the installer again."
      fi
      say "Zevs is running: http://127.0.0.1:$port"
      echo "Keep the file .env in this folder: without it the stored exchange keys cannot be read."
      show_first_page "$port" || open_page "http://127.0.0.1:$port" || :
      return 0
    fi
    wait_seconds 5
    waited=$((waited + 5))
  done
  stop_install "Zevs was started but does not answer." "Wait a minute and open http://127.0.0.1:$port ; if it stays away, run the installer again."
}

writable() {
  (: >"$ROOT/zevs-write-test") 2>/dev/null && rm -f "$ROOT/zevs-write-test"
}

main() {
  cd "$ROOT" || exit 1
  writable || {
    echo "Zevs cannot write in this folder. Move the whole folder to your home folder and try again."
    exit 1
  }
  check_computer
  install_docker
  start_engine
  check_lock_version
  check_docker_memory download
  check_installation
  check_running_strategies installer
  build_and_start
  wait_web
  check_returned
}

if [ "${ZEVS_INSTALL_LOAD_ONLY:-}" != 1 ]; then
  main
fi
