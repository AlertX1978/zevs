#!/usr/bin/env sh
# Starts an installed Zevs (Linux, macOS); run the installer first. Safe to run again: an existing .env is kept.
#   sh start.sh
#   sh start.sh env      only create .env
cd "$(dirname "$0")" || exit 1
ZEVS_ROOT=${ZEVS_ROOT:-$(pwd)}
start_step=${1:-}
# "checked": the installer has already looked for an earlier installation
start_checked=${2:-}
ZEVS_INSTALL_LOAD_ONLY=1
. "$ZEVS_ROOT/install.sh"

random_b64url() {
  head -c "$1" /dev/urandom | base64 | tr -d '\n' | tr '+/' '-_'
}

set_secret() {
  sed "s|^$1=.*|$1=$2|" .env.new >.env.tmp && cat .env.tmp >.env.new && rm .env.tmp
}

# Written under another name first: a break leaves no half file that would be kept for ever.
new_env_file() {
  umask 077
  cp .env.example .env.new || return 1
  chmod 600 .env.new || :
  for pair in PLATFORM_PASSWORD:18 PLATFORM_SECRET_KEY:48 PLATFORM_SECRETS_KEY:32 REDIS_PASSWORD:30 FORECASTER_TOKEN:30; do
    value=$(random_b64url "${pair#*:}")
    [ -n "$value" ] || return 1
    set_secret "${pair%:*}" "$value" || return 1
  done
  mv .env.new .env || return 1
  echo "Created .env with new random secrets. Keep that file."
}

make_env() {
  [ -f .env ] && return 0
  new_env_file || stop_install "The settings file .env could not be created." "Check that you may write in this folder."
  [ ! -f "$PINS" ] || set_compose_files yes
}

# Start never updates, builds or downloads: it runs what the installer installed from this folder.
start_zevs() {
  if [ "$start_step" = env ] && [ "$start_checked" = checked ]; then
    make_env
    exit 0
  fi
  if ! find_docker; then
    stop_install "Docker is not installed." "Run sh install.sh first."
  fi
  # after a restart of the computer Docker is often not running yet
  start_engine "Docker is running." "Starting Docker. If Docker Desktop opens a window, answer there."
  if [ "$start_step" != env ] && ! installed; then
    stop_install "Version $(version) of Zevs was not installed from this folder." "Run sh install.sh first."
  fi
  # start makes no new keys for stored data: the installer asks for that and puts the old exchange keys aside
  if [ ! -f .env ]; then
    volumes=$(ask_docker volume ls -q --filter "$OWN_LABEL") || stop_install "Docker did not say whether Zevs is installed already." "Check that Docker is running, then try again."
    [ -z "$volumes" ] || stop_install "The file .env is missing." "Copy it back into this folder. If it is lost, run sh install.sh."
  fi
  check_installation
  make_env
  [ "$start_step" = env ] && exit 0

  protect_env
  existing=yes
  check_running_strategies start
  up_begun=yes
  docker_step compose up -d --no-build --pull never
  echo
  echo "Zevs is running: http://127.0.0.1:$(web_port)"
  returned=yes
  check_returned || returned=no
  # the browser opens only while no own password was chosen
  port=$(web_port)
  waited=0
  while [ "$waited" -lt "$WEB_WAIT_SECONDS" ] && ! web_up "$port"; do
    wait_seconds 5
    waited=$((waited + 5))
  done
  show_first_page "$port" || :
  [ "$returned" = yes ] || exit 1
}

if [ "${ZEVS_START_LOAD_ONLY:-}" != 1 ]; then
  start_zevs
fi
