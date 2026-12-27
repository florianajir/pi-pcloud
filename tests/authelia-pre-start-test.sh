#!/bin/sh
# Tests for the OIDC client secrets scripts/authelia-pre-start.sh generates:
# one plaintext and hash pair per client_secret the Authelia template declares,
# kept as they are on every later run. Runs in a scratch project with a stub
# `docker` and a stub `python3` for the PBKDF2 hash. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/bin" "$WORK/config/authelia"
cp "$REPO_DIR/scripts/authelia-pre-start.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
cp "$REPO_DIR/config/authelia/configuration.yml.template" "$WORK/config/authelia/"
SECRETS="$WORK/data/authelia-config/secrets"

cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    "ps --format {{.Names}}") ;;
    *) printf '%s\n' "$*" >>"$WORK/calls" ;;
esac
STUB
cat >"$WORK/bin/python3" <<'STUB'
#!/bin/sh
printf '$pbkdf2-sha512$310000$stub$%s\n' "$PBKDF2_PLAINTEXT"
STUB
chmod +x "$WORK/bin/docker" "$WORK/bin/python3"
PATH="$WORK/bin:$PATH"
printf 'DATA_LOCATION=%s/data\n' "$WORK" >"$WORK/settings"
ENV_FILE="$WORK/settings"
HOST_NAME=pi.example
PASSWORD=test-placeholder-password
export PATH ENV_FILE HOST_NAME PASSWORD

run_hook() {
    : >"$WORK/calls"
    sh "$WORK/scripts/authelia-pre-start.sh" >"$WORK/log" 2>&1 ||
        { cat "$WORK/log"; return 1; }
}

clients() {
    find "$SECRETS" -name 'oidc_*_secret.txt' | sed 's|.*/oidc_||; s|_secret\.txt$||' | sort | tr '\n' ' '
}

state() {
    find "$SECRETS" -type f -exec stat -c '%n %i %Y %a' {} + | sort
}

# The template's client ids: the hook reads the client_secret lines instead, so
# this also holds every client to a secret file named after its id.
declared_clients() {
    sed -n 's/^ *- client_id: *\([a-z0-9-]*\) *$/\1/p' "$WORK/config/authelia/configuration.yml.template" |
        sort | tr '\n' ' '
}

run_hook
ok "every client the template declares gets a secret" "$(clients)" "$(declared_clients)"
ok "  and its hash" "$(find "$SECRETS" -name 'oidc_*_secret_hash' | wc -l)" \
    "$(find "$SECRETS" -name 'oidc_*_secret.txt' | wc -l)"
ok "  hashed from the plaintext" "$(sed 's/.*\$stub\$//' "$SECRETS/oidc_kavita_secret_hash")" \
    "$(cat "$SECRETS/oidc_kavita_secret.txt")"
ok "Grafana's is readable by its non-root uid" "$(stat -c '%a' "$SECRETS/oidc_grafana_secret.txt")" 644
ok "  the others are not" "$(stat -c '%a' "$SECRETS/oidc_immich_secret.txt")" 600

before="$(state)"
run_hook
ok "a second run keeps every secret as it is" "$(state)" "$before"

# inside : the addresses Authelia takes for the inside, as rendered.
inside() {
    sed -n 's/^    inside: //p' "$WORK/data/authelia-config/configuration.yml"
}
ok "without a setting, the inside is what compose.yaml's default admits" "$(inside)" \
    "['127.0.0.1/32', '192.168.1.0/24', '100.64.0.0/10', '172.30.0.0/16', '::1/128', 'fd7a:115c:a1e0::/48']"
contains "  the same list" "$(cat "$REPO_DIR/compose/compose-core.yaml")" \
    "sourcerange=\${ALLOW_IP_RANGES:-$(inside | tr -d "[]' ")}"
printf '%s\n' 'ALLOW_IP_RANGES=192.0.2.0/24,::1/128' 'HOST_LAN_SUBNET6=2001:db8:1::/64,2001:db8:2::/64' \
    'WAN_HAIRPIN_IP=203.0.113.7/32' >>"$WORK/settings"
run_hook
ok "  and the settings replace it, the provider's two included" "$(inside)" \
    "['192.0.2.0/24', '::1/128', '2001:db8:1::/64', '2001:db8:2::/64', '203.0.113.7/32']"

sed -i 's|oidc_homepage_secret_hash|oidc_newapp_secret_hash|' "$WORK/config/authelia/configuration.yml.template"
run_hook
ok "a client added to the template gets a secret" "$(stat -c '%a' "$SECRETS/oidc_newapp_secret.txt")" 600
ok "  and the existing ones stay" "$(state | grep -v newapp)" "$before"

sed -i '0,/oidc_kavita_secret_hash/s|"/config/secrets/oidc_kavita_secret_hash"|"/config/secrets/kavita_hash"|' \
    "$WORK/config/authelia/configuration.yml.template"
if sh "$WORK/scripts/authelia-pre-start.sh" >"$WORK/log" 2>&1; then status=0; else status=$?; fi
ok "a client_secret spelled otherwise fails the hook" "$status" 1
contains "  and says why" "$(cat "$WORK/log")" "does not read its oidc_<id>_secret_hash file"

printf 'no client here\n' >"$WORK/config/authelia/configuration.yml.template"
if sh "$WORK/scripts/authelia-pre-start.sh" >"$WORK/log" 2>&1; then status=0; else status=$?; fi
ok "a template without a client fails the hook" "$status" 1
contains "  and says why" "$(cat "$WORK/log")" "no OIDC client_secret found"

finish
