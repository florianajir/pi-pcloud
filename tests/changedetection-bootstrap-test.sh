#!/bin/sh
# Tests for the ntfy URL scripts/changedetection-bootstrap.sh hands
# changedetection.io: a service that did not take it has to show in the exit
# status, which rotate-secret.sh reads. Stub `docker` and `curl` play the
# service. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/config/ntfy" "$WORK/bin"
cp "$REPO_DIR/scripts/changedetection-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'NTFY_CHANGEDETECTION_TOKEN=rotated\nNTFY_CHANGEDETECTION_TOPIC=changes\n' >"$WORK/config/ntfy/ntfy.env"

# RUNNING: the containers docker lists; HEALTH: what it says of theirs;
# API_TOKEN: the one in its datastore; DOWN: the request it fails; STORED: the
# notification URLs it holds.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$1" in
    ps) echo "$RUNNING" ;;
    inspect) echo "$HEALTH" ;;
    exec) printf '%s' "$API_TOKEN" ;;
esac
STUB
cat >"$WORK/bin/curl" <<'STUB'
#!/bin/sh
method=GET
for arg in "$@"; do
    case "$arg" in
        PUT) method=PUT ;;
        http://*) path="/${arg#http://*/}" ;;
    esac
done
[ "$method $path" != "$DOWN" ] || exit 22
case "$method $path" in
    "GET /api/v1/notifications") printf '%s' "$STORED" ;;
    PUT*) cat >"$WORK/body" ;;
esac
STUB
printf '#!/bin/sh\n' >"$WORK/bin/sleep"
chmod +x "$WORK/bin/docker" "$WORK/bin/curl" "$WORK/bin/sleep"
PATH="$WORK/bin:$PATH"
export PATH

OLD='ntfy://old@ntfy/changes?mode=private&auth=token'
NEW='ntfy://rotated@ntfy/changes?mode=private&auth=token'

# Usage: bootstrap [failing request] [API token] [stored answer]
bootstrap() {
    : >"$WORK/body"
    rc=0
    RUNNING="${RUNNING-pi-changedetection}" HEALTH="${HEALTH-healthy}" DOWN="${1:-}" API_TOKEN="${2-key}" STORED="${3-{\"notification_urls\":[\"$OLD\",\"mailto://me\"]\}}" \
        CHANGEDETECTION_URL=http://localhost:5000 \
        /bin/sh "$WORK/scripts/changedetection-bootstrap.sh" 2>"$WORK/log" || rc=$?
    body="$(cat "$WORK/body")"
    log="$(cat "$WORK/log")"
}

bootstrap
ok "a rotated token replaces the old one, the other URLs left alone" "$rc $body" \
    "0 {\"notification_urls\":[\"mailto://me\",\"$NEW\"]}"

bootstrap "" key "{\"notification_urls\":[\"$NEW\"]}"
ok "a current one is not written again" "$rc $body" "0 "

HEALTH=starting bootstrap
ok "a service that does not get healthy fails the hook, which rotate-secret.sh reports" "$rc" 1

bootstrap "" ""
ok "so does one with no API token yet" "$rc" 1
contains "  which the log names" "$log" "API token"

bootstrap "GET /api/v1/notifications"
ok "and one that does not list its notifications" "$rc $body" "1 "

bootstrap "" key "<html>"
ok "and an answer that is no list" "$rc $body" "1 "

bootstrap "PUT /api/v1/notifications"
ok "and one that refuses the update" "$rc" 1

RUNNING="" HEALTH="" bootstrap
ok "a stopped one has nothing to configure" "$rc" 0

printf 'NTFY_CHANGEDETECTION_TOPIC=changes\n' >"$WORK/config/ntfy/ntfy.env"
bootstrap
ok "a missing ntfy token fails the hook" "$rc $body" "1 "
contains "  which the log names" "$log" "ERROR: no changedetection ntfy token"

finish
