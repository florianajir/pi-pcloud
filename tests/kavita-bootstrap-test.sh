#!/bin/sh
# Tests for when Kavita's two hooks fail: a library or a setting Kavita did not
# take has to show in their exit status, which CI's boot and `make enable` read,
# while a Kavita without an account yet is only left for later. Stub `curl` and
# `docker` play its API and its container. Run with `make test`.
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
cp "$REPO_DIR/scripts/kavita-library-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
# The container's /config is $WORK/kavita.
sed "s|\"/config/|\"$WORK/kavita/|" "$REPO_DIR/scripts/kavita-oidc-bootstrap.sh" \
    >"$WORK/scripts/kavita-oidc-bootstrap.sh"
printf 'HOST_NAME=test.local\nDATA_LOCATION=%s\n' "$WORK/data" >"$WORK/.env"
echo 'client_id: kavita' >"$AUTHELIA/configuration.yml"
printf '%s\n' "$AWKWARD" >"$AUTHELIA/secrets/oidc_kavita_secret.txt"
# Stands in for the script that reads the key out of Kavita's database.
cat >"$WORK/scripts/kavita-admin-api-key.py" <<'STUB'
import os
if os.environ["FAILS"] == "key":
    raise SystemExit(1)
print(open(os.environ["WORK"] + "/kavita/key").read().strip(), end="")
STUB

# FAILS: the request Kavita refuses, "<method> <path>[ <library>]", or a word the
# stubs look for. Kavita's state is in $WORK/kavita; $WORK/calls has every write
# to it.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    ps*) [ "$FAILS" = stopped ] || echo pi-kavita ;;
    inspect*) echo "192.0.2.20 pi-kavita" ;;
    "exec -i pi-kavita curl"*)
        cat >/dev/null
        case "$FAILS" in
            token) echo '{"title":"Unauthorized"}' ;;
            silent-token) exit 7 ;;
            *) echo '{"token":"jwt"}' ;;
        esac
        ;;
    "exec -i pi-kavita sh"*) shift 3; exec "$@" ;;
    "exec pi-kavita sh"*)
        [ "$FAILS" != exec ] || { echo "Error response from daemon: container is not running" >&2; exit 1; }
        shift 2
        exec "$@"
        ;;
    "compose restart kavita") ;;
    *) echo "unexpected: docker $*" >&2; exit 1 ;;
esac
STUB
cat >"$WORK/bin/curl" <<'STUB'
#!/bin/sh
method=GET
for arg in "$@"; do
    case "$arg" in
        POST) method=POST ;;
        http://*) path="${arg#http://pi-kavita:5000/api/}" ;;
    esac
done
kavita="$WORK/kavita"
if [ "$method" = GET ]; then
    [ "$FAILS" != "GET $path" ] || exit 7
    [ "$FAILS" != "unauthorized $path" ] || { echo '{"status":401}'; exit 0; }
    case "$path" in
        health) ;;
        Settings) cat "$kavita/settings" ;;
        Library/libraries) cat "$kavita/libraries" ;;
        *) echo "unexpected: GET $path" >&2; exit 22 ;;
    esac
    exit 0
fi
cat >"$WORK/body"
name="$(jq -r '.name // empty' "$WORK/body")"
call="POST $path${name:+ $name}"
echo "$call" >>"$WORK/calls"
[ "$FAILS" != "$call" ] || { printf 400; exit 0; }
case "$path" in
    Settings) cp "$WORK/body" "$kavita/settings" ;;
    Library/*)
        jq -c --slurpfile new "$WORK/body" '
            ($new[0] | .libraryFileTypes = .fileGroupTypes) as $library
            | map(select(.name != $library.name)) as $others
            | $others + [$library | if .id == 0 then .id = ($others | length) + 1 else . end]
        ' "$kavita/libraries" >"$kavita/new" && mv "$kavita/new" "$kavita/libraries"
        ;;
esac
printf 200
STUB
printf '#!/bin/sh\n' >"$WORK/bin/sleep"
chmod +x "$WORK/bin/docker" "$WORK/bin/curl" "$WORK/bin/sleep"
PATH="$WORK/bin:$PATH"
export PATH

# A Kavita whose admin has just registered.
fresh() {
    rm -rf "$WORK/kavita"
    mkdir -p "$WORK/kavita"
    echo admin-key >"$WORK/kavita/key"
    echo '{"TokenKey":"kept"}' >"$WORK/kavita/appsettings.json"
    echo '{"allowStatCollection":true,"oidcConfig":{"defaultLibraries":[]}}' >"$WORK/kavita/settings"
    echo '[]' >"$WORK/kavita/libraries"
}

# Usage: bootstrap <library | oidc> [what goes wrong]
bootstrap() {
    : >"$WORK/calls"
    rc=0
    FAILS="${2:-}" env -u KAVITA_CONTAINER -u KAVITA_URL_DOCKER \
        sh "$WORK/scripts/kavita-$1-bootstrap.sh" >"$WORK/log" 2>&1 || rc=$?
    log="$(cat "$WORK/log")"
    calls="$(paste -sd, "$WORK/calls")"
}

# Usage: fails <description> <what the error names>
fails() {
    ok "$1 fails the hook" "$rc" 1
    contains "  with an error that names it" "$(grep 'ERROR: ' "$WORK/log" || true)" "$2"
}

# --- Libraries ---

fresh
bootstrap library
every_write="$calls"
ok "a new Kavita takes every library, and shows them to new accounts" "$rc $every_write" \
    "0 POST Library/create Comics,POST Library/create Manga,POST Library/create Books,POST Library/create Magazines,POST Settings"
lacks "  with no error" "$log" "ERROR"
bootstrap library
ok "a second run changes nothing and says nothing" "$rc [$calls] [$log]" "0 [] []"

jq -c 'map(if .name == "Comics" or .name == "Books" then .folders = ["/elsewhere"] else . end)' \
    "$WORK/kavita/libraries" >"$WORK/drifted"
cp "$WORK/drifted" "$WORK/kavita/libraries"
bootstrap library "POST Library/update Comics"
fails "a library Kavita refuses to update" "updating Kavita library 'Comics' returned HTTP 400"
ok "  once the others are" "$calls" "POST Library/update Comics,POST Library/update Books"

fresh
bootstrap library "POST Library/create Comics"
fails "a library Kavita refuses to create" "creating Kavita library 'Comics' returned HTTP 400"
ok "  once every other write is made" "$calls" "$every_write"

fresh
bootstrap library "POST Settings"
fails "default libraries Kavita refuses" "default libraries of new accounts returned HTTP 400"

for answer in GET unauthorized; do
    fresh
    bootstrap library "$answer Library/libraries"
    fails "a list of libraries that cannot be read ($answer)" "could not list Kavita's libraries"
    ok "  and nothing is written" "$calls" ""

    fresh
    bootstrap library "$answer Settings"
    fails "settings that cannot be read ($answer)" "could not read Kavita's settings"
    contains "  once the libraries are created" "$calls" "POST Library/create Magazines"
done

# --- Provisioning, roles and usage statistics ---

fresh
bootstrap oidc
ok "a new Kavita takes the settings" "$rc $calls" "0 POST Settings"
ok "  usage statistics off" "$(jq .allowStatCollection "$WORK/kavita/settings")" false
ok "  its own address, which Kobo Sync shows people" "$(jq -r .hostName "$WORK/kavita/settings")" https://kavita.test.local
ok "  the client secret Authelia has" "$(jq -r .OpenIdConnectSettings.Secret "$WORK/kavita/appsettings.json")" "$AWKWARD"
ok "  and its own keys kept on disk" "$(jq -r .TokenKey "$WORK/kavita/appsettings.json")" kept
bootstrap oidc
ok "a second run changes nothing and says nothing" "$rc [$calls] [$log]" "0 [] []"

fresh
bootstrap oidc "POST Settings"
fails "settings Kavita refuses" "settings returned HTTP 400"
for answer in GET unauthorized; do
    bootstrap oidc "$answer Settings"
    fails "settings that cannot be read ($answer)" "Could not read Kavita's settings"
done

fresh
bootstrap oidc exec
fails "a file on disk that cannot be read" "$WORK/kavita/appsettings.json in pi-kavita cannot be read"
ok "  and it stays as it was" "$(cat "$WORK/kavita/appsettings.json")" '{"TokenKey":"kept"}'

fresh
rm "$WORK/kavita/appsettings.json"
bootstrap oidc
ok "one Kavita has not written yet is created" \
    "$rc $(jq -c '[.OpenIdConnectSettings.ClientId, .TokenKey]' "$WORK/kavita/appsettings.json")" '0 ["kavita",null]'

# --- What both start from ---

for hook in library oidc; do
    fresh
    for answer in key token silent-token; do
        bootstrap "$hook" "$answer"
        fails "$hook: an API key that cannot be used ($answer)" "admin API key"
        ok "  and nothing is written" "$calls" ""
    done

    : >"$WORK/kavita/key"
    bootstrap "$hook"
    ok "$hook: a Kavita without an admin is left for later" "$rc [$calls]" "0 []"
    contains "  and says so" "$log" "no Kavita admin API key yet"
done

fresh
bootstrap library stopped
ok "a Kavita that is not running is left alone" "$rc [$calls]" "0 []"

finish
