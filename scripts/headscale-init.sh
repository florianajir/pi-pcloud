#!/bin/sh
# Post-start hook for Headscale, the Pi's Tailscale node and Headplane. Does what
# is missing: creates EMAIL's Headscale user, enrols the Pi with a one-time
# preauthkey, and writes Headplane's API key and config.

set -eu

. "$(dirname "$0")/lib.sh"

MAX_RETRIES=60
RETRY_INTERVAL=2
HEADSCALE_BIN="headscale"
HEADPLANE_CHANGED=0
# Expired only once Headplane has restarted onto the key that replaces it.
HEADPLANE_REPLACED_KEY_ID=""

check_headscale_ready() {
    docker exec pi-headscale "$HEADSCALE_BIN" users list >/dev/null 2>&1
}

user_exists() {
    docker exec pi-headscale "$HEADSCALE_BIN" users list --output json 2>/dev/null | \
        grep -q "\"name\": \"${HEADSCALE_USER}\""
}

get_user_id() {
    docker exec pi-headscale "$HEADSCALE_BIN" users list --output json 2>/dev/null | \
        grep "\"name\": \"${HEADSCALE_USER}\"" -B 1 | grep '"id"' | sed 's/[^0-9]*\([0-9]\+\).*/\1/' | head -1
}

create_user() {
    if user_exists; then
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
        grep -o '"key": *"[^"]*"' | sed 's/"key": *"\([^"]*\)"/\1/'
}

ensure_headplane_oidc_api_key() {
    local key_file="$PROJECT_DIR/config/headplane/headscale_api_key"
    local current_key=""
    local new_key=""
    local replaced_key_id=""

    mkdir -p "$(dirname "$key_file")"

    if [ -f "$key_file" ]; then
        # An unreadable file (root-owned 600, non-root run) is not a missing
        # key: minting a replacement would orphan it in headscale's key list.
        if [ ! -r "$key_file" ]; then
            log_error "Cannot read $key_file (not running as root?)"
            return 1
        fi
        current_key=$(tr -d '\r\n' < "$key_file")
    fi

    if [ -n "$current_key" ] && [ "$current_key" != "pending-headscale-api-key" ]; then
        if ! replaced_key_id="$(headscale_api_key_to_replace "$current_key")"; then
            log_error "could not check the Headplane OIDC key in $key_file; if Headscale no longer lists it, remove the file to mint a new one"
            return 1
        fi
        if [ -z "$replaced_key_id" ]; then
            log_debug "Headplane OIDC Headscale API key is valid"
            return 0
        fi
        log "Renewing the Headscale API key for Headplane OIDC (it expires within $HEADSCALE_API_KEY_RENEW_DAYS days)..."
    else
        log "Creating Headscale API key for Headplane OIDC (expires in 1 year)..."
    fi

    new_key=$(create_headscale_api_key)

    if [ -z "$new_key" ]; then
        log_error "Failed to create Headscale API key for Headplane OIDC"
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
    HEADPLANE_CHANGED=1
    log "Stored Headplane OIDC Headscale API key at $key_file"
}

init_headplane_config() {
    local config_dir="$PROJECT_DIR/config/headplane"
    local template="$config_dir/config.yaml.template"
    local config="$config_dir/config.yaml"

    if [ -f "$config" ] && [ -s "$config" ]; then
        log_debug "Headplane config already exists, skipping"
        return 0
    fi

    log "Initializing Headplane config from template..."
    COOKIE_SECRET=$(openssl rand -hex 16)
    HEADSCALE_URL="https://headscale.${HOST_NAME}"

    sed \
        -e "s|__COOKIE_SECRET__|$(sed_escape "${COOKIE_SECRET}")|g" \
        -e "s|__HEADSCALE_URL__|$(sed_escape "${HEADSCALE_URL}")|g" \
        "$template" | write_secret_file "$config" || {
        log_error "could not write $config"
        return 1
    }
    fix_ownership "$config"

    HEADPLANE_CHANGED=1
    log "Headplane config written to $config"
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

    HOST_NAME="$(get_env_value HOST_NAME)"
    EMAIL="$(get_env_value EMAIL)"
    HOST_NAME="${HOST_NAME:-pi.lan}"
    HEADSCALE_USER="${EMAIL}"
    if [ -z "$HEADSCALE_USER" ]; then
        die "HEADSCALE_USER (EMAIL) is not set."
    fi

    if ! wait_for_container "pi-headscale" "$MAX_RETRIES" "$RETRY_INTERVAL"; then
        die "Headscale container did not become ready"
    fi

    wait_until Headscale "$MAX_RETRIES" "$RETRY_INTERVAL" check_headscale_ready ||
        die "Failed to connect to Headscale"

    create_user

    if ! wait_for_container "pi-tailscale" "$MAX_RETRIES" "$RETRY_INTERVAL"; then
        die "Tailscale container did not become ready"
    fi

    # Before Headplane, whose agent enrols itself: the first node gets 100.64.0.1,
    # the DNS server config.yaml.template gives every client.
    connect_tailscale_if_needed

    ensure_headplane_oidc_api_key || key_failed=1
    init_headplane_config || log_warn "the Headplane UI may need manual setup"

    if [ "$HEADPLANE_CHANGED" -eq 1 ]; then
        log "Restarting Headplane container to apply its config and Headscale API key..."
        if docker restart pi-headplane >/dev/null 2>&1; then
            log "Headplane restarted"
            [ -z "$HEADPLANE_REPLACED_KEY_ID" ] || expire_headscale_api_key "$HEADPLANE_REPLACED_KEY_ID"
        else
            log_warn "could not restart Headplane; it applies the change on its next start, and a replaced key lapses on its own"
        fi
    fi

    return "$key_failed"
}

main "$@"
