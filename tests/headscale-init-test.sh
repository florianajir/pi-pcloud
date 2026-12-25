#!/bin/sh
# Tests for scripts/headscale-init.sh against a stand-in for docker: it creates
# EMAIL's user only when Headscale says there is none, enrols the Pi with that
# user's id, and mints Headplane's key after. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/bin"
cp "$REPO_DIR/scripts/headscale-init.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'EMAIL=me@example.test\n' >"$WORK/.env"

# Headscale's answers, on one line each: how it spaces them is not the hook's to know.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
echo "$*" >>"$WORK/calls"
case "$*" in
    "ps --format {{.Names}}") printf 'pi-headscale\npi-tailscale\n' ;;
    "exec pi-headscale headscale users list") ;;
    "exec pi-headscale headscale users list --output json")
        [ -z "${FAIL_LIST:-}" ] || exit 1
        cat "$WORK/users"
        ;;
    "exec pi-headscale headscale users create "*)
        printf '[{"id":7,"name":"%s"}]' "$6" >"$WORK/users"
        ;;
    "exec pi-headscale headscale preauthkeys create "*)
        if [ -n "${FAIL_KEY:-}" ]; then
            echo '{"error":"user not found"}'
            exit 1
        fi
        echo '{"user":{"id":7,"name":"me@example.test"},"id":1,"key":"one-time"}'
        ;;
    "exec pi-headscale headscale apikeys create "*) echo '"minted"' ;;
    "exec pi-tailscale tailscale status --peers=false") [ -e "$WORK/enrolled" ] ;;
    "exec -i pi-tailscale sh -c "*) cat >"$WORK/enrolled" ;;
    "restart pi-headplane") ;;
    *) echo "unexpected: docker $*" >&2; exit 1 ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

# A Pi not enrolled yet, whose Headscale knows <users>.
# Usage: run_hook <users> [VAR=value...]
run_hook() {
    printf '%s' "$1" >"$WORK/users"
    shift
    rm -rf "$WORK/enrolled" "$WORK/config" "$WORK/calls"
    rc=0
    env "$@" sh "$WORK/scripts/headscale-init.sh" >"$WORK/log" 2>&1 || rc=$?
    calls="$(cat "$WORK/calls")"
    log="$(cat "$WORK/log")"
}

OTHERS='{"id":1,"name":"xme@example.test"},{"id":2,"name":"me@example.test.org"}'

run_hook null
ok "a first start succeeds" "$rc" 0
contains "  and creates the user" "$calls" "users create me@example.test"
contains "  whose id the Pi enrols with" "$calls" "preauthkeys create --user 7 "
ok "  on the key's stdin" "$(cat "$WORK/enrolled")" one-time
ok "  before Headplane has a key to enrol its agent with" \
    "$(printf '%s\n' "$calls" | grep -oE 'sh -c|apikeys create|restart pi-headplane' | tr '\n' ' ')" \
    "sh -c apikeys create restart pi-headplane "

run_hook "[$OTHERS,{\"id\":35,\"name\":\"me@example.test\"},{\"id\":4,\"name\":\"last\"}]"
lacks "a user that is there is not created again" "$calls" "users create"
contains "  and is told from the ones named nearly the same" "$calls" "preauthkeys create --user 35 "

run_hook "[$OTHERS]"
contains "which do not pass for it either" "$calls" "users create me@example.test"

run_hook null FAIL_LIST=1
ok "users that cannot be listed fail the hook" "$rc" 1
contains "  which says so" "$log" "could not list Headscale's users"
lacks "  and creates nobody" "$calls" "users create"

run_hook null FAIL_KEY=1
ok "a refused preauthkey fails the hook" "$rc" 1
contains "  which says so" "$log" "Failed to create one-time preauthkey"
lacks "  and does not try to enrol the Pi" "$calls" "sh -c"

finish
