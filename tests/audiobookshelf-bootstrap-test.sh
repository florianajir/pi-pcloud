#!/bin/sh
# Tests for when scripts/audiobookshelf-bootstrap.sh fails: an Audiobookshelf
# that did not take the sign-in through Authelia, or another of its settings, has
# to show in its exit status, which CI's boot and `make enable` read. Stub `curl`
# and `docker` play its API and its container. Run with `make test`.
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
cp "$REPO_DIR/scripts/audiobookshelf-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'HOST_NAME=test.local\nEMAIL=me@example.com\nADMIN_USER=admin\nPASSWORD=%s\nDATA_LOCATION=%s\n' \
    "$AWKWARD" "$WORK/data" >"$WORK/.env"

# FAILS: the request that fails, "<method> <path>", or a word the stubs look for.
# Audiobookshelf's state is in $WORK/abs, with what /init and /login were sent;
# $WORK/calls has every write to it, and its restarts.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    ps*) [ "$FAILS" = stopped ] || echo pi-audiobookshelf ;;
    inspect*) echo "192.0.2.20 pi-audiobookshelf" ;;
    restart*) echo restart >>"$WORK/calls"; [ "$FAILS" != restart ] ;;
    "exec pi-authelia"*)
        [ "$FAILS" != discovery ] || exit 1
        echo '{"issuer":"https://auth.test.local","authorization_endpoint":"a","token_endpoint":"t","userinfo_endpoint":"u","jwks_uri":"j"}'
        ;;
    *) exit 1 ;;
esac
STUB
cat >"$WORK/bin/curl" <<'STUB'
#!/bin/sh
method=GET
for arg in "$@"; do
    case "$arg" in
        POST | PATCH | DELETE) method="$arg" ;;
        http://*) path="${arg#http://pi-audiobookshelf}" ;;
    esac
done
abs="$WORK/abs"
[ "$method" = GET ] || [ "$path" = /login ] || echo "$method $path" >>"$WORK/calls"
[ "$FAILS" != "$method $path" ] || exit 22
[ "$FAILS" != comeback ] || ! grep -q restart "$WORK/calls" || exit 7
case "$method $path" in
    "GET /healthcheck") ;;
    "GET /status") cat "$abs/status" ;;
    "POST /init") cat >"$abs/init"; echo '{"isInit":true}' >"$abs/status" ;;
    "POST /login") cat >"$abs/login"; echo '{"user":{"accessToken":"password-token"}}' ;;
    "GET /api/me") cat "$abs/me" ;;
    "PATCH /api/users/u1") sed 's/^{/{"id":"u1",/' >"$abs/me" ;;
    "GET /api/api-keys") echo '{"apiKeys":[]}' ;;
    "POST /api/api-keys") echo '{"apiKey":{"apiKey":"key"}}' ;;
    "GET /api/auth-settings") cat "$abs/settings" ;;
    # Audiobookshelf answers 200 to a setting it passes over, too.
    "PATCH /api/auth-settings")
        if [ "$FAILS" = ignored ]; then jq -c 'del(.authOpenIDIssuerURL)'; else cat; fi >"$abs/settings"
        ;;
    "GET /api/libraries") cat "$abs/libraries" ;;
    "POST /api/libraries") printf '{"libraries":[%s]}' "$(cat)" >"$abs/libraries" ;;
    *) echo "unexpected: $method $path" >&2; exit 22 ;;
esac
STUB
printf '#!/bin/sh\n' >"$WORK/bin/sleep"
chmod +x "$WORK/bin/docker" "$WORK/bin/curl" "$WORK/bin/sleep"
PATH="$WORK/bin:$PATH"
export PATH

# An Audiobookshelf that was never configured, next to an Authelia that is ready.
fresh() {
    rm -rf "$WORK/abs" "$WORK/data/audiobookshelf"
    mkdir -p "$WORK/abs" "$WORK/data/audiobookshelf/config"
    echo '{"isInit":false}' >"$WORK/abs/status"
    echo '{"id":"u1","email":null}' >"$WORK/abs/me"
    echo '{"authActiveAuthMethods":["local"],"authOpenIDIssuerURL":null}' >"$WORK/abs/settings"
    echo '{"libraries":[]}' >"$WORK/abs/libraries"
    echo 'client_id: audiobookshelf' >"$AUTHELIA/configuration.yml"
    printf '%s\n' "$AWKWARD" >"$AUTHELIA/secrets/oidc_audiobookshelf_secret.txt"
}

# The same with its root account and API key: sign-in and the library are left.
with_account() {
    fresh
    echo '{"isInit":true}' >"$WORK/abs/status"
    echo '{"id":"u1","email":"me@example.com"}' >"$WORK/abs/me"
    echo key >"$WORK/data/audiobookshelf/config/pi-web-api-key"
}

# Usage: bootstrap [what goes wrong]
bootstrap() {
    : >"$WORK/calls"
    rc=0
    FAILS="${1:-}" sh "$WORK/scripts/audiobookshelf-bootstrap.sh" >"$WORK/log" 2>&1 || rc=$?
    log="$(cat "$WORK/log")"
    calls="$(cat "$WORK/calls")"
}

# Usage: fails <description> <what the error names>
fails() {
    ok "$1 fails the hook" "$rc" 1
    contains "  with an error that names the cause" "$(grep 'ERROR: ' "$WORK/log")" "$2"
}

# The same, for what leaves nobody able to sign in through Authelia.
# Usage: sign_in_fails <description> <what the error names>
sign_in_fails() {
    fails "$@"
    contains "  and one that names the sign-in" "$(grep 'ERROR: ' "$WORK/log")" "sign-in through Authelia"
}

methods() {
    jq -c .authActiveAuthMethods "$WORK/abs/settings"
}

fresh
bootstrap
ok "a fresh Audiobookshelf takes everything" "$rc" 0
lacks "  with no error" "$log" "ERROR"
lacks "  nor warning" "$log" "WARNING"
ok "  sign-in is through Authelia only" "$(methods)" '["openid"]'
ok "  with the client secret Authelia has" "$(jq -r .authOpenIDClientSecret "$WORK/abs/settings")" "$AWKWARD"
ok "  the root account's password is PASSWORD" "$(jq -r .newRoot.password "$WORK/abs/init")" "$AWKWARD"
ok "  as the hook then signs in" "$(jq -r '"\(.username) \(.password)"' "$WORK/abs/login")" "admin $AWKWARD"
contains "  and the library is there" "$calls" "POST /api/libraries"
api_key_file="$WORK/data/audiobookshelf/config/pi-web-api-key"
ok "  and the API key, for its owner alone" "$(cat "$api_key_file") $(stat -c %a "$api_key_file")" "key 600"
bootstrap
ok "a second run changes nothing and says nothing" "$rc [$calls] [$log]" "0 [] []"

bootstrap discovery
ok "an Authelia that does not answer leaves its documented endpoints" \
    "$rc $(jq -r .authOpenIDTokenURL "$WORK/abs/settings")" "0 https://auth.test.local/api/oidc/token"

fresh
bootstrap stopped
ok "an Audiobookshelf that is not running is left alone" "$rc [$calls]" "0 []"

# --- Before anything can be configured ---

fresh
bootstrap "GET /healthcheck"
sign_in_fails "an API that does not answer" "does not answer"
bootstrap "GET /status"
sign_in_fails "a status that cannot be read" "/status"
bootstrap "POST /init"
sign_in_fails "a root account that is refused" "/init"
bootstrap "POST /login"
sign_in_fails "an Audiobookshelf that takes no credential" "pi-web-api-key"

# --- Sign-in ---

with_account
rm "$AUTHELIA/configuration.yml"
bootstrap
sign_in_fails "an Authelia without its client files" "client files"
contains "  once the library is created" "$calls" "POST /api/libraries"

with_account
: >"$AUTHELIA/secrets/oidc_audiobookshelf_secret.txt"
bootstrap
sign_in_fails "an empty client secret" "client secret"

with_account
bootstrap "GET /api/auth-settings"
sign_in_fails "settings that cannot be read" "settings cannot be read"

with_account
bootstrap "PATCH /api/auth-settings"
sign_in_fails "settings that are refused" "refused the settings"

with_account
bootstrap ignored
sign_in_fails "a setting that is passed over" "did not keep them"

with_account
bootstrap restart
sign_in_fails "an Audiobookshelf that does not restart" "Could not restart"

with_account
bootstrap comeback
sign_in_fails "an Audiobookshelf that does not come back from the restart" "did not come back"

# --- The other steps: sign-in is still set up ---

fresh
bootstrap "POST /api/api-keys"
fails "an API key that is refused" "could not create an Audiobookshelf API key"
ok "  and local logins stay on" "$(methods)" '["local","openid"]'

fresh
bootstrap "PATCH /api/users/u1"
fails "an email that is refused" "root account's email"
ok "  once sign-in is set up" "$(methods)" '["openid"]'

with_account
bootstrap "POST /api/libraries"
fails "a library that is refused" "creating the Audiobookshelf library failed"

finish
