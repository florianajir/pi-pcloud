#!/bin/sh
# Tests for scripts/shelfmark-settings-bootstrap.sh: what a fresh Shelfmark is
# given, the direct-download mirrors it is not, the account it reads Audiobookshelf
# with, and that a second run changes nothing. Stub `docker` and `curl` play its
# container and Audiobookshelf's API. Run with `make test`.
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
    ps*) echo pi-shelfmark; [ "$FAILS" = stopped ] || echo pi-audiobookshelf ;;
    inspect*) echo "192.0.2.20 pi-shelfmark audiobookshelf" ;;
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
# Audiobookshelf's accounts and live keys are in $WORK/abs; $WORK/calls has every
# write to it. FAILS is the request that fails, "<method> <path>", or "stopped".
cat >"$WORK/bin/curl" <<'STUB'
#!/bin/sh
method=GET path="" wants_status=no
for arg in "$@"; do
    case "$arg" in
        POST | DELETE) method="$arg" ;;
        http://audiobookshelf/*) path="${arg#http://audiobookshelf}" ;;
        '%{http_code}') wants_status=yes ;;
    esac
done
[ -n "$path" ] || exit 0
abs="$WORK/abs"
bearer="$(sed -n 's/^Authorization: Bearer //p' <&3)"
[ "$method" = GET ] || echo "$method $path" >>"$WORK/calls"
[ "$FAILS" != "$method $path" ] || exit 22
grep -qxF "$bearer" "$abs/keys" || {
    [ "$wants_status" = no ] || { printf 401; exit 0; }
    exit 22
}
[ "$wants_status" = no ] || { printf 200; exit 0; }
case "$method $path" in
    "GET /api/me") echo '{"id":"root1"}' ;;
    "GET /api/users") cat "$abs/users" ;;
    "POST /api/users")
        cat >"$abs/new-user"
        jq -c '{users: [{id: "reader1", username, type}]}' "$abs/new-user" >"$abs/users"
        jq -c '{user: .users[0]}' "$abs/users"
        ;;
    "GET /api/api-keys") echo '{"apiKeys":[]}' ;;
    "POST /api/api-keys")
        cat >"$abs/new-key"
        echo reader-key >>"$abs/keys"
        echo '{"apiKey":{"apiKey":"reader-key"}}'
        ;;
    *) echo "unexpected: $method $path" >&2; exit 22 ;;
esac
STUB
printf '#!/bin/sh\n' >"$WORK/bin/sleep"
chmod +x "$WORK/bin/docker" "$WORK/bin/curl" "$WORK/bin/sleep"
PATH="$WORK/bin:$PATH"
export PATH

mkdir -p "$WORK/abs" "$WORK/data/audiobookshelf/config"
echo stack-key >"$WORK/abs/keys"
echo stack-key >"$WORK/data/audiobookshelf/config/pi-web-api-key"
echo '{"users":[{"id":"root1","username":"admin","type":"root"}]}' >"$WORK/abs/users"

SELECTED="shelfmark gluetun"
FAILS=""
# Usage: bootstrap [settings file the container fails to read]
bootstrap() {
    : >"$WORK/calls"
    rc=0
    UNREAD="${1:-none}" FAILS="$FAILS" SELECTED_SERVICES="$SELECTED" sh "$WORK/scripts/shelfmark-settings-bootstrap.sh" \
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
    '"gluetun,prowlarr,ntfy,audiobookshelf,*.test.local"'
ok "  the search language is DEFAULT_LANGUAGE's" "$(setting settings.json .BOOK_LANGUAGE)" '["fr"]'
ok "  and no direct-download mirror is set" "$(setting plugins/mirrors.json .AA_MIRROR_URLS)" '[]'

bootstrap
ok "a second run changes nothing" "$rc [$calls]" "0 []"

echo '{"NO_PROXY":"*.example.org,ntfy"}' >"$WORK/config/plugins/network.json"
bootstrap
ok "a host an admin added to No Proxy stays" "$rc $(setting plugins/network.json .NO_PROXY)" \
    '0 "*.example.org,ntfy,gluetun,prowlarr,audiobookshelf,*.test.local"'

echo '{"AUTH_METHOD":"none","OIDC_SCOPES":"kept"}' >"$WORK/config/plugins/security.json"
bootstrap "$WORK/config/plugins/security.json"
ok "a settings file that cannot be read fails the hook" "$rc [$calls]" "1 []"
contains "  with an error that names it" "$log" "ERROR: $WORK/config/plugins/security.json in pi-shelfmark cannot be read"
ok "  and it stays as it was" "$(cat "$WORK/config/plugins/security.json")" '{"AUTH_METHOD":"none","OIDC_SCOPES":"kept"}'
bootstrap
ok "the next run keeps the settings it does not manage" \
    "$rc $(setting plugins/security.json '[.AUTH_METHOD, .OIDC_SCOPES]')" '0 ["oidc","kept"]'

# --- The audiobooks Audiobookshelf already has ---

owned() {
    setting settings.json '[.LIBRARY_CHECK_AUDIOBOOKSHELF_ENABLED, .AUDIOBOOKSHELF_URL, .AUDIOBOOKSHELF_TOKEN]'
}
CHECKED='[true,"http://audiobookshelf","reader-key"]'
UNCHECKED='[null,null,null]'
ok "an Audiobookshelf that is not enabled is not checked" "$(owned)" "$UNCHECKED"

SELECTED="shelfmark gluetun audiobookshelf"
for request in "GET /api/users" "POST /api/users" "POST /api/api-keys"; do
    FAILS="$request"
    bootstrap
    ok "a failed $request fails the hook" "$rc $(owned)" "1 $UNCHECKED"
    contains "  with an error" "$log" "ERROR: "
    echo '{"users":[]}' >"$WORK/abs/users"
done
FAILS=stopped
bootstrap
ok "an Audiobookshelf that is not running is left alone" "$rc [$calls] $(owned)" "0 [] $UNCHECKED"

FAILS=""
bootstrap
ok "once Audiobookshelf is enabled, Shelfmark checks it" "$rc $(owned)" "0 $CHECKED"
ok "  with one restart" "$(printf '%s\n' "$calls" | grep -c restart)" 1
ok "  through a plain account that cannot download" \
    "$(jq -c '[.username, .type, .isActive, .permissions.download]' "$WORK/abs/new-user")" '["shelfmark","user",true,false]'
ok "  whose key it gets, not the stack's" "$(jq -r .userId "$WORK/abs/new-key")" reader1
lacks "  and no key is in the log" "$log" "-key"

bootstrap
ok "a second run changes nothing there" "$rc [$calls]" "0 []"

FAILS="GET /api/me"
bootstrap
ok "a server that does not answer fails the hook, and the key stays" "$rc [$calls] $(owned)" "1 [] $CHECKED"
FAILS=""

# Usage: edit_settings <jq filter>, as an admin does in Shelfmark
edit_settings() {
    jq -c "$1" "$WORK/config/settings.json" >"$WORK/edited"
    mv "$WORK/edited" "$WORK/config/settings.json"
}

edit_settings '.LIBRARY_CHECK_AUDIOBOOKSHELF_ENABLED = false'
echo stack-key >"$WORK/abs/keys"
bootstrap
ok "a refused key is replaced, for the same account" "$rc $(printf '%s' "$calls" | tr '\n' ' ')" \
    "0 POST /api/api-keys"
ok "  and a check an admin turned off stays off" "$(owned)" '[false,"http://audiobookshelf","reader-key"]'

SELECTED="shelfmark gluetun"
bootstrap
ok "without Audiobookshelf the check goes" "$rc $(owned)" "0 $UNCHECKED"

SELECTED="shelfmark gluetun audiobookshelf"
echo '{"users":[{"id":"root1","username":"shelfmark","type":"admin"}]}' >"$WORK/abs/users"
bootstrap
ok "an administrator who has the account's name gives no key" "$rc [$calls] $(owned)" "1 [] $UNCHECKED"

edit_settings '.AUDIOBOOKSHELF_URL = "http://elsewhere"'
bootstrap
ok "another Audiobookshelf set by hand is left" "$rc [$calls] $(owned)" '0 [] [null,"http://elsewhere",null]'

finish
