#!/usr/bin/env sh
# Stops Zevs. Your data is deleted only if you type the word asked for. Docker itself is not removed.
#   sh uninstall.sh
cd "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)" || exit 1
ZEVS_ROOT=${ZEVS_ROOT:-$(pwd)}
ZEVS_INSTALL_LOAD_ONLY=1
. "$ZEVS_ROOT/install.sh"

uninstall() {
  echo "This stops Zevs. Running strategies stop; open positions stay open on the exchange."
  folders=$(ask_docker ps -a --filter "$OWN_LABEL" --format "$FOLDER_FORMAT") || {
    echo "Docker did not answer. Start Docker and run this again."
    exit 1
  }
  other=$(other_folder "$folders")
  [ -z "$other" ] || echo "This Zevs was installed from another folder: $other"
  read_answer "Stop and remove Zevs? (yes/no)"
  said_yes || {
    echo "Nothing was changed."
    exit 0
  }
  echo "Your strategies, downloaded data, backtests, stored keys and Premium can be kept for a later install."
  read_answer "To delete them too, for good, type DELETE. To keep them, press Enter:"
  delete=$answer
  set -- compose --profile forecast --profile build down
  [ "$delete" != DELETE ] || set -- "$@" --volumes --rmi all
  # compose refuses even "down" while a required value is missing; without .env any text will do
  if [ ! -f .env ]; then
    export PLATFORM_PASSWORD=not-needed PLATFORM_SECRET_KEY=not-needed PLATFORM_SECRETS_KEY=not-needed REDIS_PASSWORD=not-needed
  fi
  run_docker "$@" || {
    echo "Docker stopped with an error; its lines are above. Start Docker and run this again."
    exit 1
  }
  if [ "$delete" = DELETE ]; then
    rm -f "$STATE"
    echo "Zevs and its data are removed. You can delete this folder."
  else
    echo "Zevs is removed; your data is kept."
    echo "Keep the file .env, without it the stored exchange keys cannot be read."
  fi
}

if [ "${ZEVS_UNINSTALL_LOAD_ONLY:-}" != 1 ]; then
  uninstall
fi
