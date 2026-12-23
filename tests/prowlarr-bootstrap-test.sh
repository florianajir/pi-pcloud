#!/bin/sh
# Tests for the ntfy notification scripts/prowlarr-bootstrap.sh keeps in
# Prowlarr. A stub `curl` plays Prowlarr's API: it answers the stored
# notification, its password masked, and records every write; a stub `docker`
# keeps every container out of it. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/config/ntfy" "$WORK/bin"
cp "$REPO_DIR/scripts/prowlarr-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'ADMIN_USER=admin\n' >"$WORK/.env"
printf 'NTFY_PROWLARR_PASSWORD=rotated\nNTFY_PROWLARR_TOPIC=downloads\n' >"$WORK/config/ntfy/ntfy.env"

# STORED: the notifications Prowlarr holds; WRITE_STATUS: its answer to a write;
# API_KEY: the one in its config.xml.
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
    GET*) echo '{}' ;;
    *) printf '%s %s\n' "$method" "$path" >>"$WORK/writes"; cat >"$WORK/body"; printf '%s' "$WRITE_STATUS" ;;
esac
STUB
chmod +x "$WORK/bin/docker" "$WORK/bin/curl"
PATH="$WORK/bin:$PATH"
export PATH

CURRENT='{"onGrab":false,"onHealthIssue":true,"onHealthRestored":true,"onApplicationUpdate":true,"name":"ntfy","fields":[{"name":"serverUrl","value":"http://ntfy"},{"name":"accessToken"},{"name":"userName","value":"prowlarr"},{"name":"password","value":"********"},{"name":"priority","value":3},{"name":"topics","value":["downloads"]}],"implementation":"Ntfy","id":7}'

# Usage: bootstrap <stored notifications> [write status]
bootstrap() {
    : >"$WORK/writes"
    rc=0
    STORED="$1" WRITE_STATUS="${2:-202}" /bin/sh "$WORK/scripts/prowlarr-bootstrap.sh" 2>"$WORK/log" || rc=$?
    writes="$(cat "$WORK/writes")"
    log="$(cat "$WORK/log")"
}

# Usage: field <name>, from the last body written
field() {
    jq -c --arg n "$1" '.fields[] | select(.name == $n) | .value' "$WORK/body"
}

bootstrap '[]' 201
ok "a missing notification is created" "$rc $writes" "0 POST notification"
ok "  with ntfy.env's password" "$(field password)" '"rotated"'
ok "  on the downloads topic" "$(field topics)" '["downloads"]'
ok "  for health and updates, not grabs" \
    "$(jq -c '[.onGrab, .onHealthIssue, .onHealthRestored, .onApplicationUpdate]' "$WORK/body")" "[false,true,true,true]"

bootstrap "[$CURRENT]"
ok "a stored one is given the password again, without a test message" "$rc $writes" \
    "0 PUT notification/7?forceSave=true"
ok "  the one in ntfy.env, not the mask" "$(field password)" '"rotated"'
ok "  the rest left as it was" "$(jq -c '.fields[3].value = "********"' "$WORK/body")" "$CURRENT"
ok "  and nothing reported" "$log" ""

bootstrap "[$(printf '%s' "$CURRENT" | jq -c '.onGrab = true | .fields[5].value = ["old"]')]"
ok "a notification that drifted converges" "$(field topics) $(jq .onGrab "$WORK/body")" '["downloads"] false'
contains "  and is reported" "$log" "Updated Prowlarr's ntfy notification"

bootstrap "[$CURRENT]" 400
ok "a refused update fails the hook, which rotate-secret.sh reports" "$rc" 1
contains "  with Prowlarr's answer" "$log" "HTTP 400"

bootstrap '[]' 400
ok "so does a refused creation" "$rc" 1

API_KEY="" bootstrap "[$CURRENT]"
ok "and an API key it cannot read, with nothing written" "$rc $writes" "1 "

finish
