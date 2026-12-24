#!/bin/sh
# Tests for when scripts/homepage-widgets-bootstrap.sh fails: a widget left without
# its key has to show in the exit status, which CI's boot and `make enable` read,
# once the other widgets have theirs. Stub `docker` and `curl` play the services.
# Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

SECRETS="$WORK/config/homepage/secrets"
mkdir -p "$WORK/scripts" "$WORK/bin" "$WORK/data/audiobookshelf/config" \
    "$WORK/config/lidarr" "$WORK/config/backrest" "$WORK/config/qbittorrent"
cp "$REPO_DIR/scripts/homepage-widgets-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" \
    "$REPO_DIR/scripts/run-if-enabled.sh" "$WORK/scripts/"
printf 'ADMIN_USER=admin\nPASSWORD=pw\nDATA_LOCATION=%s\n' "$WORK/data" >"$WORK/.env"
echo stack-key >"$WORK/data/audiobookshelf/config/pi-web-api-key"
# Stands in for the script that reads the key out of Kavita's database.
cat >"$WORK/scripts/kavita-admin-api-key.py" <<'STUB'
import os
if os.environ["FAILS"] == "kavita.db":
    raise SystemExit(1)
if os.environ["FAILS"] != "no-admin":
    print("kavita-key", end="")
STUB

# FAILS: what goes wrong, a word the stubs look for or Audiobookshelf's failing
# request, "<method> <path>". STOPPED: the services that do not run. $WORK/abs
# and $WORK/expires hold what Audiobookshelf and Headscale know of Homepage's keys;
# $WORK/calls has every write to either.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    ps*)
        for name in prowlarr headscale kavita audiobookshelf changedetection; do
            case " $STOPPED " in *" $name "*) ;; *) echo "pi-$name" ;; esac
        done
        ;;
    inspect*) echo "192.0.2.20 pi-audiobookshelf" ;;
    "exec pi-prowlarr cat /config/config.xml") cat "$WORK/prowlarr.xml" ;;
    "exec pi-headscale headscale nodes list"*)
        [ "$FAILS" = no-node ] && echo '[{"id":1,"name":"phone"}]' ||
            echo '[{"id":1,"name":"phone"},{"id":3,"name":"tailscale"}]'
        ;;
    "exec pi-headscale headscale apikeys list"*)
        printf '[{"id":7,"prefix":"hskey-api-old-***","expiration":{"seconds":%s}},' "$(cat "$WORK/expires")"
        printf '{"id":8,"prefix":"hskey-api-new-***","expiration":{"seconds":9999999999}}]\n'
        ;;
    "exec pi-headscale headscale apikeys create"*)
        echo "headscale create" >>"$WORK/calls"
        [ "$FAILS" != create ] || exit 1
        echo '"hskey-api-new-secret"'
        ;;
    "exec pi-headscale headscale apikeys expire --id"*) echo "headscale expire ${*##* }" >>"$WORK/calls" ;;
    "exec pi-changedetection python3"*) [ "$FAILS" = no-token ] || printf changedetection-key ;;
    *) echo "unexpected: docker $*" >&2; exit 1 ;;
esac
STUB
cat >"$WORK/bin/curl" <<'STUB'
#!/bin/sh
method=GET
status=
for arg in "$@"; do
    case "$arg" in
        POST | DELETE) method="$arg" ;;
        '%{http_code}') status=asked ;;
        http://*) path="${arg#http://pi-audiobookshelf}" ;;
    esac
done
token="$(sed -n 's/^Authorization: Bearer //p' <&3)"
[ "$method" = GET ] || echo "$method $path" >>"$WORK/calls"
[ "$FAILS" != "$method $path" ] || exit 22
[ "$FAILS" != credentials ] || exit 22
[ "$token" = stack-key ] || [ "$token" = "$(cat "$WORK/abs" 2>/dev/null)" ] || {
    [ -z "$status" ] || { printf 401; exit 0; }
    exit 22
}
if [ -n "$status" ]; then
    [ "$FAILS" != unavailable ] || { printf 503; exit 0; }
    [ "$FAILS" != timeout ] || { printf 000; exit 28; }
    printf 200
    exit 0
fi
case "$method $path" in
    "GET /api/me") [ "$FAILS" = no-user ] && echo '{}' || echo '{"id":"u1"}' ;;
    "GET /api/api-keys")
        if [ -e "$WORK/abs" ]; then
            echo '{"apiKeys":[{"id":"k0","name":"pi-web"},{"id":"k1","name":"homepage"}]}'
        else
            echo '{"apiKeys":[{"id":"k0","name":"pi-web"}]}'
        fi
        ;;
    "DELETE /api/api-keys/k1") rm "$WORK/abs" ;;
    "POST /api/api-keys")
        [ "$(jq -c .)" = '{"name":"homepage","userId":"u1","isActive":true}' ] || exit 22
        [ "$FAILS" = inactive ] || echo abs-key >"$WORK/abs"
        echo '{"apiKey":{"apiKey":"abs-key"}}'
        ;;
    *) echo "unexpected: $method $path" >&2; exit 22 ;;
esac
STUB
printf '#!/bin/sh\n' >"$WORK/bin/sleep"
chmod +x "$WORK/bin/docker" "$WORK/bin/curl" "$WORK/bin/sleep"
PATH="$WORK/bin:$PATH"
export PATH

# Every widget's file but the two this hook does not fill: Immich's key is pasted
# by hand, Paperless's comes from its own hook.
FILES="$(sed -n "/^WIDGET_SECRET_FILES='/,/'\$/p" "$REPO_DIR/scripts/homepage-pre-start.sh" |
    grep -oE '[a-z]+(_[a-z]+)+' | grep -vxE 'immich_api_key|paperless_api_key' | sort)"

# The files scripts/homepage-pre-start.sh leaves empty, next to services that all
# have a key to give.
fresh() {
    rm -rf "$SECRETS" "$WORK/abs"
    mkdir -p "$SECRETS"
    for file in $FILES; do : >"$SECRETS/$file"; done
    echo 9999999999 >"$WORK/expires"
    echo '<Config><ApiKey>prowlarr-key</ApiKey></Config>' >"$WORK/prowlarr.xml"
    echo LIDARR__AUTH__APIKEY=lidarr-key >"$WORK/config/lidarr/lidarr.env"
    echo BACKREST_AUTH_PASSWORD=backrest-pw >"$WORK/config/backrest/backrest.env"
    echo QBITTORRENT_PASSWORD=qbittorrent-pw >"$WORK/config/qbittorrent/qbittorrent.env"
}

OPTIONAL=prowlarr,lidarr,kavita,audiobookshelf,changedetection,qbittorrent

# Usage: bootstrap [what goes wrong] [stopped services] [enabled profiles]
bootstrap() {
    : >"$WORK/calls"
    rc=0
    FAILS="${1:-}" STOPPED="${2:-}" COMPOSE_PROFILES="${3-$OPTIONAL}" \
        sh "$WORK/scripts/homepage-widgets-bootstrap.sh" >"$WORK/log" 2>&1 || rc=$?
    log="$(cat "$WORK/log")"
    calls="$(paste -sd, "$WORK/calls")"
}

# The files that hold no key.
without_key() {
    for file in $FILES; do
        [ -f "$SECRETS/$file" ] && [ -s "$SECRETS/$file" ] || echo "$file"
    done | paste -sd' ' -
}

# Usage: fails <description> <what the error names> <the only files without a key>
fails() {
    ok "$1 fails the hook" "$rc" 1
    contains "  with an error that names the widget and the cause" "$(grep 'ERROR: ' "$WORK/log")" "$2"
    ok "  once every other widget has its key" "$(without_key)" "$3"
}

fresh
bootstrap
ok "every widget gets its key" "$rc [$(without_key)]" "0 []"
ok "  each its own" "$(cd "$SECRETS" && for file in $FILES; do printf '%s ' "$(cat "$file")"; done)" \
    "abs-key backrest-pw changedetection-key hskey-api-new-secret 3 kavita-key lidarr-key prowlarr-key qbittorrent-pw "
lacks "  with no error" "$log" "ERROR"
lacks "  nor warning" "$log" "WARNING"
bootstrap
ok "a second run changes nothing and says nothing" "$rc [$calls] [$log]" "0 [] []"

# --- Nothing to configure ---

fresh
bootstrap no-admin
ok "a Kavita without an admin is left for later" "$rc [$(without_key)]" "0 [kavita_api_key]"
contains "  and said so" "$log" "no Kavita admin API key found yet"

fresh
bootstrap "" "prowlarr headscale kavita audiobookshelf changedetection"
ok "nor is a stopped service a failure" "$rc [$(without_key)]" \
    "0 [$(printf '%s\n' $FILES | grep -vxE 'backrest_password|lidarr_api_key|qbittorrent_password' | paste -sd' ' -)]"

# As `make disable` runs it: the containers are still up.
fresh
rm "$WORK/prowlarr.xml" "$WORK/config/lidarr/lidarr.env" "$WORK/config/qbittorrent/qbittorrent.env"
bootstrap no-token "" ""
ok "nor is a service being disabled, whatever is wrong with it" "$rc [$(without_key)]" \
    "0 [$(printf '%s\n' $FILES | grep -vE 'backrest|headscale' | paste -sd' ' -)]"

# --- A key that cannot be read ---

fresh
rm "$WORK/prowlarr.xml"
bootstrap
fails "an unreadable config.xml" "Prowlarr widget: could not read the API key in its config.xml" prowlarr_api_key

fresh
: >"$WORK/config/lidarr/lidarr.env"
bootstrap
fails "a Lidarr key missing from its env file" "Lidarr widget: could not read LIDARR__AUTH__APIKEY" lidarr_api_key

fresh
rm "$WORK/config/backrest/backrest.env"
bootstrap
fails "a missing Backrest env file" "Backrest widget: could not read BACKREST_AUTH_PASSWORD" backrest_password

fresh
: >"$WORK/config/qbittorrent/qbittorrent.env"
bootstrap
fails "a qBittorrent password missing from its env file" \
    "qBittorrent widget: could not read QBITTORRENT_PASSWORD" qbittorrent_password

fresh
bootstrap kavita.db
fails "an unreadable Kavita database" "Kavita widget: could not read" kavita_api_key

fresh
bootstrap no-token
fails "a changedetection.io without a token" "changedetection.io's API token" changedetection_api_key

# --- Headscale ---

fresh
bootstrap no-node
fails "a Pi that Headscale does not list" "Headscale widget: could not read the ID" headscale_node_id

fresh
bootstrap create
fails "a Headscale key that is refused" "Failed to create Headscale API key" headscale_api_key

fresh
printf hskey-api-old-secret >"$SECRETS/headscale_api_key"
date +%s >"$WORK/expires"
bootstrap
ok "a Headscale key about to expire is replaced, then expired" \
    "$rc $(cat "$SECRETS/headscale_api_key") $(grep headscale "$WORK/calls" | paste -sd, -)" \
    "0 hskey-api-new-secret headscale create,headscale expire 7"

# --- Audiobookshelf ---

fresh
bootstrap credentials
fails "an Audiobookshelf that takes no credential" "Audiobookshelf widget: " audiobookshelf_api_key

fresh
bootstrap "GET /api/api-keys"
fails "an Audiobookshelf whose keys cannot be read" "could not list Audiobookshelf API keys" audiobookshelf_api_key
ok "  and no key is added" "$(grep api-keys "$WORK/calls" || true)" ""

fresh
bootstrap no-user
fails "an Audiobookshelf whose user cannot be read" "could not read the Audiobookshelf user id" audiobookshelf_api_key

fresh
bootstrap "POST /api/api-keys"
fails "an Audiobookshelf that creates no key" "could not create an Audiobookshelf API key" audiobookshelf_api_key

fresh
bootstrap inactive
fails "a new key that Audiobookshelf refuses" "refuses the API key called 'homepage'" audiobookshelf_api_key

fresh
echo other-key >"$WORK/abs"
printf dead-key >"$SECRETS/audiobookshelf_api_key"
bootstrap
ok "a key Audiobookshelf refuses is replaced, not added to" \
    "$rc $(cat "$SECRETS/audiobookshelf_api_key") $(grep api-keys "$WORK/calls" | paste -sd, -)" \
    "0 abs-key DELETE /api/api-keys/k1,POST /api/api-keys"

for failure in unavailable timeout; do
    fresh
    echo abs-key >"$WORK/abs"
    printf abs-key >"$SECRETS/audiobookshelf_api_key"
    bootstrap "$failure"
    fails "a key that cannot be checked ($failure)" "Audiobookshelf widget: could not check its API key" ""
    ok "  and that key is kept" \
        "$(cat "$SECRETS/audiobookshelf_api_key") $(grep api-keys "$WORK/calls" || true)" "abs-key "
done

# --- A key that cannot be written: the steps with more to them than storing it ---

for unwritable in kavita_api_key audiobookshelf_api_key headscale_api_key; do
    fresh
    rm "$SECRETS/$unwritable"
    mkdir "$SECRETS/$unwritable"
    bootstrap
    fails "a $unwritable that cannot be written" "could not write $SECRETS/$unwritable" "$unwritable"
done
contains "  and Headscale's is to be expired by hand" "$log" "headscale apikeys expire"

finish
