#!/bin/sh
# Tests for the ntfy notification and the qBittorrent download client
# scripts/prowlarr-bootstrap.sh keeps in Prowlarr. A stub `curl` plays
# Prowlarr's API: it answers what is stored, passwords masked, and records every
# write; a stub `docker` keeps every container out of it. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/config/ntfy" "$WORK/config/qbittorrent" "$WORK/bin"
cp "$REPO_DIR/scripts/prowlarr-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'ADMIN_USER=admin\n' >"$WORK/.env"
printf 'NTFY_PROWLARR_PASSWORD=rotated\nNTFY_PROWLARR_TOPIC=downloads\n' >"$WORK/config/ntfy/ntfy.env"
printf 'QBITTORRENT_PASSWORD=rotated\n' >"$WORK/config/qbittorrent/qbittorrent.env"

# STORED: the notifications Prowlarr holds; CLIENTS: its download clients;
# WRITE_STATUS: its answer to a write; API_KEY: the one in its config.xml.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$1" in
    ps) echo pi-prowlarr ;;
    inspect) echo "192.0.2.9 pi-prowlarr" ;;
    exec) echo "<ApiKey>${API_KEY-key}</ApiKey>" ;;
esac
STUB
cat >"$WORK/bin/curl" <<'STUB'
#!/bin/sh
method=GET
for arg in "$@"; do
    case "$arg" in
        POST | PUT) method="$arg" ;;
        http://*) path="${arg#*/api/v1/}" ;;
    esac
done
case "$method $path" in
    "GET notification") printf '%s' "$STORED" ;;
    "GET notification/schema") echo '[{"implementation":"Email","fields":[]},{"implementation":"Ntfy","fields":[{"name":"serverUrl"},{"name":"userName"},{"name":"password"},{"name":"topics","value":[]}]}]' ;;
    "GET downloadclient") printf '%s' "$CLIENTS" ;;
    "GET downloadclient/schema") echo '[{"implementation":"Deluge","fields":[]},{"enable":false,"implementation":"QBittorrent","fields":[{"name":"host","value":"localhost"},{"name":"port","value":8080},{"name":"useSsl","value":false},{"name":"username"},{"name":"password"},{"name":"category","value":"prowlarr"}]}]' ;;
    GET*) echo '{}' ;;
    *) printf '%s %s\n' "$method" "$path" >>"$WORK/writes"; cat >"$WORK/body-${path%%[/?]*}"; printf '%s' "$WRITE_STATUS" ;;
esac
STUB
chmod +x "$WORK/bin/docker" "$WORK/bin/curl"
PATH="$WORK/bin:$PATH"
export PATH

CURRENT='{"onGrab":false,"onHealthIssue":true,"onHealthRestored":true,"onApplicationUpdate":true,"name":"ntfy","fields":[{"name":"serverUrl","value":"http://ntfy"},{"name":"accessToken"},{"name":"userName","value":"prowlarr"},{"name":"password","value":"********"},{"name":"priority","value":3},{"name":"topics","value":["downloads"]}],"implementation":"Ntfy","id":7}'

# Without SELECTED_SERVICES, the stack does not run qBittorrent.
# Usage: bootstrap <stored notifications> [write status]
bootstrap() {
    : >"$WORK/writes"
    rc=0
    STORED="$1" CLIENTS="${CLIENTS-[]}" WRITE_STATUS="${2:-202}" /bin/sh "$WORK/scripts/prowlarr-bootstrap.sh" 2>"$WORK/log" || rc=$?
    writes="$(cat "$WORK/writes")"
    log="$(cat "$WORK/log")"
}

# Usage: field <name> [notification|downloadclient], from the last body written
field() {
    jq -c --arg n "$1" '.fields[] | select(.name == $n) | .value' "$WORK/body-${2:-notification}"
}

# The last body written, as Prowlarr returns it. Usage: masked <notification|downloadclient>
masked() {
    jq -c '.fields = [.fields[] | if .name == "password" then .value = "********" else . end]' "$WORK/body-$1"
}

bootstrap '[]' 201
ok "a missing notification is created" "$rc $writes" "0 POST notification"
ok "  with ntfy.env's password" "$(field password)" '"rotated"'
ok "  on the downloads topic" "$(field topics)" '["downloads"]'
ok "  for health and updates, not grabs" \
    "$(jq -c '[.onGrab, .onHealthIssue, .onHealthRestored, .onApplicationUpdate]' "$WORK/body-notification")" "[false,true,true,true]"

bootstrap "[$CURRENT]"
ok "a stored one is given the password again, without a test message" "$rc $writes" \
    "0 PUT notification/7?forceSave=true"
ok "  the one in ntfy.env, not the mask" "$(field password)" '"rotated"'
ok "  the rest left as it was" "$(masked notification)" "$CURRENT"
ok "  and nothing reported" "$log" ""

bootstrap "[$(printf '%s' "$CURRENT" | jq -c '.onGrab = true | .fields[5].value = ["old"]')]"
ok "a notification that drifted converges" "$(field topics) $(jq .onGrab "$WORK/body-notification")" '["downloads"] false'
contains "  and is reported" "$log" "Updated Prowlarr's ntfy notification"

bootstrap "[$CURRENT]" 400
ok "a refused update fails the hook, which rotate-secret.sh reports" "$rc" 1
contains "  with Prowlarr's answer" "$log" "HTTP 400"

bootstrap '[]' 400
ok "so does a refused creation" "$rc" 1

API_KEY="" bootstrap "[$CURRENT]"
ok "and an API key it cannot read, with nothing written" "$rc $writes" "1 "

# --- the qBittorrent download client -------------------------------------------

export SELECTED_SERVICES="prowlarr qbittorrent"
NOTIFICATION_PUT="PUT notification/7?forceSave=true"

bootstrap "[$CURRENT]" 201
ok "a missing download client is created" "$rc $writes" "0 POST downloadclient
$NOTIFICATION_PUT"
ok "  through gluetun, with the stack's login" \
    "$(field host downloadclient) $(field username downloadclient) $(field password downloadclient)" \
    '"gluetun" "admin" "rotated"'
ok "  enabled" "$(jq -c '[.name, .enable]' "$WORK/body-downloadclient")" '["qBittorrent",true]'

# As Prowlarr would return the one just created.
CLIENT="$(masked downloadclient | jq -c '.id = 3')"

CLIENTS="[$CLIENT]" bootstrap "[$CURRENT]"
ok "a stored one is given the password again, without a login test" "$rc $writes" \
    "0 PUT downloadclient/3?forceSave=true
$NOTIFICATION_PUT"
ok "  the one in qbittorrent.env, not the mask" "$(field password downloadclient)" '"rotated"'
ok "  the rest left as it was" "$(masked downloadclient)" "$CLIENT"
ok "  and nothing reported" "$log" ""

CLIENTS="[$(printf '%s' "$CLIENT" | jq -c '.enable = false | .categories = [] | .fields[0].value = "localhost"')]" \
    bootstrap "[$CURRENT]"
ok "a download client that drifted converges" \
    "$(field host downloadclient) $(jq '.categories | length' "$WORK/body-downloadclient")" '"gluetun" 5'
ok "  still disabled if it was" "$(jq .enable "$WORK/body-downloadclient")" false
contains "  and is reported" "$log" "Updated Prowlarr's qBittorrent downloadclient"

printf 'ADMIN_USER=ab\n' >"$WORK/short-name"
CLIENTS="[$(printf '%s' "$CLIENT" | jq -c '(.fields[] | select(.name == "username")).value = "own"')]" \
    ENV_FILE="$WORK/short-name" bootstrap "[$CURRENT]"
ok "with an ADMIN_USER qBittorrent refuses, a stored login is left alone" \
    "$rc $(field username downloadclient) $(field password downloadclient)" '0 "own" "********"'

CLIENTS="[$CLIENT]" bootstrap "[$CURRENT]" 400
ok "a refused update fails the hook, after trying the notification too" "$rc $writes" \
    "1 PUT downloadclient/3?forceSave=true
$NOTIFICATION_PUT"
contains "  with Prowlarr's answer" "$log" "downloadclient PUT returned HTTP 400"

rm "$WORK/config/qbittorrent/qbittorrent.env"
bootstrap "[$CURRENT]"
ok "a missing qBittorrent password fails the hook, the notification still written" "$rc $writes" \
    "1 $NOTIFICATION_PUT"

SELECTED_SERVICES=prowlarr CLIENTS="[$CLIENT]" bootstrap "[$CURRENT]"
ok "a stack without qBittorrent leaves the download client alone" "$rc $writes" "0 $NOTIFICATION_PUT"

finish
