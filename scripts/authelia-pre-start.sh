#!/bin/sh
# Generate Authelia secrets and render configuration from template.
# Idempotent: existing secrets and configuration are preserved.

set -eu

. "$(dirname "$0")/lib.sh"

CONFIG_TEMPLATE="$PROJECT_DIR/config/authelia/configuration.yml.template"

# Clients whose secret a non-root uid reads (Grafana, uid 472, through
# `$__file{}`; Yuvomi, uid 1000): 0644, and the 0700 directory protects it, as it
# does redis-pre-start.sh's two.
WORLD_READABLE_CLIENTS="grafana yuvomi"

# The OIDC clients the template declares, by the hash file each client_secret reads.
oidc_clients() {
    sed -n 's|.*{{ secret "/config/secrets/oidc_\([a-z0-9-]*\)_secret_hash" }}.*|\1|p' "$CONFIG_TEMPLATE"
}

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

# PBKDF2-SHA512 of the secret in FILE, in Authelia's format. The plaintext
# goes through the environment: argv is world-readable in the process table.
# Called inside write_file_atomic's `if`, where set -e is off: without the
# guard, a failed read would hash an empty string into a hash never rebuilt.
hash_pbkdf2_of_file() {
    local plaintext=""
    plaintext="$(cat "$1")" && [ -n "$plaintext" ] || return 1
    PBKDF2_PLAINTEXT="$plaintext" python3 -c "
import hashlib, os, base64
pw = os.environ['PBKDF2_PLAINTEXT'].encode()
salt = os.urandom(16)
dk = hashlib.pbkdf2_hmac('sha512', pw, salt, 310000)
s = base64.b64encode(salt).rstrip(b'=').decode().replace('+','.')
d = base64.b64encode(dk).rstrip(b'=').decode().replace('+','.')
print(f'\$pbkdf2-sha512\$310000\${s}\${d}')
"
}

# Everything Traefik's `lan` middleware admits, as the items of a YAML list.
inside_networks() {
    local ranges="" key="" value=""
    ranges="$(allow_ip_ranges)"
    for key in HOST_LAN_SUBNET6 WAN_HAIRPIN_IP; do
        value="$(get_env_value_clean "$key")"
        ranges="$ranges${value:+,$value}"
    done
    printf '%s' "$ranges" | sed "s/[^,]\{1,\}/'&'/g; s/,/, /g"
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
    if [ ! -f "$CONFIG_TEMPLATE" ]; then
        die "Authelia config template not found at $CONFIG_TEMPLATE"
    fi
    CLIENTS="$(oidc_clients)"
    [ -n "$CLIENTS" ] || die "no OIDC client_secret found in $CONFIG_TEMPLATE"
    # A client_secret spelled otherwise would get no secret here, and fail
    # Authelia only at its start.
    [ "$(printf '%s\n' "$CLIENTS" | wc -l)" -eq "$(grep -c '^[[:space:]]*client_secret:' "$CONFIG_TEMPLATE")" ] ||
        die "a client_secret in $CONFIG_TEMPLATE does not read its oidc_<id>_secret_hash file"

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

    for client in $CLIENTS; do
        case " $WORLD_READABLE_CLIENTS " in
            *" $client "*) mode=644 ;;
            *) mode=600 ;;
        esac
        generate_oidc_secret "oidc_${client}_secret" "$mode"
    done

    ensure_config_target_is_file "$CONFIG_FILE"

    TMP_RENDERED="$(mktemp)"
    TMP_KEY_INDENTED="$(mktemp)"
    trap 'rm -f "$TMP_RENDERED" "$TMP_KEY_INDENTED"' EXIT INT TERM

    render_template "$CONFIG_TEMPLATE" __HOST_NAME__ "$HOST_NAME" __INSIDE__ "$(inside_networks)" > "$TMP_RENDERED"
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

    fix_ownership "$SECRETS_DIR"
    fix_ownership "$AUTHELIA_DATA_DIR"

    log_debug "Authelia pre-start complete"
}

main "$@"
