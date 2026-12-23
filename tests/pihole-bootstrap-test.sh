#!/bin/sh
# Tests for what scripts/pihole-bootstrap.sh does when Pi-hole refuses
# something: CI's stack boot only sees a Pi-hole that accepts everything. Stub
# `docker` plays its API. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/bin"
cp "$REPO_DIR/scripts/pihole-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'PASSWORD=secret\n' >"$WORK/.env"

# $WORK/lists and $WORK/domains: what Pi-hole holds. REFUSED: the entry it
# answers 400 to. GRAVITY: the status an update leaves the lists in, but for the
# malformed one someone added in the web UI, which gravity always passes over.
# As in Pi-hole, the first read after an update still shows the old status.
# UNREADABLE: set, the lists cannot be read once gravity has run.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$1" in
    ps) echo pi-pihole; exit ;;
    inspect) echo healthy; exit ;;
esac
method=GET body="" code=201
while [ "$#" -gt 0 ]; do
    case "$1" in
        -X) method="$2"; shift ;;
        -d) body="$2"; shift ;;
        http://*) path="${1#http://localhost:8082/api/}" ;;
    esac
    shift
done
[ "$body" != @- ] || body="$(cat)"
# The entry is the body's first value.
add() {
    entry="${body#*:\"}"
    entry="${entry%%\"*}"
    if [ "$entry" = "$REFUSED" ]; then code=400; else echo "$entry" >>"$WORK/$1"; fi
    printf %s "$code"
}
case "$method $path" in
    "POST auth") [ "$REFUSED" = password ] || echo '{"session":{"sid":"abc"}}' ;;
    "GET lists"*)
        [ -z "$UNREADABLE" ] || [ ! -s "$WORK/gravity" ] || exit 22
        jq -Rn --argjson status "$(cat "$WORK/status")" \
            '{lists: [inputs | {address: ., enabled: true, status: (if . == "mine" then 0 else $status end)}]}' <"$WORK/lists"
        [ ! -f "$WORK/next" ] || mv "$WORK/next" "$WORK/status"
        ;;
    "GET domains"*) jq -Rn '{domains: [inputs | {domain: .}]}' <"$WORK/domains" ;;
    "POST lists"*) add lists; echo 0 >"$WORK/status" ;;
    "POST domains"*) add domains ;;
    "POST action/gravity") echo gravity >>"$WORK/gravity"; echo "$GRAVITY" >"$WORK/next" ;;
esac
STUB
printf '#!/bin/sh\n' >"$WORK/bin/sleep"
chmod +x "$WORK/bin/docker" "$WORK/bin/sleep"
PATH="$WORK/bin:$PATH"
export PATH

# Usage: forget <lists|domains> <entry>; Pi-hole no longer holds it
forget() {
    grep -vxF "$2" "$WORK/$1" >"$WORK/rest"
    mv "$WORK/rest" "$WORK/$1"
}

# Usage: bootstrap [refused entry] [list status after gravity] [unreadable]
bootstrap() {
    : >"$WORK/gravity"
    rc=0
    REFUSED="${1:-}" GRAVITY="${2:-1}" UNREADABLE="${3:-}" sh "$WORK/scripts/pihole-bootstrap.sh" >"$WORK/log" 2>&1 || rc=$?
    log="$(cat "$WORK/log")"
    updates="$(wc -l <"$WORK/gravity")"
}

LIST=https://adaway.org/hosts.txt
DOMAIN=awin1.com

echo mine >"$WORK/lists"
: >"$WORK/domains"
echo 0 >"$WORK/status"
bootstrap
ok "a fresh Pi-hole takes every list and domain, in one gravity update" "$rc $updates" "0 1"
bootstrap
ok "a second run changes nothing and says nothing" "$rc $updates [$log]" "0 0 []"

bootstrap password
ok "a refused password fails the hook" "$rc" 1

forget domains "$DOMAIN"
bootstrap "$DOMAIN"
ok "so does a refused domain" "$rc" 1
contains "  which the log names" "$log" "(HTTP 400): $DOMAIN"

forget lists "$LIST"
echo 0 >"$WORK/status"
bootstrap "$LIST"
ok "and a refused list, once the others are in gravity" "$rc $updates" "1 1"
contains "  which the log names" "$log" "(HTTP 400): $LIST"

bootstrap "" 0
ok "a gravity update that ends early fails the hook" "$rc $updates" "1 1"
bootstrap
ok "  and the next run starts it again" "$rc $updates" "0 1"

echo 0 >"$WORK/status"
bootstrap "" 1 unreadable
ok "lists that cannot be read after the update fail the hook" "$rc $updates" "1 1"
rm -f "$WORK/next"

echo 4 >"$WORK/status"
bootstrap
ok "a list that does not download is not retried on every start" "$rc $updates" "0 0"

finish
