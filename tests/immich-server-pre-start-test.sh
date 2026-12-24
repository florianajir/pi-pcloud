#!/bin/sh
# Tests for scripts/immich-server-pre-start.sh, which renders Immich's config
# file from its OAuth template, the OIDC client secret and config.yaml. An
# unchanged render is left alone, and a real change restarts a running Immich,
# which reads the file at boot only. Runs in a scratch project with a stub
# `docker`. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/bin" "$WORK/config/immich-server" "$WORK/data/authelia-config/secrets"
cp "$REPO_DIR/scripts/immich-server-pre-start.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
cp "$REPO_DIR/config/immich-server/oauth-config.yaml.template" "$REPO_DIR/config/immich-server/config.yaml" "$WORK/config/immich-server/"
RENDER="$WORK/data/authelia-config/immich-oauth-config.yaml"
SECRET="$WORK/data/authelia-config/secrets/oidc_immich_secret.txt"

cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    "ps --format {{.Names}}") printf '%s\n' ${RUNNING-} ;;
    *) printf '%s\n' "$*" >>"$WORK/calls" ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
printf 'DATA_LOCATION=%s/data\nHOST_NAME=pi.example\n' "$WORK" >"$WORK/settings"
ENV_FILE="$WORK/settings"
export PATH ENV_FILE

run_hook() {
    : >"$WORK/calls"
    sh "$WORK/scripts/immich-server-pre-start.sh" >"$WORK/log" 2>&1
}

printf '%s' "$AWKWARD" >"$SECRET"

if run_hook; then status=0; else status=$?; fi
ok "a fresh install renders" "$status" 0
contains "  the issuer from HOST_NAME" "$(cat "$RENDER")" "issuerUrl: 'https://auth.pi.example'"
contains "  the client secret, sed metacharacters included" "$(cat "$RENDER")" "clientSecret: '$AWKWARD'"
ok "  then config.yaml after a blank line" \
    "$(sed -n "$(($(wc -l <"$WORK/config/immich-server/oauth-config.yaml.template") + 1)),\$p" "$RENDER")" \
    "$(printf '\n'; cat "$WORK/config/immich-server/config.yaml")"
ok "  readable by its owner only" "$(stat -c '%a' "$RENDER")" 600
ok "  without restarting an Immich that is not running" "$(cat "$WORK/calls")" ""

before="$(stat -c '%i' "$RENDER")"
RUNNING=pi-immich run_hook
ok "an unchanged render is left in place" "$(stat -c '%i' "$RENDER")" "$before"
ok "  and Immich keeps running" "$(cat "$WORK/calls")" ""

printf 'a&b|d' >"$SECRET"
RUNNING=pi-immich run_hook
contains "a new secret is rendered" "$(cat "$RENDER")" "clientSecret: 'a&b|d'"
ok "  and a running Immich restarted to load it" "$(cat "$WORK/calls")" "restart pi-immich"

rm -f "$SECRET"
if run_hook; then status=0; else status=$?; fi
ok "no secret yet fails the hook" "$status" 1
contains "  naming the hook that writes it" "$(cat "$WORK/log")" "authelia-pre-start.sh writes it"

finish
