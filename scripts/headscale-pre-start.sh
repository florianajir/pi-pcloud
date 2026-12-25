#!/bin/sh
# Render Headscale's config and policy from their templates, and create the
# secrets Headplane mounts.

set -eu

. "$(dirname "$0")/lib.sh"

POLICY_TEMPLATE_FILE="$PROJECT_DIR/config/headscale/policy.hujson.template"
POLICY_FILE="$PROJECT_DIR/config/headscale/policy.hujson"
CONFIG_TEMPLATE_FILE="$PROJECT_DIR/config/headscale/config.yaml.template"
CONFIG_FILE="$PROJECT_DIR/config/headscale/config.yaml"

# `docker compose up` refuses to start Headplane without either file.
ensure_headplane_secrets() {
    local key_dir="$PROJECT_DIR/config/headplane"
    local secret_dir=""
    secret_dir="$(resolve_data_location_path)/headplane-secrets"

    # headscale-init.sh mints the real key over this placeholder, once Headscale runs.
    mkdir -p "$key_dir"
    ensure_secret_file "$key_dir/headscale_api_key" "the Headplane API key file" 600 \
        printf 'pending-headscale-api-key\n'
    fix_ownership "$key_dir"

    mkdir -p "$secret_dir"
    safe_chmod 700 "$secret_dir"
    # Headplane takes exactly 32 characters, half of what generate_secret makes.
    ensure_secret_file "$secret_dir/cookie_secret" "Headplane's cookie secret" 600 openssl rand -hex 16
    fix_ownership "$secret_dir"
}

# Usage: group_members <group>
# Its members in the current policy, as headscale-policy-bootstrap.py wrote them.
group_members() {
    [ -f "$POLICY_FILE" ] || return 0
    sed -n "s/^ *\"group:$1\": \[\(.*\)\],\$/\1/p" "$POLICY_FILE"
}

# At every start, or a setting Headscale refuses would keep it down once corrected.
# With the members it had: LLDAP is not up yet to name them.
render_policy() {
    local policy=""
    policy=$(render_template "$POLICY_TEMPLATE_FILE" \
        __HOST_LAN_SUBNET__ "$HOST_LAN_SUBNET" \
        __HOST_LAN_IP__ "$(get_env_value HOST_LAN_IP)" \
        __HOUSEHOLD__ "$(group_members household)" \
        __APPS__ "$(group_members apps)" \
        __APP_CHAT__ "$(group_members app-chat)")
    if [ -f "$POLICY_FILE" ] && [ "$policy" = "$(cat "$POLICY_FILE")" ]; then
        log_debug "Policy already up to date"
        return 0
    fi
    write_file_atomic "$POLICY_FILE" printf '%s\n' "$policy" || die "could not write $POLICY_FILE"
    fix_ownership "$POLICY_FILE"
    log "Rendered policy to $POLICY_FILE"
}

main() {
    ensure_headplane_secrets

    if [ ! -f "$POLICY_TEMPLATE_FILE" ]; then
        die "policy template not found at $POLICY_TEMPLATE_FILE"
    fi

    if [ ! -f "$CONFIG_TEMPLATE_FILE" ]; then
        die "config template not found at $CONFIG_TEMPLATE_FILE"
    fi

    HOST_NAME="$(get_env_value HOST_NAME)"
    HOST_LAN_SUBNET="$(get_env_value HOST_LAN_SUBNET)"

    HOST_NAME="${HOST_NAME:-pi.lan}"
    HOST_LAN_SUBNET="${HOST_LAN_SUBNET:-192.168.1.0/24}"

    # Read here rather than through get_oidc_secret, because the error below needs
    # the path. -r rather than -f: in a run by hand as a normal user, the
    # root-owned 600 file would otherwise silently read as empty.
    OIDC_SECRET_FILE="$(resolve_data_location_path)/authelia-config/secrets/oidc_headscale_secret.txt"
    OIDC_HEADSCALE_SECRET=""
    if [ -r "$OIDC_SECRET_FILE" ]; then
        OIDC_HEADSCALE_SECRET=$(cat "$OIDC_SECRET_FILE")
    fi

    render_policy

    # Authelia has this client as confidential (public: false, hashed secret), so
    # substituting an empty string does not produce a degraded config - it
    # produces one Authelia rejects every login against, while headscale starts
    # happily: only_start_if_oidc_is_available gates on the *discovery* call,
    # which reads the issuer alone and never the secret, so it cannot catch
    # this. Worse, the "already up to date" check below then preserves it on
    # every later run. Never write that file.
    if [ -z "$OIDC_HEADSCALE_SECRET" ]; then
        # The secrets directory is mode 700 root-owned, so a non-root run cannot
        # even stat the file: absent and forbidden look identical from here
        # unless the directory itself is tested for searchability.
        if [ -e "$OIDC_SECRET_FILE" ] || [ ! -x "$(dirname "$OIDC_SECRET_FILE")" ]; then
            log_error "cannot read $OIDC_SECRET_FILE - run this as root, the way the systemd unit does"
        else
            log_error "OIDC secret missing at $OIDC_SECRET_FILE - run authelia-pre-start.sh first"
        fi
        if [ -f "$CONFIG_FILE" ]; then
            # Whatever is already there at least kept working until now.
            log "Leaving $CONFIG_FILE untouched"
            exit 0
        fi
        exit 1
    fi

    UPDATED_CONFIG=$(render_template "$CONFIG_TEMPLATE_FILE" \
        __HOST_NAME__ "$HOST_NAME" \
        __OIDC_HEADSCALE_SECRET__ "$OIDC_HEADSCALE_SECRET")

    if [ -f "$CONFIG_FILE" ] && [ "$UPDATED_CONFIG" = "$(cat "$CONFIG_FILE")" ]; then
        log_debug "Config already up to date"
        exit 0
    fi

    printf '%s\n' "$UPDATED_CONFIG" | write_secret_file "$CONFIG_FILE" ||
        die "could not write $CONFIG_FILE"
    fix_ownership "$CONFIG_FILE"
    log "Rendered config to $CONFIG_FILE"
}

main "$@"
