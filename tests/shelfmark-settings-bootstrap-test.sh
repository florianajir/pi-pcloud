#!/bin/sh
# Tests for scripts/shelfmark-settings-bootstrap.sh: what a fresh Shelfmark is
# given, that a second run changes nothing, and that the direct-download mirrors
# stay the operator's. Stub `docker` and `curl` play its container, whose /config
# is $WORK/config. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

AUTHELIA="$WORK/data/authelia-config"
mkdir -p "$WORK/scripts" "$WORK/bin" "$AUTHELIA/secrets"
cp "$REPO_DIR/scripts/shelfmark-settings-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'HOST_NAME=test.local\nDEFAULT_LANGUAGE=fr-FR\nDATA_LOCATION=%s\n' "$WORK/data" >"$WORK/.env"
echo 'client_id: shelfmark' >"$AUTHELIA/configuration.yml"
echo secret >"$AUTHELIA/secrets/oidc_shelfmark_secret.txt"

# $WORK/calls has the restarts. gluetun is among the selected services.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    ps*) echo pi-shelfmark ;;
    inspect*) echo "192.0.2.20 pi-shelfmark" ;;
    "compose config --services"*) printf 'shelfmark\ngluetun\n' ;;
    "compose restart shelfmark") echo restart >>"$WORK/calls" ;;
    exec*)
        shift
        [ "$1" != -i ] || shift
        shift
        for arg in "$@"; do
            shift
            set -- "$@" "$(printf '%s' "$arg" | sed "s|/config|$WORK/config|g")"
        done
        exec "$@"
        ;;
    *) echo "unexpected: docker $*" >&2; exit 1 ;;
esac
STUB
printf '#!/bin/sh\n' >"$WORK/bin/curl"
printf '#!/bin/sh\n' >"$WORK/bin/sleep"
chmod +x "$WORK/bin/docker" "$WORK/bin/curl" "$WORK/bin/sleep"
PATH="$WORK/bin:$PATH"
export PATH

bootstrap() {
    : >"$WORK/calls"
    rc=0
    env -u PROJECT_DIR -u ENV_FILE -u LOG_LEVEL -u COMPOSE_PROFILES \
        sh "$WORK/scripts/shelfmark-settings-bootstrap.sh" >"$WORK/log" 2>&1 || rc=$?
    log="$(cat "$WORK/log")"
    calls="$(cat "$WORK/calls")"
}

# Usage: setting <file under /config> <jq filter>
setting() {
    jq -c "$2" "$WORK/config/$1"
}

# What Shelfmark's first start leaves, before the hook.
mkdir -p "$WORK/config/plugins"
echo '{"AA_BASE_URL":"auto","AA_MIRROR_URLS":[]}' >"$WORK/config/plugins/mirrors.json"

bootstrap
ok "a fresh Shelfmark takes its settings, with one restart" "$rc [$calls]" "0 [restart]"
lacks "  with no error" "$log" "ERROR"
ok "  sign-in is through Authelia" "$(setting plugins/security.json .AUTH_METHOD)" '"oidc"'
ok "  its traffic goes through gluetun" "$(setting plugins/network.json .HTTP_PROXY)" '"http://gluetun:8888"'
ok "  the search language is DEFAULT_LANGUAGE's" "$(setting settings.json .BOOK_LANGUAGE)" '["fr"]'
ok "  and no direct-download mirror is set" "$(setting plugins/mirrors.json .AA_MIRROR_URLS)" '[]'

bootstrap
ok "a second run changes nothing" "$rc [$calls]" "0 []"

echo '{"AA_MIRROR_URLS":["https://mirror.example"]}' >"$WORK/config/plugins/mirrors.json"
bootstrap
ok "a mirror an admin added is left alone" "$rc [$calls] $(setting plugins/mirrors.json .AA_MIRROR_URLS)" \
    '0 [] ["https://mirror.example"]'

finish
