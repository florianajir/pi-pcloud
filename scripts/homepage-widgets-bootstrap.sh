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
# substitutes as {{HOMEPAGE_FILE_x}} in widget labels.
#
# Runs last in the post-start chain (after Prowlarr/Headscale are already
# bootstrapped by their own scripts). Idempotent: only (re)writes a secret
# file if the value changed, and only restarts homepage if something did.

set -eu

. "$(dirname "$0")/lib.sh"

SECRETS_DIR="$PROJECT_DIR/config/homepage/secrets"
CHANGED=0
# Expired only once Homepage has restarted onto the key that replaces it.
HEADSCALE_REPLACED_KEY_ID=""

# Write $2 to file $1 if different from its current content. Sets CHANGED=1 on
# write. In place, keeping the 0644 scripts/homepage-pre-start.sh gave it: the
# containers that bind-mount the file follow its inode.
write_secret() {
    file="$1"
    value="$2"
    current=""

    [ -n "$value" ] || return 1

    if [ -f "$file" ]; then
        current="$(tr -d '\r\n' < "$file")"
    fi

    if [ "$current" = "$value" ]; then
        return 0
    fi

    printf '%s' "$value" > "$file" || return 1
    CHANGED=1
}

# --- Prowlarr: read the API key already generated in its config.xml ---
sync_prowlarr_key() {
    if ! container_is_running "pi-prowlarr"; then
        log_warn "pi-prowlarr not running; skipping Prowlarr widget key"
        return 0
    fi

    key=$(docker exec pi-prowlarr sh -c "grep -oE '<ApiKey>[^<]+</ApiKey>' /config/config.xml" 2>/dev/null \
        | sed -e 's|<ApiKey>||' -e 's|</ApiKey>||' | tr -d '\r\n')

    if [ -z "$key" ]; then
        log_warn "Could not read Prowlarr API key from config.xml"
        return 1
    fi

    write_secret "$SECRETS_DIR/prowlarr_api_key" "$key"
    log_debug "Prowlarr API key ready for Homepage widget"
}

# --- Lidarr: mirror the API key lidarr-pre-start.sh generated ---
sync_lidarr_key() {
    service_enabled lidarr || return 0

    key="$(read_env_value_from_file "$PROJECT_DIR/config/lidarr/lidarr.env" LIDARR__AUTH__APIKEY)"
    if [ -z "$key" ]; then
        log_warn "no LIDARR__AUTH__APIKEY in config/lidarr/lidarr.env; skipping Lidarr widget key"
        return 1
    fi

    write_secret "$SECRETS_DIR/lidarr_api_key" "$key"
    log_debug "Lidarr API key ready for Homepage widget"
}

# --- Headscale: a dedicated API key (can't be re-read once created, so it is
# minted once and renewed before it expires) + the tailscale client's node ID
# (can change if the node re-registers, so refresh it every run). ---
sync_headscale_key() {
    key_file="$SECRETS_DIR/headscale_api_key"
    key=""
    replaced_id=""
    [ -f "$key_file" ] && key="$(tr -d '\r\n' < "$key_file")"

    if [ -n "$key" ]; then
        replaced_id="$(headscale_api_key_to_replace "$key")" || {
            log_error "could not check the Homepage widget's Headscale key; if Headscale no longer lists it, empty $key_file to mint a new one"
            return 1
        }
        if [ -z "$replaced_id" ]; then
            log_debug "Headscale API key ready for Homepage widget"
            return 0
        fi
        log "Renewing the Homepage widget's Headscale API key (it expires within $HEADSCALE_API_KEY_RENEW_DAYS days)..."
    else
        log "Creating dedicated Headscale API key for the Homepage widget (expires in 1 year)..."
    fi

    key="$(create_headscale_api_key)"
    if [ -z "$key" ]; then
        log_error "Failed to create Headscale API key for Homepage widget"
        return 1
    fi
    write_secret "$key_file" "$key" || {
        log_error "could not write $key_file; expire the unsaved key with 'headscale apikeys expire'"
        return 1
    }
    HEADSCALE_REPLACED_KEY_ID="$replaced_id"
}

sync_headscale() {
    local key_status=0

    if ! container_is_running "pi-headscale"; then
        log_warn "pi-headscale not running; skipping Headscale widget key"
        return 0
    fi

    sync_headscale_key || key_status=1

    node_id=$(docker exec pi-headscale headscale nodes list --output json 2>/dev/null \
        | jq -r '.[] | select(.name=="tailscale") | .id' | head -1)
    if [ -n "$node_id" ]; then
        write_secret "$SECRETS_DIR/headscale_node_id" "$node_id"
        log_debug "Headscale node ID ($node_id) ready for Homepage widget"
    else
        log_warn "Could not find Headscale node 'tailscale' to read its node ID"
    fi
    return "$key_status"
}

# --- Kavita: the widget authenticates with an API key, not a login ---
# Kavita's OIDC config sets DisablePasswordAuthentication, so /api/Account/login
# refuses every password; only apiKey logins are exempt. Homepage sends widget.key
# as apiKey when no username/password is configured.
sync_kavita_key() {
    if ! container_is_running "pi-kavita"; then
        log_warn "pi-kavita not running; skipping Kavita widget key"
        return 0
    fi

    key="$(kavita_admin_api_key)"

    if [ -z "$key" ]; then
        # Expected before anyone has registered the first Kavita admin.
        log_warn "no Kavita admin API key found yet; skipping Kavita widget key"
        return 0
    fi

    write_secret "$SECRETS_DIR/kavita_api_key" "$key"
    log_debug "Kavita API key ready for Homepage widget"
}

# --- Audiobookshelf: mint a dedicated API key ---
# Audiobookshelf returns a new key's value once, at creation, and stores only the
# record afterwards - so the secret file is the only copy and the key on the
# server is the only way to tell whether that copy is still valid. Both have to
# agree: a key with no file cannot be recovered, and a file with no key is dead.
ABS_KEY_NAME="homepage"

sync_audiobookshelf_key() {
    abs_url="http://pi-audiobookshelf"
    file="$SECRETS_DIR/audiobookshelf_api_key"

    if ! container_is_running "pi-audiobookshelf"; then
        log_warn "pi-audiobookshelf not running; skipping Audiobookshelf widget key"
        return 0
    fi

    # Almost always the API key scripts/audiobookshelf-bootstrap.sh stored, since
    # that hook runs earlier in the chain and switches local logins off - the
    # password fallback only covers the one run where it has not got there yet.
    token="$(audiobookshelf_token "$abs_url" || true)"
    if [ -z "$token" ]; then
        # Expected until scripts/audiobookshelf-bootstrap.sh has created the root account.
        log_warn "could not authenticate to Audiobookshelf; skipping its widget key"
        return 0
    fi

    keys="$(docker_curl -H "Authorization: Bearer $token" "$abs_url/api/api-keys" 2>/dev/null)" || {
        log_warn "could not list Audiobookshelf API keys; skipping"
        return 0
    }
    existing_id="$(printf '%s' "$keys" | jq -r --arg n "$ABS_KEY_NAME" \
        'first(.apiKeys[]? | select(.name == $n) | .id) // empty')"

    if [ -n "$existing_id" ] && [ -s "$file" ]; then
        log_debug "Audiobookshelf API key already present for the Homepage widget"
        return 0
    fi

    # Either half is missing, so the pair is unusable: drop the orphan record and
    # mint a matching one. Deleting is what makes this safe to repeat - without
    # it every run would add another "homepage" key nobody holds.
    if [ -n "$existing_id" ]; then
        docker_curl -X DELETE -H "Authorization: Bearer $token" \
            "$abs_url/api/api-keys/$existing_id" >/dev/null 2>&1 \
            || log_warn "could not remove the stale Audiobookshelf API key"
    fi

    user_id="$(docker_curl -H "Authorization: Bearer $token" "$abs_url/api/me" 2>/dev/null \
        | jq -r '.id // empty')"
    [ -n "$user_id" ] || { log_warn "could not read the Audiobookshelf user id; skipping"; return 0; }

    # isActive must be sent explicitly: the API stores !!req.body.isActive, so an
    # omitted field creates a key that authenticates nothing.
    key="$(jq -cn --arg n "$ABS_KEY_NAME" --arg u "$user_id" \
            '{name: $n, userId: $u, isActive: true}' \
        | docker_curl_stdin -X POST -H "Authorization: Bearer $token" \
            -H 'Content-Type: application/json' "$abs_url/api/api-keys" 2>/dev/null \
        | jq -r '.apiKey.apiKey // empty')"

    if [ -z "$key" ]; then
        log_warn "could not create an Audiobookshelf API key"
        return 0
    fi

    write_secret "$file" "$key"
    log_debug "Audiobookshelf API key ready for Homepage widget"
}

# --- changedetection.io: copy out the token its datastore generated ---
# Nothing mints this one. The widget's /api/v1/watch call obeys
# `api_access_token` even though no password is set on the instance.
sync_changedetection_key() {
    container_is_running "pi-changedetection" || return 0

    # Only once the container is up, so a disabled changedetection costs
    # nothing: the wait is for its first start committing the datastore.
    if ! wait_for_cmd 15 2 changedetection_has_api_key; then
        log_warn "no changedetection.io API token yet; skipping its widget key"
        return 0
    fi

    key="$(changedetection_api_key)"

    write_secret "$SECRETS_DIR/changedetection_api_key" "$key"
    log_debug "changedetection.io API key ready for Homepage widget"
}

# --- Backrest: mirror the API password generated by backrest-pre-start.sh ---
# Not read from .env: the Backrest API is the one credential that is worth the
# backups themselves, so it is per-service rather than ${PASSWORD}. Homepage is the
# only other holder, and the widget needs the plaintext.
sync_backrest_password() {
    src="$PROJECT_DIR/config/backrest/backrest.env"

    if [ ! -f "$src" ]; then
        log_warn "$src not found; skipping Backrest widget password"
        return 0
    fi

    password="$(read_env_value_from_file "$src" BACKREST_AUTH_PASSWORD)"

    if [ -z "$password" ]; then
        log_warn "BACKREST_AUTH_PASSWORD is empty in $src"
        return 1
    fi

    write_secret "$SECRETS_DIR/backrest_password" "$password"
    log_debug "Backrest API password ready for Homepage widget"
}

# --- qBittorrent: mirror the WebUI password qbittorrent-pre-start.sh generated ---
sync_qbittorrent_password() {
    service_enabled qbittorrent || return 0

    password="$(read_env_value_from_file "$QBITTORRENT_ENV_FILE" QBITTORRENT_PASSWORD)"
    if [ -z "$password" ]; then
        log_warn "no QBITTORRENT_PASSWORD in $QBITTORRENT_ENV_FILE; skipping qBittorrent widget password"
        return 1
    fi

    write_secret "$SECRETS_DIR/qbittorrent_password" "$password"
    log_debug "qBittorrent WebUI password ready for Homepage widget"
}

main() {
    local headscale_status=0

    log_debug "=== Homepage Widgets Bootstrap ==="

    wait_for_container "pi-homepage" 60 2 || log_warn "pi-homepage did not appear in time"

    sync_prowlarr_key || true
    sync_lidarr_key || true
    sync_headscale || headscale_status=1
    sync_kavita_key || true
    sync_audiobookshelf_key || true
    sync_changedetection_key || true
    sync_backrest_password || true
    sync_qbittorrent_password || true

    fix_ownership "$SECRETS_DIR"

    if [ "$CHANGED" -eq 1 ] && container_is_running "pi-homepage"; then
        log "Secret(s) changed; restarting Homepage to pick them up..."
        if ! docker restart pi-homepage >/dev/null 2>&1; then
            log_warn "Failed to restart Homepage; any Headscale key it replaces lapses on its own"
            HEADSCALE_REPLACED_KEY_ID=""
        fi
    fi
    [ -z "$HEADSCALE_REPLACED_KEY_ID" ] || expire_headscale_api_key "$HEADSCALE_REPLACED_KEY_ID"

    log_debug "Homepage widgets bootstrap completed"
    # Reported last, so the other widgets and the restart still happen: a key
    # that was not renewed breaks the widget at its expiry date.
    return "$headscale_status"
}

main "$@"
