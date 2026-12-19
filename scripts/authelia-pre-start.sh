#!/bin/sh
# Generate Authelia secrets and render configuration from template.
# Idempotent: existing secrets and configuration are preserved.

set -eu

. "$(dirname "$0")/lib.sh"

CONFIG_TEMPLATE="$PROJECT_DIR/config/authelia/configuration.yml.template"
IMMICH_OAUTH_TEMPLATE="$PROJECT_DIR/config/immich/oauth-config.yaml.template"
IMMICH_CONFIG="$PROJECT_DIR/config/immich/config.yaml"

# Generate a plaintext secret file and its PBKDF2 hash companion.
# Usage: generate_oidc_secret <name> [mode]  (e.g. "oidc_nextcloud_secret")
# Creates: <name>.txt  (plaintext, for OIDC clients)
#          <name>_hash (PBKDF2, for Authelia config)
generate_oidc_secret() {
    local name="$1" mode="${2:-600}"
    local txt_file="$SECRETS_DIR/${name}.txt"

    ensure_secret_file "$txt_file" "$name" "$mode"
    ensure_secret_file "$SECRETS_DIR/${name}_hash" "${name}_hash" 600 \
        hash_pbkdf2_of_file "$txt_file"
}

# Called inside write_file_atomic's `if`, where set -e is off: without the
# guard, a failed read would hash an empty string into a hash never rebuilt.
hash_pbkdf2_of_file() {
    local plaintext=""
    plaintext="$(cat "$1")" && [ -n "$plaintext" ] || return 1
    hash_pbkdf2 "$plaintext"
}

# openssl writes progress to stderr; only the key on stdout matters here.
openssl_genrsa_2048() {
    command -v openssl >/dev/null 2>&1 || {
        log_error "openssl is required to generate the OIDC RSA private key"
        return 1
    }
    openssl genrsa 2048 2>/dev/null
}

main() {
    HOST_NAME="${HOST_NAME:-$(get_env_value HOST_NAME)}"
    DATA_LOCATION="$(resolve_data_location_path)"
    PASSWORD="${PASSWORD:-$(get_env_value PASSWORD)}"

    HOST_NAME="${HOST_NAME:-pi.lan}"

    if [ -z "$PASSWORD" ]; then
        die "PASSWORD is not set in .env"
    fi

    AUTHELIA_DATA_DIR="$DATA_LOCATION/authelia-config"
    CONFIG_FILE="$AUTHELIA_DATA_DIR/configuration.yml"
    SECRETS_DIR="$DATA_LOCATION/authelia-config/secrets"
    mkdir -p "$AUTHELIA_DATA_DIR"
    mkdir -p "$SECRETS_DIR"
    safe_chmod 700 "$SECRETS_DIR"

    for secret in jwt_secret session_secret storage_encryption_key oidc_hmac_secret; do
        ensure_secret_file "$SECRETS_DIR/$secret" "$secret"
    done

    # Authelia binds to lldap as its admin, whose password is PASSWORD.
    ensure_secret_file "$SECRETS_DIR/ldap_password" ldap_password 600 \
        printf '%s' "$PASSWORD"

    ensure_secret_file "$SECRETS_DIR/oidc_private_key.pem" "the OIDC RSA private key" 600 \
        openssl_genrsa_2048

    # Add a client here when declaring one in configuration.yml.template, as
    # <id>:644 if it reads the file as a non-root uid (Grafana, uid 472, through
    # `$__file{}`): the 0700 directory protects it, as it does redis-pre-start.sh's two.
    for client in nextcloud immich beszel dockhand headplane headscale open-webui kavita vaultwarden shelfmark audiobookshelf agentgateway freshrss homepage trilium grafana:644 aiostreams aiometadata forgejo tuwunel paperless; do
        mode="${client#*:}"
        [ "$mode" != "$client" ] || mode=600
        generate_oidc_secret "oidc_${client%:*}_secret" "$mode"
    done

    if [ ! -f "$CONFIG_TEMPLATE" ]; then
        die "Authelia config template not found at $CONFIG_TEMPLATE"
    fi

    ensure_config_target_is_file "$CONFIG_FILE"

    TMP_RENDERED="$(mktemp)"
    TMP_KEY_INDENTED="$(mktemp)"
    trap 'rm -f "$TMP_RENDERED" "$TMP_KEY_INDENTED"' EXIT INT TERM

    sed -e "s|__HOST_NAME__|$(sed_escape "$HOST_NAME")|g" "$CONFIG_TEMPLATE" > "$TMP_RENDERED"
    sed 's/^/          /' "$SECRETS_DIR/oidc_private_key.pem" > "$TMP_KEY_INDENTED"

    RENDERED=$(awk -v key_file="$TMP_KEY_INDENTED" '
        $0 == "__OIDC_PRIVATE_KEY__" {
            while ((getline line < key_file) > 0) print line
            close(key_file)
            next
        }
        { print }
    ' "$TMP_RENDERED")

    rm -f "$TMP_RENDERED" "$TMP_KEY_INDENTED"
    trap - EXIT INT TERM

    if [ -f "$CONFIG_FILE" ] && [ "$RENDERED" = "$(cat "$CONFIG_FILE")" ]; then
        log_debug "configuration.yml already up to date"
    else
        # Atomic, so a half-written config can never be what Authelia parses on
        # the start that follows. Swapping the inode under the single-file bind
        # mount is fine: Authelia only reads this at start, and Docker re-resolves
        # the host path every time the container starts.
        write_file_atomic "$CONFIG_FILE" printf '%s\n' "$RENDERED" \
            || die "Failed to render configuration.yml to $CONFIG_FILE"
        log "Rendered configuration.yml to $CONFIG_FILE"
        # Authelia reads this file once, at startup, and `compose up -d` only
        # recreates a container whose *definition* changed - which a new OIDC
        # client or access rule is not. Without this an update renders the new
        # config and every client added by it fails to authenticate until
        # someone restarts Authelia by hand.
        if container_is_running "pi-authelia"; then
            log "Restarting Authelia to load the new configuration"
            compose restart authelia >/dev/null || log_warn "could not restart Authelia"
        fi
    fi

    if [ ! -f "$IMMICH_OAUTH_TEMPLATE" ]; then
        die "Immich OAuth config template not found at $IMMICH_OAUTH_TEMPLATE"
    fi
    if [ ! -f "$IMMICH_CONFIG" ]; then
        die "Immich config not found at $IMMICH_CONFIG"
    fi

    IMMICH_OAUTH_CONFIG_FILE="$AUTHELIA_DATA_DIR/immich-oauth-config.yaml"
    IMMICH_OAUTH_SECRET="$(cat "$SECRETS_DIR/oidc_immich_secret.txt")"
    # Both values go through sed_escape, like the configuration.yml render
    # above: an unescaped '&' in HOST_NAME is replaced by the whole match (so
    # every rendered URL silently points at a nonexistent issuer), and a '\' or
    # '|' corrupts or terminates the expression.
    IMMICH_OAUTH_RENDERED=$(
        sed \
            -e "s|__HOST_NAME__|$(sed_escape "$HOST_NAME")|g" \
            -e "s|__OIDC_IMMICH_SECRET__|$(sed_escape "$IMMICH_OAUTH_SECRET")|g" \
            "$IMMICH_OAUTH_TEMPLATE"
        printf '\n'
        cat "$IMMICH_CONFIG"
    )

    if [ -f "$IMMICH_OAUTH_CONFIG_FILE" ] && [ "$IMMICH_OAUTH_RENDERED" = "$(cat "$IMMICH_OAUTH_CONFIG_FILE")" ]; then
        log_debug "immich-oauth-config.yaml already up to date"
    else
        write_file_atomic "$IMMICH_OAUTH_CONFIG_FILE" \
            printf '%s\n' "$IMMICH_OAUTH_RENDERED" \
            || die "Failed to render immich-oauth-config.yaml to $IMMICH_OAUTH_CONFIG_FILE"
        safe_chmod 600 "$IMMICH_OAUTH_CONFIG_FILE"
        log "Rendered immich-oauth-config.yaml to $IMMICH_OAUTH_CONFIG_FILE"

        # Immich reads IMMICH_CONFIG_FILE at boot and caches it, and a bind
        # mount whose content changed is no reason for compose to recreate the
        # container, so without this the new values sit on disk unread. Only
        # reached when the render differed; a fresh install skips it and reads
        # the file when it starts.
        if container_is_running "${IMMICH_CONTAINER:-pi-immich}"; then
            log "Restarting Immich so it re-reads the rendered OAuth config"
            docker restart "${IMMICH_CONTAINER:-pi-immich}" >/dev/null 2>&1 \
                || log_warn "could not restart Immich; it keeps the previously loaded OAuth config"
        fi
    fi

    fix_ownership "$SECRETS_DIR"
    fix_ownership "$AUTHELIA_DATA_DIR"

    log_debug "Authelia pre-start complete"
}

main "$@"
