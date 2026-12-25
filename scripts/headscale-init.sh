#!/bin/sh
# Post-start hook for Headscale, the Pi's Tailscale node and Headplane. Does what
# is missing: creates EMAIL's Headscale user, enrols the Pi with a one-time
# preauthkey, and writes Headplane's API key.

set -eu

. "$(dirname "$0")/lib.sh"

MAX_RETRIES=60
RETRY_INTERVAL=2
HEADSCALE_BIN="headscale"
HEADPLANE_KEY_CHANGED=0
# Expired only once Headplane has restarted onto the key that replaces it.
HEADPLANE_REPLACED_KEY_ID=""

check_headscale_ready() {
    docker exec pi-headscale "$HEADSCALE_BIN" users list >/dev/null 2>&1
}

# The id of EMAIL's Headscale user, or nothing when it has none yet. Fails when
# the users cannot be listed, which must not pass for a missing one.
get_user_id() {
    local users=""
    users="$(docker exec pi-headscale "$HEADSCALE_BIN" users list --output json 2>/dev/null)" && [ -n "$users" ] || {
        log_error "could not list Headscale's users"
        return 1
    }
    printf '%s' "$users" | jq -r --arg name "$HEADSCALE_USER" 'first(.[]? | select(.name == $name).id)'
}

ensure_user() {
    local user_id=""
    user_id="$(get_user_id)" || return 1
    if [ -n "$user_id" ]; then
        log_debug "User '${HEADSCALE_USER}' already exists"
    else
        log "Creating user '${HEADSCALE_USER}'..."
        docker exec pi-headscale "$HEADSCALE_BIN" users create "$HEADSCALE_USER"
        log "User created"
    fi
}

create_preauthkey() {
    local user_id="$1"
    log "Creating one-time preauthkey (expires in 30m) with tag:router..."
    docker exec pi-headscale "$HEADSCALE_BIN" preauthkeys create --user "$user_id" --expiration 30m --tags tag:router --output json 2>/dev/null | \
        jq -r '.key // empty'
}

ensure_headplane_api_key() {
    local key_file="$PROJECT_DIR/config/headplane/headscale_api_key"
    local current_key=""
    local new_key=""
    local replaced_key_id=""

    mkdir -p "$(dirname "$key_file")"

    if [ -f "$key_file" ]; then
        # A replacement would orphan the key in headscale's list.
        refuse_unreadable "$key_file" || return 1
        current_key=$(tr -d '\r\n' < "$key_file")
    fi

    if [ -n "$current_key" ] && [ "$current_key" != "pending-headscale-api-key" ]; then
        if ! replaced_key_id="$(headscale_api_key_to_replace "$current_key")"; then
            log_error "could not check Headplane's Headscale API key in $key_file; if Headscale no longer lists it, remove the file to mint a new one"
            return 1
        fi
        if [ -z "$replaced_key_id" ]; then
            log_debug "Headplane's Headscale API key is valid"
            return 0
        fi
        log "Renewing Headplane's Headscale API key (it expires within $HEADSCALE_API_KEY_RENEW_DAYS days)..."
    else
        log "Creating Headplane's Headscale API key (expires in 1 year)..."
    fi

    new_key=$(create_headscale_api_key)

    if [ -z "$new_key" ]; then
        log_error "Failed to create Headplane's Headscale API key"
        return 1
    fi

    # The caller wraps this function in `if !`, which disables set -e: a failed
    # write must not fall through to the success log.
    if ! printf '%s\n' "$new_key" > "$key_file"; then
        log_error "Failed to write $key_file; expire the unsaved key with 'headscale apikeys expire'"
        return 1
    fi
    chmod 600 "$key_file" 2>/dev/null || true
    fix_ownership "$key_file"
    # Only now: a failed renewal leaves Headplane on the old key.
    HEADPLANE_REPLACED_KEY_ID="$replaced_key_id"
    HEADPLANE_KEY_CHANGED=1
    log "Stored Headplane's Headscale API key at $key_file"
}

connect_tailscale_if_needed() {
    local user_id=""
    local key=""

    if docker exec pi-tailscale tailscale status --peers=false >/dev/null 2>&1; then
        log_debug "Tailscale already connected"
        return 0
    fi

    user_id=$(get_user_id)
    if [ -z "$user_id" ]; then
        log_error "Failed to get user ID"
        return 1
    fi

    key=$(create_preauthkey "$user_id")
    if [ -z "$key" ]; then
        log_error "Failed to create one-time preauthkey"
        return 1
    fi

    log "Bootstrapping Tailscale with one-time auth key..."
    # containerboot has already applied the service's TS_EXTRA_ARGS, and
    # `tailscale up` refuses to log in if any of those flags is left out.
    # Without --timeout it would hold every later hook until TS_BOOT_TIMEOUT.
    # The key goes in on stdin: any local account can read a command line.
    printf '%s' "$key" | docker exec -i pi-tailscale sh -c \
        'tailscale up $TS_EXTRA_ARGS --timeout=2m --hostname="$TS_HOSTNAME" --auth-key=file:/dev/stdin'

    if docker exec pi-tailscale tailscale status --peers=false >/dev/null 2>&1; then
        log "Tailscale bootstrap successful"
        return 0
    fi

    log_error "Tailscale bootstrap failed"
    return 1
}

main() {
    local key_failed=0
    log_debug "=== Headscale Auto-Init ==="

    HEADSCALE_USER="$(get_env_value EMAIL)"
    if [ -z "$HEADSCALE_USER" ]; then
        die "EMAIL is not set in .env"
    fi

    if ! wait_for_container "pi-headscale" "$MAX_RETRIES" "$RETRY_INTERVAL"; then
        die "Headscale container did not become ready"
    fi

    wait_until Headscale "$MAX_RETRIES" "$RETRY_INTERVAL" check_headscale_ready ||
        die "Failed to connect to Headscale"

    ensure_user

    if ! wait_for_container "pi-tailscale" "$MAX_RETRIES" "$RETRY_INTERVAL"; then
        die "Tailscale container did not become ready"
    fi

    # Before Headplane gets its key, which its agent enrols itself with: the first
    # node gets 100.64.0.1, the DNS server config.yaml.template gives every client.
    connect_tailscale_if_needed

    ensure_headplane_api_key || key_failed=1

    if [ "$HEADPLANE_KEY_CHANGED" -eq 1 ]; then
        log "Restarting Headplane container to apply its Headscale API key..."
        if docker restart pi-headplane >/dev/null 2>&1; then
            log "Headplane restarted"
            [ -z "$HEADPLANE_REPLACED_KEY_ID" ] || expire_headscale_api_key "$HEADPLANE_REPLACED_KEY_ID"
        else
            log_warn "could not restart Headplane; it reads the new key on its next start, and a replaced one lapses on its own"
        fi
    fi

    return "$key_failed"
}

main "$@"
