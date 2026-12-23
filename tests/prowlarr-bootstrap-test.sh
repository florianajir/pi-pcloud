#!/bin/sh
# Tests for the ntfy notification scripts/prowlarr-bootstrap.sh keeps in
# Prowlarr. A stub `docker` plays Prowlarr's API: it answers the stored
# notification, its password masked, and records every write, so no container
# is touched. Run with `make test`.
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
printf 'NTFY_PROWLARR_PASSWORD=rotated\n' >"$WORK/config/ntfy/ntfy.env"

# STORED: the notifications Prowlarr holds; WRITE_STATUS: its answer to a write.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
[ "$1" = ps ] && { echo pi-prowlarr; exit 0; }
[ "$1" = exec ] || exit 0
printf '%s\n' "$*" >>"$WORK/argv"
method=GET
for arg in "$@"; do
    case "$arg" in
        POST | PUT) method="$arg" ;;
        http://*) path="${arg#*/api/v1/}" ;;
        *ApiKey*config.xml*) echo '<ApiKey>key</ApiKey>'; exit 0 ;;
    esac
done
case "$method $path" in
    "GET notification") printf '%s' "$STORED" ;;
    "GET notification/schema") printf '[{"implementation":"Email","fields":[]},%s]' "$SCHEMA" ;;
    GET*) echo '{}' ;;
    *) printf '%s %s\n' "$method" "$path" >>"$WORK/writes"; cat >"$WORK/body"; printf '%s' "$WRITE_STATUS" ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

SCHEMA='{"onGrab":false,"onHealthIssue":false,"onHealthRestored":false,"onApplicationUpdate":false,"name":"","fields":[{"name":"serverUrl"},{"name":"accessToken"},{"name":"userName"},{"name":"password"},{"name":"priority","value":3},{"name":"topics","value":[]}],"implementation":"Ntfy"}'
CURRENT='{"onGrab":false,"onHealthIssue":true,"onHealthRestored":true,"onApplicationUpdate":true,"name":"ntfy","fields":[{"name":"serverUrl","value":"http://ntfy"},{"name":"accessToken"},{"name":"userName","value":"prowlarr"},{"name":"password","value":"********"},{"name":"priority","value":3},{"name":"topics","value":["downloads"]}],"implementation":"Ntfy","id":7}'

# Usage: bootstrap <stored notifications> [write status]
bootstrap() {
    : >"$WORK/writes"
    : >"$WORK/argv"
    rc=0
    STORED="$1" SCHEMA="$SCHEMA" WRITE_STATUS="${2:-202}" /bin/sh "$WORK/scripts/prowlarr-bootstrap.sh" 2>"$WORK/log" || rc=$?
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
lacks "  the password never in argv" "$(cat "$WORK/argv")" rotated

bootstrap "[$(printf '%s' "$CURRENT" | jq -c '.onGrab = true | .fields[5].value = ["old"]')]"
ok "a notification that drifted converges" "$(field topics) $(jq .onGrab "$WORK/body")" '["downloads"] false'
contains "  and is reported" "$log" "Updated Prowlarr's ntfy notification"

bootstrap "[$CURRENT]" 400
ok "a refused update fails the hook, which rotate-secret.sh reports" "$rc" 1
contains "  with Prowlarr's answer" "$log" "HTTP 400"

bootstrap '[]' 400
ok "so does a refused creation" "$rc" 1

finish
