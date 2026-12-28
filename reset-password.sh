#!/usr/bin/env sh
# Removes your own password and two-step sign-in of Zevs (Linux, macOS), for when they are forgotten or lost.
# Exchange keys, strategies and positions are not touched.
#   sh reset-password.sh
cd "$(dirname "$0")" || exit 1
ZEVS_ROOT=${ZEVS_ROOT:-$(pwd)}
ZEVS_INSTALL_LOAD_ONLY=1
. "$ZEVS_ROOT/install.sh"

start_zevs_again() { sh "$ZEVS_ROOT/start.sh"; }

reset_password() {
  echo "This removes your own password and two-step sign-in. Afterwards a page opens to choose a new password."
  echo "Your exchange keys, strategies and open positions stay as they are. You can always close a position on Bybit itself."
  read_answer "Remove the password and two-step sign-in? (yes/no)"
  if ! said_yes; then
    echo "Nothing was changed."
    return 0
  fi
  find_docker || stop_install "Docker is not installed." "Run sh install.sh first."
  start_engine "Docker is running." "Starting Docker. If Docker Desktop opens a window, answer there."
  volumes=$(ask_docker volume ls -q --filter "$OWN_LABEL") || stop_install "Docker did not say whether Zevs is installed." "Check that Docker is running, then try again."
  case "$volumes" in
    *zevs_free_platform_data*) ;;
    *)
      say "There is nothing to reset: Zevs stores nothing on this computer."
      return 0
      ;;
  esac
  api=$(image_names | grep '/zevs-api:' | head -n 1)
  [ -n "$api" ] || stop_install "The program of Zevs was not found in this folder." "Run this in the folder of Zevs; sh install.sh repairs it."
  run_docker run --rm --network none --pull never -v zevs_free_platform_data:/d --entrypoint python "$api" -m platform_api.sign_in reset /d ||
    stop_install "The password could not be removed." "Check that Docker is running and that the disk has free space, then try again. sh install.sh repairs a broken installation."
  port=$(web_port)
  if ! web_up "$port"; then
    say "Starting Zevs."
    start_zevs_again
    return
  fi
  show_first_page "$port" || say "Run sh start.sh: it opens the page where you choose a password."
}

if [ "${ZEVS_RESET_LOAD_ONLY:-}" != 1 ]; then
  reset_password
fi
