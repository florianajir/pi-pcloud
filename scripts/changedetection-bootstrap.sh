#!/bin/sh
# Post-start: point changedetection.io's default notifications at ntfy.
#
# Post-start and not a pre-start render, because the notification URL list is a
# datastore setting with no environment equivalent and the only API that writes
# it wants the token the datastore mints on its first start.
#
# The *system default* only, the one a new watch inherits; a per-watch URL still
# wins. The list is written back whole, so a hand-edited one keeps its other
# entries and only an ntfy URL to the same route under an older token is dropped.
#
# A post-start hook (scripts/run-hooks.sh). Idempotent.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

CHANGEDETECTION_URL="${CHANGEDETECTION_URL:-http://changedetection:5000}"
NTFY_ENV_FILE="${NTFY_ENV_FILE:-$PROJECT_DIR/config/ntfy/ntfy.env}"

# Apprise's ntfy plugin reads the token out of the userinfo field; mode and auth
# are spelled out rather than left to its heuristics, as in
# scripts/shelfmark-pre-start.sh. Both containers are on `frontend`, so the host
# is `ntfy` and nothing hairpins out through Traefik and back.
ntfy_notification_url() {
    local token="" topic=""

    token="$(read_env_value_from_file "$NTFY_ENV_FILE" NTFY_CHANGEDETECTION_TOKEN)"
    [ -n "$token" ] || return 1
    # scripts/ntfy-pre-start.sh owns the topic names and the matching ACL.
    topic="$(read_env_value_from_file "$NTFY_ENV_FILE" NTFY_CHANGEDETECTION_TOPIC)"
    [ -n "$topic" ] || return 1

    printf 'ntfy://%s@ntfy/%s?mode=private&auth=token' "$token" "$topic"
}

seed_notification_url() {
    local key="" url="" existing="" wanted=""

    url="$(ntfy_notification_url)" || {
        log_warn "no changedetection ntfy token/topic in $NTFY_ENV_FILE; leaving notifications unset"
        return 0
    }

    # Waited for, not read once: the token only reaches the datastore file when
    # the store commits, which a first start does shortly *after* Flask starts
    # answering. "Retrying next start" is no answer on `make enable`, where this
    # start is the only one there will be.
    if ! wait_for_cmd 15 2 changedetection_has_api_key; then
        log_warn "could not read changedetection.io's API token; retrying next start"
        return 0
    fi
    key="$(changedetection_api_key)"

    existing="$(docker_curl -H "x-api-key: $key" "$CHANGEDETECTION_URL/api/v1/notifications" 2>/dev/null)" || {
        log_warn "changedetection.io did not answer /api/v1/notifications; retrying next start"
        return 0
    }

    # The whole list, PUT: a POST only adds, so a rotated token would leave the
    # revoked URL beside the new one. Other URLs stay; only one to the same
    # route under another token goes. The URL holds the token: environment, not argv.
    wanted="$(printf '%s' "$existing" | NTFY_URL="$url" jq -c '
        $ENV.NTFY_URL as $url
        | ($url | sub("^ntfy://[^@]*@"; "")) as $route
        | (.notification_urls // []) as $have
        | ([$have[] | select(startswith("ntfy://") and sub("^ntfy://[^@]*@"; "") == $route | not)]
            + [$url]) as $want
        | if ($have | sort) == ($want | sort) then empty else {notification_urls: $want} end
    ' 2>/dev/null)" || {
        log_warn "changedetection.io answered /api/v1/notifications with no notification list; retrying next start"
        return 0
    }
    if [ -z "$wanted" ]; then
        log_debug "ntfy is already changedetection.io's default notification target"
        return 0
    fi

    # The one failure reported rather than swallowed: everything above can
    # legitimately not be there yet, but a PUT refused by a service that just
    # answered the GET is a bug. Tolerated on boot, fatal in CI.
    printf '%s' "$wanted" \
        | docker_curl_stdin -X PUT -H "x-api-key: $key" -H 'Content-Type: application/json' \
            "$CHANGEDETECTION_URL/api/v1/notifications" >/dev/null 2>&1 || {
        log_error "/api/v1/notifications refused the ntfy notification URL"
        return 1
    }

    log "Set ntfy as changedetection.io's default notification target"
}

main() {
    log_debug "=== changedetection.io Bootstrap ==="

    wait_for_container "pi-changedetection" 60 2 || {
        log_warn "pi-changedetection did not appear in time; skipping"
        return 0
    }

    # Flask answers well before the first healthcheck probe says so.
    wait_for_http_endpoint "$CHANGEDETECTION_URL/" "changedetection.io" 30 2 || {
        log_warn "changedetection.io did not answer in time; retrying next start"
        return 0
    }

    seed_notification_url

    log_debug "changedetection.io bootstrap completed"
}

main "$@"
