#!/bin/sh
# Tests for scripts/wan-allowlist-sync.sh: which answers of the IP echo services
# and which prefixes of the LAN link reach the `lan` allowlist, and when Authelia
# gets them and Traefik is recreated. Stubs stand for curl, ip, docker and
# Authelia's hook, so neither the network nor a container is touched. Run with
# `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/bin" "$WORK/app/scripts"
cp "$REPO_DIR/scripts/wan-allowlist-sync.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/app/scripts/"

# The first echo service answers $ECHO, the second $ECHO2; empty is a failure.
cat >"$WORK/bin/curl" <<'STUB'
#!/bin/sh
case "$*" in
    *api.ipify.org*) answer="${ECHO-}" ;;
    *) answer="${ECHO2-}" ;;
esac
[ -n "$answer" ] || exit 22
printf '%s\n' "$answer"
STUB

cat >"$WORK/bin/ip" <<'STUB'
#!/bin/sh
case "$*" in
    "-6 route show dev eth0")
        [ -z "${NO_ROUTES-}" ] || exit 1
        for prefix in ${ROUTES-}; do echo "$prefix proto kernel metric 256 pref medium"; done
        ;;
    "-6 addr show dev eth0 scope global") [ -z "${ADDRESS-}" ] || echo "    inet6 $ADDRESS/64 scope global" ;;
esac
STUB

cat >"$WORK/app/scripts/authelia-pre-start.sh" <<'STUB'
#!/bin/sh
echo authelia >>"$WORK/calls"
exit "${AUTHELIA_FAILS:-0}"
STUB

cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$1" in
    ps) echo "${RUNNING-pi-traefik}" ;;
    inspect) echo "10.0.0.0/8${LABEL:+,$LABEL}" ;;
    *) echo "$*" >>"$WORK/calls"; exit "${UP_FAILS:-0}" ;;
esac
STUB
chmod +x "$WORK/bin/"*
PATH="$WORK/bin:$PATH"
export PATH

APPLY="authelia
compose up -d --no-deps traefik"

# Runs the script over a .env holding these two values, $hairpin and the lines of
# $WORK/ranges, and sets $rc, $ip4 and $ip6 to what it leaves there, and $calls.
# Usage: sync <WAN_HAIRPIN_IP> <HOST_LAN_SUBNET6> [NAME=value for the stubs...]
hairpin=true
: >"$WORK/ranges"
sync() {
    printf 'WAN_HAIRPIN_IP=%s\nHOST_LAN_SUBNET6=%s\nWAN_HAIRPIN=%s\n' "$1" "$2" "$hairpin" |
        cat - "$WORK/ranges" >"$WORK/app/.env"
    shift 2
    : >"$WORK/calls"
    rc=0
    env -u WAN_HAIRPIN_IP -u HOST_LAN_SUBNET6 -u HOST_LAN_PARENT "$@" \
        sh "$WORK/app/scripts/wan-allowlist-sync.sh" >"$WORK/log" 2>&1 || rc=$?
    ip4="$(sed -n 's/^WAN_HAIRPIN_IP=//p' "$WORK/app/.env")"
    ip6="$(sed -n 's/^HOST_LAN_SUBNET6=//p' "$WORK/app/.env")"
    calls="$(cat "$WORK/calls")"
}

# --- the IPv4 address -------------------------------------------------------------

for address in 203.0.113.7 100.63.255.255 100.128.0.1 172.15.0.1 172.32.0.1 192.167.1.1; do
    sync "" "" ECHO="$address"
    ok "$address is allowlisted" "$rc $ip4 $calls" "0 $address/32 $APPLY"
done

for address in 0.0.0.1 10.1.2.3 127.0.0.1 169.254.1.1 172.16.0.1 172.31.255.1 192.168.1.1 \
    100.64.0.1 100.99.1.1 100.127.255.254; do
    sync 203.0.113.7/32 "" ECHO="$address" LABEL=203.0.113.7/32
    ok "$address, which is no public address, changes nothing" "$rc $ip4 $calls" "0 203.0.113.7/32 "
done

sync "" "" ECHO="<html>busy</html>" ECHO2=203.0.113.8
ok "an answer that is no address is left for the second service's" "$ip4" 203.0.113.8/32

sync 203.0.113.7/32 "" LABEL=203.0.113.7/32
ok "no answer at all keeps the value" "$rc $ip4 $calls" "0 203.0.113.7/32 "

hairpin=false
sync 203.0.113.7/32 "" ECHO=203.0.113.7 LABEL=203.0.113.7/32
ok "WAN_HAIRPIN=false clears the value" "$rc $ip4 $calls" "0  $APPLY"
sync "" 2001:db8:1::/64 ECHO=203.0.113.7 ROUTES=2001:db8:2::/64
ok "  and leaves it empty, while the IPv6 prefix is kept current" "$rc $ip4 $ip6" "0  2001:db8:2::/64"
sync "" "" LABEL=203.0.113.7/32
ok "  and an address Traefik still carries once cleared is taken off" "$rc $calls" "0 $APPLY"
echo ALLOW_IP_RANGES=203.0.113.9/32 >"$WORK/ranges"
sync "" "" LABEL=203.0.113.9/32
ok "  but not one of ALLOW_IP_RANGES" "$rc $calls" "0 "
: >"$WORK/ranges"
hairpin=no
sync 203.0.113.7/32 "" ECHO=203.0.113.7 LABEL=203.0.113.7/32
ok "a WAN_HAIRPIN that is neither true nor false fails the run" "$rc $calls" "1 "
hairpin=
sync "" "" ECHO=203.0.113.7
ok "an install whose settings lack it keeps the entry" "$ip4" 203.0.113.7/32
hairpin=true

# --- the IPv6 prefixes ------------------------------------------------------------

sync "" "" ROUTES="fe80::/64 fd12:3456::/64 2001:db8:1:2::/64 2001:db8:1:2::9/128 2001:db8::/32 3fff:1::/47"
ok "only a global prefix from /48 to /64 is allowlisted" "$rc $ip6 $calls" "0 2001:db8:1:2::/64 $APPLY"

sync "" "" ROUTES="2001:db8:2::/56 2001:db8:1::/48"
ok "both prefixes of a renumbering are, in a stable order" "$ip6" "2001:db8:1::/48,2001:db8:2::/56"

sync "" 2001:db8:1::/64 LABEL=2001:db8:1::/64
ok "a link without IPv6 clears the value" "$rc $ip6 $calls" "0  $APPLY"

sync "" "" LABEL=2001:db8:1::/64
ok "and a range Traefik still carries once cleared is taken off" "$rc $calls" "0 $APPLY"

sync "" 2001:db8:1::/64 LABEL=2001:db8:1::/64 ADDRESS=2001:db8:1::5
ok "a global address without its route keeps the value" "$rc $ip6 $calls" "0 2001:db8:1::/64 "

sync "" 2001:db8:1::/64 LABEL=2001:db8:1::/64 NO_ROUTES=1
ok "routes that cannot be read keep the value" "$rc $ip6 $calls" "0 2001:db8:1::/64 "

# --- applying ---------------------------------------------------------------------

sync 203.0.113.7/32 "" ECHO=203.0.113.7 LABEL=203.0.113.7/32
ok "a current value recreates nothing" "$rc $calls" "0 "

sync 203.0.113.7/32 "" ECHO=203.0.113.7
ok "a value Traefik does not carry yet is applied" "$rc $calls" "0 $APPLY"

sync "" "" ECHO=203.0.113.7 UP_FAILS=1
ok "a Traefik that cannot be recreated fails the run" "$rc" 1

sync "" "" ECHO=203.0.113.7 AUTHELIA_FAILS=1
ok "an Authelia that cannot get them does too, and leaves Traefik for the next run" "$rc $calls" "1 authelia"

sync "" "" ECHO=203.0.113.7 RUNNING=pi-other
ok "a stopped Traefik leaves everything as it is" "$rc $ip4 $calls" "0  "

finish
