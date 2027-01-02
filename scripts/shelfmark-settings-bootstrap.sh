#!/bin/sh
# Configure the Shelfmark settings that live in its own config files rather than
# in its environment.
# A post-start hook (scripts/stack-up.sh). Idempotent: it writes, and restarts
# Shelfmark, only when something actually differs.
#
# Shelfmark keeps each settings tab in /config/plugins/<tab>.json
# (shelfmark/core/settings_registry.py) and resolves a setting from the
# environment first, then from that file. It has no unauthenticated API to set
# them, which is the chicken-and-egg this script exists to break. Everything
# that can safely be an env var already is one, on the service in compose/compose-media.yaml;
# what lands here does so for a reason, noted per section below.

set -eu

# Shelfmark is off frontend, on its own network with Traefik. Set before
# sourcing lib.sh, whose `:-frontend` default applies at source time.
DOCKER_CURL_NETWORK="${DOCKER_CURL_NETWORK:-shelfmark}"

. "$(dirname "$0")/lib.sh"

MAX_RETRIES=120
RETRY_INTERVAL=2
SHELFMARK_CONTAINER="${SHELFMARK_CONTAINER:-pi-shelfmark}"
SHELFMARK_URL_DOCKER="${SHELFMARK_URL_DOCKER:-http://pi-shelfmark:8084}"
PLUGINS_DIR="/config/plugins"
# Shelfmark's two core tabs do not get a file of their own: general and
# search_mode both live in this one (core/settings_registry.py
# _get_config_file_path). A plugins/search_mode.json looks plausible, is
# accepted by every write, and is read by nothing.
SETTINGS_FILE="/config/settings.json"
OIDC_ADMIN_GROUP="admin"
GLUETUN_HTTP_PROXY="http://gluetun:8888"
# As Shelfmark reaches it, over the network the two share.
ABS_URL="http://audiobookshelf"
ABS_ACCOUNT="shelfmark"

CHANGED=0

write_json() {
    # write_json <path> <json> ; docker exec runs as the container's user, so
    # the file is Shelfmark's own. The mkdir is belt and braces: Shelfmark
    # creates the directory during the startup this script has already waited
    # for, but a `cat >` into a missing directory would fail the whole hook, and
    # a tolerant hook failing here means no OIDC - with no password login to
    # fall back on.
    local path="$1" body="$2" dir=""
    dir="${path%/*}"
    docker exec "$SHELFMARK_CONTAINER" mkdir -p "$dir" || return 1
    printf '%s' "$body" | docker exec -i "$SHELFMARK_CONTAINER" sh -c "cat > $path" \
        || return 1
    docker exec "$SHELFMARK_CONTAINER" chmod 600 "$path" \
        || log_warn "could not restrict the mode of $path"
}

# tab_path <tab> ; the file that actually backs a settings tab.
tab_path() {
    case "$1" in
        general|search_mode) printf '%s' "$SETTINGS_FILE" ;;
        *)                   printf '%s/%s.json' "$PLUGINS_DIR" "$1" ;;
    esac
}

# apply <tab> <jq filter> [jq args...] ; reads the tab, applies the filter, and
# writes it back when the result differs. Sets CHANGED so one restart covers
# every tab this run touched. The filter must merge rather than replace:
# general and search_mode share one file, so a bare object would drop the
# other tab's settings.
apply() {
    local tab="$1"
    shift
    local path="" current="" desired=""
    path="$(tab_path "$tab")"

    current="$(container_json "$SHELFMARK_CONTAINER" "$path")" || exit 1
    desired="$(printf '%s' "$current" | jq "$@")" || die "Failed to build $tab.json"

    if [ "$(printf '%s' "$current" | jq -S .)" = "$(printf '%s' "$desired" | jq -S .)" ]; then
        log_debug "$tab settings already current"
        return 0
    fi

    write_json "$path" "$desired" || die "Failed to write $path in $SHELFMARK_CONTAINER"
    log "Updated $tab settings"
    CHANGED=1
}

# The client secret is kept out of the environment so `docker inspect` does not
# print it - see docs/SECURITY.md. DISABLE_LOCAL_AUTH stays an env var because
# Shelfmark reads it at import, before this file is ever loaded.
configure_oidc() {
    local host_name="" secret=""

    host_name="$(get_env_value HOST_NAME)"
    host_name="${host_name:-pi.lan}"

    ensure_authelia_oidc_materials "shelfmark" "Shelfmark" "$MAX_RETRIES" "$RETRY_INTERVAL" \
        || die "Shelfmark OIDC prerequisites are missing in Authelia configuration"

    secret="$(get_oidc_secret "shelfmark")" || die "Could not read Shelfmark OIDC client secret"

    # Merged, not replaced: the tab also carries the proxy-auth and Calibre-Web
    # fields, and a user may have set unrelated ones.
    OIDC_SECRET="$secret" apply security \
        --arg discovery "https://auth.${host_name}/.well-known/openid-configuration" \
        --arg group "$OIDC_ADMIN_GROUP" \
        '. + {
            AUTH_METHOD: "oidc",
            OIDC_DISCOVERY_URL: $discovery,
            OIDC_CLIENT_ID: "shelfmark",
            OIDC_CLIENT_SECRET: $ENV.OIDC_SECRET,
            OIDC_GROUP_CLAIM: "groups",
            OIDC_ADMIN_GROUP: $group,
            OIDC_USE_ADMIN_GROUP: true,
            OIDC_AUTO_PROVISION: true
         }'
}

# Shelfmark's outbound calls are plain HTTPS from this container, so without
# gluetun's proxy they would leave on the residential IP, unlike the torrents.
# Docker service names and the No Proxy list go direct.
configure_proxy() {
    local host_name="" no_proxy=""

    # The selection, where gluetun appears when qbittorrent or kapowarr pulls it
    # in, and not the running container: a gluetun merely down must not flip the
    # setting back and forth.
    if ! service_selected gluetun; then
        # Only ever unwind our own setting: a proxy someone configured by hand
        # is theirs to keep.
        log "gluetun is not enabled; Shelfmark's traffic will leave on this host's own IP"
        apply network --arg proxy "$GLUETUN_HTTP_PROXY" \
            'if .HTTP_PROXY == $proxy then . + {PROXY_MODE: "none"} else . end'
        return 0
    fi

    host_name="$(get_env_value HOST_NAME)"
    host_name="${host_name:-pi.lan}"
    # Matched with fnmatch: the glob keeps the OIDC calls to auth off the tunnel.
    # Merged, so the hosts an admin added stay.
    no_proxy="gluetun,prowlarr,ntfy,audiobookshelf,*.${host_name}"

    apply network \
        --arg proxy "$GLUETUN_HTTP_PROXY" \
        --arg noproxy "$no_proxy" \
        '(.NO_PROXY // "" | split(",")) as $set
         | . + {PROXY_MODE: "http", HTTP_PROXY: $proxy,
                NO_PROXY: ($set + (($noproxy | split(",")) - $set) | join(","))}'
}

# Hardcover is the only metadata provider wired here that carries audiobook
# editions. Without it METADATA_PROVIDER_AUDIOBOOK falls back to the book
# provider - Open Library, a *book* catalogue with essentially no audio edition
# data - so audiobook searches come back with paper metadata or nothing.
#
# The key is user-supplied (hardcover.app/account/api) and lives in .env beside
# the other credentials nobody can mint, like CLOUDFLARE_DNS_API_TOKEN. It is
# applied here rather than rendered into shelfmark.env for two reasons:
#
#   - it is a credential, and `environment:` values are printed by
#     `docker inspect` - the same rule that keeps the OIDC secret above out of
#     the environment;
#   - METADATA_PROVIDER_AUDIOBOOK is user_overridable, and an env value "always
#     wins" over a per-user override (core/config.py get). Setting it there
#     would freeze every account's provider choice instead of moving the
#     deployment default, which is all this is meant to do.
#
# Reconciled rather than seeded, so rotating the key in .env is picked up: the
# key being present in .env is what asks for Hardcover in the first place, and
# removing it there releases the audiobook provider again.
configure_hardcover() {
    local key=""

    key="$(get_env_value HARDCOVER_API_KEY)"
    if [ -z "$key" ]; then
        # Unwind, rather than just stop reconciling: leaving Hardcover selected
        # with a key that is no longer supplied points every audiobook search at
        # a provider that can only fail. Releasing the selection falls back to
        # the book provider, which at least answers.
        #
        # Only the selection, and only when it is still ours. The stored key is
        # left alone on purpose: unlike the proxy above there is no constant to
        # compare against, so a key pasted into Settings -> Hardcover by hand is
        # indistinguishable from one this function wrote, and clearing it would
        # destroy someone's credential. Clear it in the UI to be rid of it.
        log "HARDCOVER_API_KEY is not set in .env; releasing the audiobook metadata provider"
        apply search_mode \
            'if .METADATA_PROVIDER_AUDIOBOOK == "hardcover" then .METADATA_PROVIDER_AUDIOBOOK = "" else . end'
        return 0
    fi

    API_KEY="$key" apply hardcover \
        '. + {HARDCOVER_ENABLED: true, HARDCOVER_API_KEY: $ENV.API_KEY}'

    # Only the default, and only when unset: an account that picked another
    # audiobook provider keeps it, and so does an admin who changed this one.
    apply search_mode \
        'if (.METADATA_PROVIDER_AUDIOBOOK // "") == "" then .METADATA_PROVIDER_AUDIOBOOK = "hardcover" else . end'
}

# Google Books answers a French title with the French edition, its cover and its
# back-cover summary; Open Library, the key-less default, rarely carries a
# summary. Same contract as Hardcover above: the key in .env is what asks for
# Google Books, it is reconciled on every start, and removing it releases the
# selection again.
#
# METADATA_PROVIDER is seeded to "openlibrary" on Shelfmark's first start, so
# that value counts as "never chosen" alongside a missing key; any other
# provider an admin picked is left alone.
configure_googlebooks() {
    local key=""

    key="$(get_env_value GOOGLE_API_KEY)"
    if [ -z "$key" ]; then
        log "GOOGLE_API_KEY is not set in .env; releasing the book metadata provider"
        apply search_mode \
            'if .METADATA_PROVIDER == "googlebooks" then .METADATA_PROVIDER = "openlibrary" else . end'
        return 0
    fi

    API_KEY="$key" apply googlebooks \
        '. + {GOOGLEBOOKS_ENABLED: true, GOOGLEBOOKS_API_KEY: $ENV.API_KEY}'

    apply search_mode \
        'if (.METADATA_PROVIDER // "openlibrary") == "openlibrary" then .METADATA_PROVIDER = "googlebooks" else . end'
}

# The default search-language filter, derived from DEFAULT_LANGUAGE: Shelfmark
# filters on two-letter codes (its data/book-languages.json) while
# DEFAULT_LANGUAGE is a BCP 47 tag.
#
# Here rather than in shelfmark.env because this is the one search setting
# whose own field description promises "Users can override this for their own
# account" - and an environment value wins over exactly that (core/config.py
# get checks is_value_from_env before any per-account override), so rendering
# it there would freeze the language for everyone.
#
# Seeded, never reconciled: only an unset value is filled, so changing
# DEFAULT_LANGUAGE later does not reach back and overwrite a language somebody
# chose. SEARCH_MODE, DESTINATION and DESTINATION_AUDIOBOOK stay environment
# values on purpose - the first is a deployment mode, the other two are
# container paths tied to the mounts in compose/compose-media.yaml, and a per-account
# override of those would write outside them.
seed_book_language() {
    local lang=""

    lang="$(get_env_value DEFAULT_LANGUAGE)"
    lang="${lang%%-*}"
    [ -n "$lang" ] || lang="en"
    lang="$(printf '%s' "$lang" | tr '[:upper:]' '[:lower:]')"

    apply search_mode --arg lang "$lang" \
        'if (.BOOK_LANGUAGE // []) == [] then .BOOK_LANGUAGE = [$lang] else . end'
}

# Echo the id of the account Shelfmark reads Audiobookshelf with, created when
# missing. Nobody signs in to it: its password is thrown away.
# Usage: audiobookshelf_reader <administrator's token>
audiobookshelf_reader() {
    local users="" account="" password=""

    users="$(docker_curl -H "Authorization: Bearer $1" "$ABS_URL/api/users" 2>/dev/null)" || users=""
    # `input` fails on an empty answer, which jq would pass over.
    account="$(printf '%s' "$users" | jq -nce --arg name "$ABS_ACCOUNT" \
        'input.users | map(select(.username == $name)) | .[0] // {}' 2>/dev/null)" || {
        log_error "could not list Audiobookshelf's accounts"
        return 1
    }
    if [ "$account" = "{}" ]; then
        password="$(generate_secret)"
        account="$(ABS_PASSWORD="$password" jq -cn --arg name "$ABS_ACCOUNT" \
            '{username: $name, password: $ENV.ABS_PASSWORD, type: "user", isActive: true,
              permissions: {download: false, accessExplicitContent: true}}' |
            docker_curl_stdin -X POST -H "Authorization: Bearer $1" -H 'Content-Type: application/json' \
                "$ABS_URL/api/users" 2>/dev/null | jq -nce 'input.user' 2>/dev/null)" || {
            log_error "could not create the Audiobookshelf account '$ABS_ACCOUNT'"
            return 1
        }
        log "Created the Audiobookshelf account '$ABS_ACCOUNT', which can only read"
    fi
    printf '%s' "$account" | jq -nre 'input | select(.type == "user") | .id' || {
        log_error "the Audiobookshelf account '$ABS_ACCOUNT' is not a plain user's: Shelfmark gets no key to it"
        return 1
    }
}

# Shelfmark marks the audiobooks Audiobookshelf already has, and its automatic
# downloads skip them. It handles third-party pages and archives, so it gets a key
# to an account that can only read, never the stack's own, an administrator's.
configure_audiobookshelf() {
    local current="" url="" token="" admin_token="" reader="" status=401

    if ! service_selected audiobookshelf; then
        # Left on, the check would hold automatic downloads back.
        apply general --arg url "$ABS_URL" \
            'if .AUDIOBOOKSHELF_URL == $url
             then del(.AUDIOBOOKSHELF_URL, .AUDIOBOOKSHELF_TOKEN, .LIBRARY_CHECK_AUDIOBOOKSHELF_ENABLED)
             else . end'
        return 0
    fi

    container_is_running pi-audiobookshelf || {
        log "Audiobookshelf is not running; leaving Shelfmark's check of it alone"
        return 0
    }

    current="$(container_json "$SHELFMARK_CONTAINER" "$SETTINGS_FILE")" || return 1
    url="$(printf '%s' "$current" | jq -r '.AUDIOBOOKSHELF_URL // ""')"
    case "$url" in
        "" | "$ABS_URL") ;;
        *) log_debug "Shelfmark checks another Audiobookshelf; leaving it"; return 0 ;;
    esac

    token="$(printf '%s' "$current" | jq -r '.AUDIOBOOKSHELF_TOKEN // ""')"
    # Only a refused key is replaced: a server that timed out may still hold it.
    [ -z "$token" ] || status="$(docker_curl_raw -sS -o /dev/null -w '%{http_code}' \
        -H "Authorization: Bearer $token" "$ABS_URL/api/me" 2>/dev/null)" || status=000
    case "$status" in
        200) ;;
        401 | 403)
            admin_token="$(audiobookshelf_token "$ABS_URL")" && [ -n "$admin_token" ] || {
                log_error "Audiobookshelf takes neither the stack's API key nor ADMIN_USER's password"
                return 1
            }
            reader="$(audiobookshelf_reader "$admin_token")" || return 1
            token="$(new_audiobookshelf_api_key "$ABS_URL" "$admin_token" "$ABS_ACCOUNT" "$reader")" || return 1
            ;;
        *)
            log_error "could not check Shelfmark's Audiobookshelf key, Audiobookshelf answered HTTP $status"
            return 1
            ;;
    esac

    # Turned on once: an admin who turns the check off keeps it off.
    ABS_TOKEN="$token" apply general --arg url "$ABS_URL" \
        'if (.AUDIOBOOKSHELF_URL // "") == "" then .LIBRARY_CHECK_AUDIOBOOKSHELF_ENABLED = true else . end
         | . + {AUDIOBOOKSHELF_URL: $url, AUDIOBOOKSHELF_TOKEN: $ENV.ABS_TOKEN}'
}

main() {
    local failed=0

    log_debug "=== Shelfmark Settings Bootstrap ==="

    [ -f "$ENV_FILE" ] || die ".env missing at $ENV_FILE"

    wait_for_container "$SHELFMARK_CONTAINER" "$MAX_RETRIES" "$RETRY_INTERVAL" || exit 1
    wait_for_http_endpoint "$SHELFMARK_URL_DOCKER/api/health" "Shelfmark HTTP API" "$MAX_RETRIES" "$RETRY_INTERVAL" || exit 1

    configure_oidc
    configure_proxy
    configure_hardcover
    configure_googlebooks
    seed_book_language
    configure_audiobookshelf || failed=1

    if [ "$CHANGED" = "0" ]; then
        log_debug "Shelfmark settings already configured; nothing to do"
        return "$failed"
    fi

    log "Restarting Shelfmark to apply"
    compose restart shelfmark >/dev/null || die "Failed to restart Shelfmark"
    wait_for_http_endpoint "$SHELFMARK_URL_DOCKER/api/health" "Shelfmark HTTP API" "$MAX_RETRIES" "$RETRY_INTERVAL" || true
    log_debug "Shelfmark settings bootstrap complete"
    return "$failed"
}

main "$@"
