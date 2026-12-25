#!/bin/sh
# Tests for the policy and the config scripts/headscale-pre-start.sh renders:
# Headscale refuses to start on half of one, so a new policy replaces the file
# whole, and the project owner gets it back. And for the secrets it creates for
# Headplane. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

AUTHELIA="$WORK/data/authelia-config"
mkdir -p "$WORK/scripts" "$WORK/bin" "$WORK/config/headscale" "$AUTHELIA/secrets"
cp "$REPO_DIR/scripts/headscale-pre-start.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
cp "$REPO_DIR/config/headscale/policy.hujson.template" "$REPO_DIR/config/headscale/config.yaml.template" \
    "$WORK/config/headscale/"
printf '%s\n' "$AWKWARD" >"$AUTHELIA/secrets/oidc_headscale_secret.txt"
POLICY="$WORK/config/headscale/policy.hujson"
CONFIG="$WORK/config/headscale/config.yaml"

# Recorded rather than observed: a run that is not root cannot chown.
printf '#!/bin/sh\necho "$*" >>"$WORK/handed"\n' >"$WORK/bin/chown"
chmod +x "$WORK/bin/chown"
PATH="$WORK/bin:$PATH"
export PATH

# Usage: run_hook <LAN subnet>
run_hook() {
    : >"$WORK/handed"
    printf 'HOST_NAME=test.local\nHOST_LAN_SUBNET=%s\nDATA_LOCATION=%s\n' "$1" "$WORK/data" >"$WORK/.env"
    sh "$WORK/scripts/headscale-pre-start.sh" >"$WORK/log" 2>&1 || { cat "$WORK/log"; return 1; }
}

run_hook 192.0.2.0/24
contains "the policy names the LAN subnet" "$(cat "$POLICY")" "192.0.2.0/24"
# lib.sh hands nothing back in a project that is root's, as this one is then.
[ "$(id -u)" = 0 ] ||
    contains "  and goes back to the project owner" "$(cat "$WORK/handed")" "$POLICY"

contains "the config names the host" "$(cat "$CONFIG")" "https://auth.test.local"
contains "  with the client secret Authelia has" "$(cat "$CONFIG")" "client_secret: $AWKWARD"
lacks "  and no placeholder left" "$(grep -v '^ *#' "$CONFIG")" "__"
rendered="$(stat -c %i "$CONFIG")"

# A second name for the first file: written in place, it would change as well.
ln "$POLICY" "$WORK/first"
run_hook 192.0.2.0/24
ok "an unchanged policy is left in place" "$(stat -c %i "$POLICY")" "$(stat -c %i "$WORK/first")"
ok "  and so is an unchanged config" "$(stat -c %i "$CONFIG")" "$rendered"

COOKIE="$WORK/data/headplane-secrets/cookie_secret"
ok "Headplane's cookie secret has the length it requires" "$(tr -d '\n' <"$COOKIE" | wc -c)" 32
ok "  and only its owner can read it" "$(stat -c %a "$COOKIE")" 600
kept="$(sha256sum "$COOKIE")"

run_hook 198.51.100.0/24
ok "  and outlives the next start, or everyone would be signed out" "$(sha256sum "$COOKIE")" "$kept"
contains "a new subnet reaches the policy" "$(cat "$POLICY")" "198.51.100.0/24"
contains "  in a new file, not over the one it replaces" "$(cat "$WORK/first")" "192.0.2.0/24"

finish
