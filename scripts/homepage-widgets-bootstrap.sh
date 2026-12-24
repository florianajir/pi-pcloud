#!/bin/sh
# Bootstrap Homepage service widgets: extracts/creates the API keys that
# gethomepage.dev's built-in widgets need, and writes them as single-line
# secret files under config/homepage/secrets/, which scripts/homepage-pre-start.sh
# creates. Every widget secret lives there, including the one nobody can mint
# (Immich), so there is a single place to look and no env_file for Homepage at
# all. That directory is already
# visible inside the homepage container at /app/config/secrets (it's a
# subpath of the existing ./config/homepage:/app/config mount), and is
# referenced from compose/compose-monitoring.yaml via HOMEPAGE_FILE_* env vars, which Homepage
# substitutes as {{HOMEPAGE_FILE_x}} in widget labels. It opens the file at each
# request, so a new value needs no restart: tests/homepage-key-file-contract.py.
#
# Runs last in the post-start chain (after Prowlarr/Headscale are already
# bootstrapped by their own scripts). Idempotent: only (re)writes a secret
# file if the value changed. A widget that cannot get its key fails the hook,
# once the others have theirs; a stopped or disabled service does not.

set -eu

. "$(dirname "$0")/lib.sh"

SECRETS_DIR="$PROJECT_DIR/config/homepage/secrets"

# What the file called $1 holds, or nothing.
stored() {
    tr -d '\r\n' 2>/dev/null <"$SECRETS_DIR/$1" || true
}

# Put a widget's secret in its file, unless it is there already. In place, keeping
# the 0644 scripts/homepage-pre-start.sh gave it: the containers that bind-mount
# the file follow its inode.
# Usage: store <widget> <file name> <value> [what a value that may be empty is]
store() {
    [ -n "$3" ] || {
        log_error "$1 widget: could not read $4"
        return 1
    }
    if [ "$(stored "$2")" = "$3" ]; then
        log_debug "$1 widget: $2 is up to date"
        return 0
    fi
    printf '%s' "$3" >"$SECRETS_DIR/$2" || {
        log_error "$1 widget: could not write $SECRETS_DIR/$2"
        return 1
    }
    log "$1 widget: updated $2"
}

# The same, for a value generated into an env file.
# Usage: store_env_value <widget> <file name> <env file> <key>
store_env_value() {
    store "$1" "$2" "$(read_env_value_from_file "$3" "$4")" "$4 from $3"
}

# Whether an optional service is there to be asked for its key. Running is not
# enough: `make disable` runs this hook before it stops the container.
# Usage: can_ask <service>
can_ask() {
    service_enabled "$1" || return 1
    container_is_running "pi-$1" || {
        log_warn "pi-$1 not running; skipping its widget key"
        return 1
    }
}

# --- Prowlarr: read the API key already generated in its config.xml ---
sync_prowlarr_key() {
    can_ask prowlarr || return 0

    # Not lib.sh's prowlarr_api_key: the host copy is 0600 and owned by the
    # container's PUID, which a run without root may not be.
    store Prowlarr prowlarr_api_key \
        "$(docker exec pi-prowlarr cat /config/config.xml 2>/dev/null | arr_api_key_from_xml)" \
        "the API key in its config.xml"
}

# --- Lidarr: mirror the API key lidarr-pre-start.sh generated ---
sync_lidarr_key() {
    service_enabled lidarr || return 0

    store_env_value Lidarr lidarr_api_key "$PROJECT_DIR/config/lidarr/lidarr.env" LIDARR__AUTH__APIKEY
}

# --- Headscale: a dedicated API key (can't be re-read once created, so it is
# minted once and renewed before it expires) + the tailscale client's node ID
# (can change if the node re-registers, so refresh it every run). ---
sync_headscale_key() {
    local key="" replaced_id=""

    key="$(stored headscale_api_key)"
    if [ -n "$key" ]; then
        replaced_id="$(headscale_api_key_to_replace "$key")" || {
            log_error "could not check the Homepage widget's Headscale key; if Headscale no longer lists it, empty $SECRETS_DIR/headscale_api_key to mint a new one"
            return 1
        }
        if [ -z "$replaced_id" ]; then
            log_debug "Headscale widget: headscale_api_key is up to date"
            return 0
        fi
        log "Renewing the Homepage widget's Headscale API key (it expires within $HEADSCALE_API_KEY_RENEW_DAYS days)..."
    else
        log "Creating dedicated Headscale API key for the Homepage widget (expires in 1 year)..."
    fi

    key="$(create_headscale_api_key)"
    [ -n "$key" ] || {
        log_error "Failed to create Headscale API key for Homepage widget"
        return 1
    }
    store Headscale headscale_api_key "$key" || {
        log_error "expire the unsaved key with 'headscale apikeys expire'"
        return 1
    }
    [ -z "$replaced_id" ] || expire_headscale_api_key "$replaced_id"
}

sync_headscale_node_id() {
    store Headscale headscale_node_id \
        "$(docker exec pi-headscale headscale nodes list --output json 2>/dev/null |
            jq -r 'first(.[] | select(.name == "tailscale") | .id)' 2>/dev/null)" \
        "the ID of its node 'tailscale'"
}

sync_headscale() {
    local status=0

    if ! container_is_running "pi-headscale"; then
        log_warn "pi-headscale not running; skipping Headscale widget key"
        return 0
    fi

    sync_headscale_key || status=1
    sync_headscale_node_id || status=1
    return "$status"
}

# --- Kavita: the widget authenticates with an API key, not a login ---
# Kavita's OIDC config sets DisablePasswordAuthentication, so /api/Account/login
# refuses every password; only apiKey logins are exempt. Homepage sends widget.key
# as apiKey when no username/password is configured.
sync_kavita_key() {
    local key=""

    can_ask kavita || return 0

    key="$(kavita_admin_api_key)" || {
        log_error "Kavita widget: could not read an admin's API key from Kavita's database"
        return 1
    }
    if [ -z "$key" ]; then
        # Expected before anyone has registered the first Kavita admin.
        log_warn "no Kavita admin API key found yet; skipping Kavita widget key"
        return 0
    fi
    store Kavita kavita_api_key "$key"
}

# --- Audiobookshelf: mint a dedicated API key ---
sync_audiobookshelf_key() {
    local abs_url="http://pi-audiobookshelf" key="" token="" status=401

    can_ask audiobookshelf || return 0

    key="$(stored audiobookshelf_api_key)"
    # Only a refused key is replaced: a server that timed out may still hold it.
    [ -z "$key" ] || status="$(docker_curl_raw -sS -o /dev/null -w '%{http_code}' \
        -H "Authorization: Bearer $key" "$abs_url/api/me" 2>/dev/null)" || status=000
    case "$status" in
        200 | 401 | 403) ;;
        *)
            log_error "Audiobookshelf widget: could not check its API key, Audiobookshelf answered HTTP $status"
            return 1
            ;;
    esac
    if [ "$status" != 200 ]; then
        # Almost always the API key scripts/audiobookshelf-bootstrap.sh stored, since
        # that hook runs earlier in the chain and switches local logins off - the
        # password fallback only covers the one run where it has not got there yet.
        token="$(audiobookshelf_token "$abs_url")" && [ -n "$token" ] || {
            log_error "Audiobookshelf widget: Audiobookshelf takes neither the stack's API key nor ADMIN_USER's password"
            return 1
        }
        key="$(new_audiobookshelf_api_key "$abs_url" "$token" homepage)" || return 1
    fi
    store Audiobookshelf audiobookshelf_api_key "$key"
}

# --- changedetection.io: copy out the token its datastore generated ---
# Nothing mints this one. The widget's /api/v1/watch call obeys
# `api_access_token` even though no password is set on the instance.
sync_changedetection_key() {
    can_ask changedetection || return 0

    # Its first start takes a while to write the token to the datastore.
    wait_until "changedetection.io's API token" 15 2 changedetection_has_api_key || return 1
    store changedetection.io changedetection_api_key "$(changedetection_api_key)" "its API token"
}

# --- Backrest: mirror the API password generated by backrest-pre-start.sh ---
# Not read from .env: the Backrest API is the one credential that is worth the
# backups themselves, so it is per-service rather than ${PASSWORD}. Homepage is the
# only other holder, and the widget needs the plaintext.
sync_backrest_password() {
    store_env_value Backrest backrest_password "$PROJECT_DIR/config/backrest/backrest.env" BACKREST_AUTH_PASSWORD
}

# --- qBittorrent: mirror the WebUI password qbittorrent-pre-start.sh generated ---
sync_qbittorrent_password() {
    service_enabled qbittorrent || return 0

    store_env_value qBittorrent qbittorrent_password "$QBITTORRENT_ENV_FILE" QBITTORRENT_PASSWORD
}

main() {
    local failed=0

    log_debug "=== Homepage Widgets Bootstrap ==="

    sync_prowlarr_key || failed=1
    sync_lidarr_key || failed=1
    sync_headscale || failed=1
    sync_kavita_key || failed=1
    sync_audiobookshelf_key || failed=1
    sync_changedetection_key || failed=1
    sync_backrest_password || failed=1
    sync_qbittorrent_password || failed=1

    fix_ownership "$SECRETS_DIR"
    return "$failed"
}

main "$@"
