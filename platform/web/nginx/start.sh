#!/bin/sh
# The main program of platform-web: nginx stays alive and its pages follow the API (spec 5.4).
#
# Every 2 seconds it asks the API which folder it runs. When that is another one, the pages of that
# package are checked and nginx is told to reload; when a check fails, the free pages are served; when
# there is no answer, nothing changes. /premium-package.txt names the served folder or "free".
#
# A package brings web/html, web/csp.conf, web/default.conf and web/files.sha256. In the two .conf
# files the web folder of the package is written as @WEB@.
set -u

PREMIUM=/premium
CONF=/etc/nginx/conf.d/default.conf
MAIN=/etc/nginx/nginx.conf
WORK=/tmp/zevs
API=http://platform-api:8000/api/health

say() { echo "web: $*"; }

mkdir -p "$WORK"
# the image's nginx.conf, reading our site file in place of conf.d
sed "s#include /etc/nginx/conf.d/\*.conf;#include $WORK/site.conf;#" "$MAIN" > "$WORK/nginx.conf"
sed "s#include $WORK/site.conf;#include $WORK/new.conf;#" "$WORK/nginx.conf" > "$WORK/test.conf"

# site CONF NAME: CONF and the address that says what is served, as the new site file
site() {
  awk -v name="$2" '
    { print }
    !done && /^server[ \t]*\{/ {
      print "    location = /premium-package.txt { access_log off; default_type text/plain; add_header Cache-Control \"no-store\" always; return 200 \"" name "\"; }"
      done = 1
    }
    END { exit !done }' "$1" > "$WORK/new.conf"
}

# The new site file is tested before it takes the place of the served one.
apply() {
  nginx -t -q -c "$WORK/test.conf" && mv "$WORK/new.conf" "$WORK/site.conf"
}

# use FOLDER|free: 0 when its site file is in place
use() {
  if [ "$1" = free ]; then
    site "$CONF" free && apply
    return
  fi
  case $1 in '' | *[!A-Za-z0-9_-]*) return 1 ;; esac
  root=$PREMIUM/packages/$1
  web=$root/web
  fits=$(grep -o '"fits" *: *"[^"]*"' "$root/PACKAGE.json" 2> /dev/null | head -n 1 | sed 's/.*: *"//; s/"$//')
  [ "$fits" = "${ZEVS_VERSION:-unknown}" ] || return 1
  [ -s "$web/files.sha256" ] && [ -f "$web/default.conf" ] && [ -f "$web/csp.conf" ] &&
    [ -f "$web/html/index.html" ] || return 1
  (cd "$web" && sha256sum -c files.sha256 > /dev/null 2>&1) || return 1
  sed "s#@WEB@#$web#g" "$web/csp.conf" > "$WORK/csp-$1.conf" || return 1
  sed "s#@WEB@/csp.conf#$WORK/csp-$1.conf#g; s#@WEB@#$web#g" "$web/default.conf" > "$WORK/package.conf" || return 1
  site "$WORK/package.conf" "$1" && apply
}

# The folder that the API says it runs; nothing when there is no answer.
api_runs() {
  wget -q -T 5 -O - --header 'Host: localhost' "$API" 2> /dev/null |
    sed -n 's/.*"premium" *: *{[^{}]*"package" *: *"\([A-Za-z0-9_-]*\)".*/\1/p'
}

use free || {
  say "the free pages cannot be served"
  exit 1
}
now=free
refused=
want=$(cut -s -d' ' -f1 "$PREMIUM/run/current" 2> /dev/null | head -n 1)
if [ -n "$want" ] && [ "$want" != free ]; then
  if use "$want"; then
    now=$want
  else
    refused=$want
    say "$want is refused: the free pages"
  fi
fi

nginx -c "$WORK/nginx.conf" -g 'daemon off;' &
child=$!
trap 'kill -QUIT $child 2> /dev/null; wait $child; exit 0' TERM INT QUIT
say "pages: $now"
sleep 1 &
wait $!

while kill -0 "$child" 2> /dev/null; do
  runs=$(api_runs)
  if [ -n "$runs" ]; then
    [ "$runs" = "$refused" ] || refused=
    if [ "$runs" != "$now" ] && [ "$runs" != "$refused" ]; then
      if use "$runs"; then
        now=$runs
        kill -HUP "$child"
        say "pages: $now"
      else
        refused=$runs
        say "$runs is refused: the free pages"
        if [ "$now" != free ] && use free; then
          now=free
          kill -HUP "$child"
        fi
      fi
    fi
  fi
  sleep 2 &
  wait $!
done
exit 1
