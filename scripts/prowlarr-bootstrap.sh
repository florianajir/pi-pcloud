#!/bin/sh
# Bootstrap Prowlarr (idempotent):
#   1. register qBittorrent as a download client
#   2. point a health/update notification at ntfy
# Each fails the hook when it cannot, so rotate-secret.sh can report the password
# it left behind.
# Every call runs inside the Prowlarr container: qBittorrent is gluetun:8080 and
# the Prowlarr API localhost:9696. The API key is read straight from config.xml
# (rendered by prowlarr-pre-start.sh). A post-start hook, so it runs after
# compose up.

set -eu

. "$(dirname "$0")/lib.sh"

PROWLARR_CONTAINER="${PROWLARR_CONTAINER:-pi-prowlarr}"
QB_CLIENT_NAME="qBittorrent"
QB_HOST="gluetun"
QB_PORT="8080"
QB_USER="$(get_env_value ADMIN_USER)"
# Per-release category mapping on the download client: Prowlarr resolves the
# qBittorrent category as `GetCategoryForRelease(release) ?? Settings.Category`, and
# matches parent categories too. Anything unmapped falls back to the client default
# and stays out of Kavita's library.
# newznab has no manga category - manga ships as 7030 Books/Comics, the same id as
# comics - so 7030 goes to manga here. Comics reach the comics category only through
# a tracker's own id (below); otherwise they come from Kapowarr, which imports into
# its own root folder.
# Audiobooks are 3030 Audio/Audiobook, a sibling of the music ids under 3000 rather
# than a Books subcategory; mapped on its own so 3010 MP3 and 3040 Lossless keep
# falling through to the client default. Shelfmark's own grabs bypass this map - it
# adds them to qBittorrent itself, under QBITTORRENT_CATEGORY_AUDIOBOOK.
#
# 7000, the bare Books parent, is mapped even though it says nothing about *which*
# kind of book: several indexers declare no Books subcategory at all, so without it
# every book grab from them would land in the client default, which nothing indexes.
# Wrong library beats invisible.
#
# Some trackers send their own category ids in release.Categories next to the newznab
# ones, and the map intersects raw ints, so those work as mappings where they say more
# than the newznab id does: 107102/107104 (comics), 107103 (manga) and 107105
# (audiobooks) from a tracker that collapses all four to 7000 for newznab; 117084,
# 156719 and 111160, an anime tracker's Literature ids, which are manga; 107010, the
# Mags id a tracker always sends beside 7010. Tracker ids that only rename a newznab
# leaf are left out: they would add lines that drift and route nothing new.
#
# ORDER MATTERS. Prowlarr takes the first mapping in list order whose ids intersect
# the release's, not the most specific one:
#
#   - books must stay LAST, because 7000 is a catch-all: a release that carries the
#     parent beside a specific id ([7000,107105] for an audiobook) would otherwise
#     land in the Book library.
#   - manga and magazines must stay above books for the same reason, so indexers
#     that report a leaf *and* its parent ([7030,7000]) still reach the leaf's category.
#
# 7010 Books/Mags is the one Books leaf naming a kind rather than a format, so it gets
# its own destination. 7020 Books/EBook stays with books on purpose: monthly magazine
# rips and ordinary ebooks both arrive as 7020, with nothing to tell them apart.
QB_CATEGORY_MAP='[
  {"clientCategory":"comics","categories":[107102,107104]},
  {"clientCategory":"manga","categories":[7030,107103,117084,156719,111160]},
  {"clientCategory":"audiobooks","categories":[3030,107105]},
  {"clientCategory":"magazines","categories":[7010,107010]},
  {"clientCategory":"books","categories":[7000,7020,7040,7050,7060]}
]'
NTFY_ENV_FILE="$PROJECT_DIR/config/ntfy/ntfy.env"
NTFY_URL="http://ntfy"
NTFY_TOPIC="$(read_env_value_from_file "$NTFY_ENV_FILE" NTFY_PROWLARR_TOPIC)"
NTFY_NOTIFICATION_NAME="ntfy"
# What Prowlarr's API returns in place of a stored password.
MASKED_PASSWORD="********"
API="http://localhost:9696/api/v1"
MAX_RETRIES=60
RETRY_INTERVAL=5

px_curl() {
    docker exec "$PROWLARR_CONTAINER" curl -sS "$@"
}

px_write() {
    # px_write <POST|PUT> <path> ; JSON body on stdin. Echoes the HTTP status code.
    # docker exec needs -i so curl's --data @- actually receives the piped body.
    docker exec -i "$PROWLARR_CONTAINER" curl -sS -o /dev/null -w '%{http_code}' \
        -X "$1" -H "X-Api-Key: $KEY" -H "Content-Type: application/json" \
        --data @- "$API/$2"
}

get_api_key() {
    docker exec "$PROWLARR_CONTAINER" cat /config/config.xml 2>/dev/null | arr_api_key_from_xml
}

wait_for_prowlarr() {
    log_debug "Waiting for Prowlarr API..."
    if wait_for_cmd "$MAX_RETRIES" "$RETRY_INTERVAL" px_curl -f -H "X-Api-Key: $KEY" "$API/system/status"; then
        log_debug "Prowlarr API is ready"
        return 0
    fi
    log_warn "Prowlarr API did not become ready in time"
    return 1
}

# Creates the <resource> called <name>, or writes the stored one again: Prowlarr
# masks its password, so a rotated one cannot be told from the current. forceSave
# skips the test of each save, which messages ntfy or needs qBittorrent up.
# <filter> <password> turns the item on stdin into the one this stack wants.
# Usage: ensure_provider <resource> <implementation> <name> <filter> <password>
ensure_provider() {
    local resource="$1" implementation="$2" name="$3" filter="$4" password="$5"
    local existing="" current="" payload="" code=""
    existing="$(px_curl -f -H "X-Api-Key: $KEY" "$API/$resource" 2>/dev/null)" ||
        { log_error "Prowlarr did not answer its $resource list"; return 1; }
    current="$(printf '%s' "$existing" | jq -c --arg n "$name" '.[]? | select(.name==$n)' 2>/dev/null)"

    if [ -n "$current" ]; then
        payload="$(printf '%s' "$current" | "$filter" "$password")"
        code="$(printf '%s' "$payload" | px_write PUT "$resource/$(printf '%s' "$current" | jq -r '.id')?forceSave=true")"
        case "$code" in
            20*) ;;
            *)   log_error "Prowlarr $resource PUT returned HTTP $code"; return 1 ;;
        esac
        if [ "$(printf '%s' "$current" | "$filter" "$MASKED_PASSWORD")" = "$current" ]; then
            log_debug "$name $resource already present, password written again"
        else
            log "Updated Prowlarr's $name $resource"
        fi
        return 0
    fi

    payload="$(px_curl -H "X-Api-Key: $KEY" "$API/$resource/schema" 2>/dev/null |
        jq -c --arg i "$implementation" '.[] | select(.implementation == $i)' 2>/dev/null | "$filter" "$password")"
    [ -n "$payload" ] || { log_error "could not build the $name $resource from Prowlarr's schema"; return 1; }

    # Tested by Prowlarr even with forceSave, so its service has to answer by now.
    code="$(printf '%s' "$payload" | px_write POST "$resource")"
    case "$code" in
        20*) log "Added the $name $resource to Prowlarr" ;;
        *)   log_error "Prowlarr $resource POST returned HTTP $code"; return 1 ;;
    esac
}

# An ensure_provider filter. The password goes through the environment: jq's argv
# is in the host's process table. A stored client keeps its enabled state, and its
# login when ADMIN_USER is under the 3 characters qBittorrent accepts.
qbittorrent_client() {
    PX_QB_PASSWORD="$1" jq -c \
        --arg name "$QB_CLIENT_NAME" --arg host "$QB_HOST" --argjson port "$QB_PORT" \
        --arg user "$QB_USER" --argjson cats "$QB_CATEGORY_MAP" '
        ((.id // 0) != 0 and ($user | length) < 3) as $keep_login
        | .name = $name
        | if (.id // 0) == 0 then .enable = true else . end
        | .categories = $cats
        | .fields = ([.fields[]
            | if   $keep_login and (.name == "username" or .name == "password") then .
              elif .name == "host"     then .value = $host
              elif .name == "port"     then .value = $port
              elif .name == "username" then .value = $user
              elif .name == "password" then .value = $ENV.PX_QB_PASSWORD
              elif .name == "useSsl"   then .value = false
              else . end])
    ' 2>/dev/null
}

ensure_download_client() {
    local password=""

    # Asked of the selection, not of the running container, so a qBittorrent that
    # is merely down keeps its registration up to date. Disabling the profile is
    # not a request to unconfigure Prowlarr, so a stored client is left alone.
    if ! service_selected qbittorrent; then
        log_debug "qbittorrent is not enabled; leaving Prowlarr's download client alone"
        return 0
    fi

    password="$(read_env_value_from_file "$QBITTORRENT_ENV_FILE" QBITTORRENT_PASSWORD)"
    [ -n "$QB_USER" ] && [ -n "$password" ] || { log_error "ADMIN_USER or QBITTORRENT_PASSWORD not set; cannot register qBittorrent"; return 1; }
    ensure_provider downloadclient QBittorrent "$QB_CLIENT_NAME" qbittorrent_client "$password"
}

# An ensure_provider filter; the password stays out of argv, as above.
#
# onGrab stays off: AIOStreams' scraper triggers one "grab" per search result to
# read its infoHash, enough to exhaust Prowlarr's ntfy quota and drop health
# alerts. Shelfmark and qBittorrent announce the real ones.
ntfy_notification() {
    PX_NTFY_PASSWORD="$1" jq -c \
        --arg name "$NTFY_NOTIFICATION_NAME" --arg url "$NTFY_URL" --arg topic "$NTFY_TOPIC" --arg user "prowlarr" '
        .name = $name
        | .onGrab = false
        | .onHealthIssue = true
        | .onHealthRestored = true
        | .onApplicationUpdate = true
        | .fields = ([.fields[]
            | if   .name == "serverUrl" then .value = $url
              elif .name == "userName"  then .value = $user
              elif .name == "password"  then .value = $ENV.PX_NTFY_PASSWORD
              elif .name == "topics"    then .value = [$topic]
              else . end])
    ' 2>/dev/null
}

ensure_ntfy_notification() {
    local password=""
    password="$(read_env_value_from_file "$NTFY_ENV_FILE" NTFY_PROWLARR_PASSWORD)"
    [ -n "$password" ] || { log_error "NTFY_PROWLARR_PASSWORD not found in $NTFY_ENV_FILE; cannot register ntfy"; return 1; }
    ensure_provider notification Ntfy "$NTFY_NOTIFICATION_NAME" ntfy_notification "$password"
}

main() {
    container_is_running "$PROWLARR_CONTAINER" || { log "Prowlarr not running, skipping"; return 0; }

    KEY="$(get_api_key)"
    [ -n "$KEY" ] || { log_error "could not read Prowlarr API key from config.xml"; return 1; }

    wait_for_prowlarr || return 1

    local rc=0
    ensure_download_client || rc=1
    ensure_ntfy_notification || rc=1
    return "$rc"
}

main "$@"
