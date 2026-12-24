#!/bin/sh
# Tests for scripts/shelfmark-settings-bootstrap.sh: what a fresh Shelfmark is
# given, the direct-download mirrors it is not, and that a second run changes
# nothing. Stub `docker` and `curl` play its container. Run with `make test`.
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
cp "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
# The container's /config is $WORK/config.
sed "s|\"/config/|\"$WORK/config/|" "$REPO_DIR/scripts/shelfmark-settings-bootstrap.sh" \
    >"$WORK/scripts/shelfmark-settings-bootstrap.sh"
printf 'HOST_NAME=test.local\nDEFAULT_LANGUAGE=fr-FR\nDATA_LOCATION=%s\nHARDCOVER_API_KEY=h%s\nGOOGLE_API_KEY=g%s\n' \
    "$WORK/data" "$AWKWARD" "$AWKWARD" >"$WORK/.env"
echo 'client_id: shelfmark' >"$AUTHELIA/configuration.yml"
printf '%s\n' "$AWKWARD" >"$AUTHELIA/secrets/oidc_shelfmark_secret.txt"

# $WORK/calls has the restarts.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    ps*) echo pi-shelfmark ;;
    inspect*) echo "192.0.2.20 pi-shelfmark" ;;
    "compose restart shelfmark") echo restart >>"$WORK/calls" ;;
    # One read that never runs, in a container that answers the next exec.
    "exec pi-shelfmark sh -c "*"$UNREAD") echo "Error response from daemon: container is not running" >&2; exit 1 ;;
    exec*)
        shift
        [ "$1" != -i ] || shift
        shift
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

# Usage: bootstrap [settings file the container fails to read]
bootstrap() {
    : >"$WORK/calls"
    rc=0
    UNREAD="${1:-none}" SELECTED_SERVICES="shelfmark gluetun" sh "$WORK/scripts/shelfmark-settings-bootstrap.sh" \
        >"$WORK/log" 2>&1 || rc=$?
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
ok "  with the client secret Authelia has" "$(jq -r .OIDC_CLIENT_SECRET "$WORK/config/plugins/security.json")" "$AWKWARD"
ok "  Hardcover gets its key" "$(jq -r .HARDCOVER_API_KEY "$WORK/config/plugins/hardcover.json")" "h$AWKWARD"
ok "  and Google Books its own" "$(jq -r .GOOGLEBOOKS_API_KEY "$WORK/config/plugins/googlebooks.json")" "g$AWKWARD"
ok "  its traffic goes through gluetun" "$(setting plugins/network.json .HTTP_PROXY)" '"http://gluetun:8888"'
ok "  but what the stack serves, Authelia included" "$(setting plugins/network.json .NO_PROXY)" \
    '"gluetun,prowlarr,ntfy,*.test.local"'
ok "  the search language is DEFAULT_LANGUAGE's" "$(setting settings.json .BOOK_LANGUAGE)" '["fr"]'
ok "  and no direct-download mirror is set" "$(setting plugins/mirrors.json .AA_MIRROR_URLS)" '[]'

bootstrap
ok "a second run changes nothing" "$rc [$calls]" "0 []"

echo '{"NO_PROXY":"*.example.org,ntfy"}' >"$WORK/config/plugins/network.json"
bootstrap
ok "a host an admin added to No Proxy stays" "$rc $(setting plugins/network.json .NO_PROXY)" \
    '0 "*.example.org,ntfy,gluetun,prowlarr,*.test.local"'

echo '{"AUTH_METHOD":"none","OIDC_SCOPES":"kept"}' >"$WORK/config/plugins/security.json"
bootstrap "$WORK/config/plugins/security.json"
ok "a settings file that cannot be read fails the hook" "$rc [$calls]" "1 []"
contains "  with an error that names it" "$log" "ERROR: $WORK/config/plugins/security.json in pi-shelfmark cannot be read"
ok "  and it stays as it was" "$(cat "$WORK/config/plugins/security.json")" '{"AUTH_METHOD":"none","OIDC_SCOPES":"kept"}'
bootstrap
ok "the next run keeps the settings it does not manage" \
    "$rc $(setting plugins/security.json '[.AUTH_METHOD, .OIDC_SCOPES]')" '0 ["oidc","kept"]'

finish
