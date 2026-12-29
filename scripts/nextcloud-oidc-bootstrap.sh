#!/bin/sh
# Configure Nextcloud OIDC provider for Authelia integration, and install the
# app that the hub's Nextcloud Notes signs in to.
# A post-start hook (scripts/stack-up.sh), so it runs after docker compose up.
# Safe to run multiple times (idempotent).

set -eu

. "$(dirname "$0")/lib.sh"

MAX_RETRIES=60
RETRY_INTERVAL=5
NEXTCLOUD_CONTAINER="${NEXTCLOUD_CONTAINER:-pi-nextcloud}"
OIDC_PROVIDER_ID="${OIDC_PROVIDER_ID:-authelia}"
OIDC_CLIENT_ID="${OIDC_CLIENT_ID:-nextcloud}"
# A minute at most: this script is idempotent, so a slow upgrade is better
# retried on the next start than waited out here.
UPGRADE_WAIT_RETRIES=12

# 0 once occ answers with no upgrade pending, 1 when it never answers. An upgrade
# still pending after UPGRADE_WAIT_RETRIES checks ends the script, successfully.
wait_for_nextcloud() {
    local attempt=0 upgrading=0 status_output=""

    log_debug "Waiting for Nextcloud OCC to be ready..."
    while [ "$attempt" -lt "$MAX_RETRIES" ]; do
        attempt=$((attempt + 1))
        if status_output="$(docker exec "$NEXTCLOUD_CONTAINER" php occ status 2>&1)"; then
            case "$status_output" in
                *"Nextcloud or one of the apps require upgrade"*)
                    upgrading=$((upgrading + 1))
                    if [ "$upgrading" -ge "$UPGRADE_WAIT_RETRIES" ]; then
                        log_warn "Nextcloud is still upgrading; skipping OIDC configuration until the next start"
                        exit 0
                    fi
                    log "Nextcloud is still upgrading, waiting... ($upgrading/$UPGRADE_WAIT_RETRIES)"
                    ;;
                *)
                    log_debug "Nextcloud OCC is ready"
                    return 0
                    ;;
            esac
        fi
        sleep "$RETRY_INTERVAL"
    done

    log_error "Nextcloud OCC did not become ready in time"
    return 1
}

ensure_user_oidc_app() {
    # `app:list` prints Enabled and Disabled in the same "  - <appid>: <ver>"
    # shape, so grepping its plain output matches a *disabled* user_oidc too —
    # the app:enable below would then be skipped and configure_provider would
    # die against a disabled app on every start. --enabled --output=json
    # distinguishes the two.
    if docker exec "$NEXTCLOUD_CONTAINER" php occ app:list --enabled --output=json 2>/dev/null \
        | jq -e '.enabled | has("user_oidc")' >/dev/null 2>&1; then
        log_debug "user_oidc app already enabled"
        return 0
    fi

    if docker exec "$NEXTCLOUD_CONTAINER" php occ app:install user_oidc >/dev/null 2>&1; then
        log "Installed and enabled user_oidc app"
        return 0
    fi

    if docker exec "$NEXTCLOUD_CONTAINER" php occ app:enable user_oidc >/dev/null 2>&1; then
        log "Enabled already-installed user_oidc app"
        return 0
    fi

    log_error "Unable to install or enable Nextcloud app 'user_oidc'"
    return 1
}

# Nextcloud records a version once an install is complete: without one, the app is
# missing or half installed. With one, an app an administrator disabled stays so.
ensure_notes_app() {
    if docker exec "$NEXTCLOUD_CONTAINER" php occ config:app:get notes installed_version >/dev/null 2>&1; then
        log_debug "Notes app already installed"
        return 0
    fi
    docker exec "$NEXTCLOUD_CONTAINER" php occ app:install notes >/dev/null 2>&1 \
        || docker exec "$NEXTCLOUD_CONTAINER" php occ app:enable notes >/dev/null 2>&1 \
        || return 1
    log "Installed the Notes app"
}

# Unconditional, and it has to stay that way. `occ user_oidc:provider <id>
# --output=json` returns id, identifier, clientId, discoveryEndpoint, scope and
# settings - and no client secret, because Nextcloud does not hand it back. So
# there is no way to compare the one field most likely to have changed, and
# skipping the write when everything readable matches would leave a regenerated
# Authelia client secret sitting in authelia-config/secrets/ while Nextcloud
# kept the old one. SSO would break with nothing to say why.
#
# Rewriting every boot is the propagation path, not an oversight: it looks like
# a missing idempotence check in the log and it is load-bearing.
# Authelia's portal logout route, not an end_session_endpoint - see
# docs/SECURITY.md.
#
# The trailing `&ignored=` is load-bearing, not a typo: user_oidc appends
# `?post_logout_redirect_uri=...&client_id=...` unconditionally, and without a
# parameter to absorb it that second `?` lands inside `rd` and corrupts it.
# Keep `rd` percent-encoded for the same reason.
#
# Setting this also wakes user_oidc's TokenInvalidatedListener, gated on
# nothing else, which GETs the URL server-side on non-interactive token
# invalidations with the decrypted ID token in the query - so it lands in
# Traefik's access log. Accepted: the listener has no off switch and the
# browser redirect reads the same column. Interactive logout never hits it.
end_session_endpoint_uri() {
    local return_to="https%3A%2F%2Fnextcloud.${HOST_NAME}%2F"

    printf 'https://auth.%s/logout?rd=%s&ignored=' "$HOST_NAME" "$return_to"
}

# Only `admin` and the families follow LLDAP. Without the filter, Nextcloud
# creates a group for each name in the claim: `app-nextcloud`, which people of
# several families share, would let them find each other. It also takes people out
# of the groups an admin put them in by hand.
configure_provider() {
    local client_secret="$1"
    local discovery_uri="https://auth.${HOST_NAME}/.well-known/openid-configuration"
    local end_session_uri
    end_session_uri="$(end_session_endpoint_uri)"

    # The secret reaches occ through the environment: `-e NAME` with no value
    # copies it from this one, so it is in no argv on the host.
    OIDC_CLIENT_SECRET="$client_secret" docker exec -e OIDC_CLIENT_SECRET \
        "$NEXTCLOUD_CONTAINER" \
        php occ user_oidc:provider "$OIDC_PROVIDER_ID" \
        --clientid="$OIDC_CLIENT_ID" \
        --clientsecret-env=OIDC_CLIENT_SECRET \
        --discoveryuri="$discovery_uri" \
        --endsessionendpointuri="$end_session_uri" \
        --scope="openid email profile groups" \
        --mapping-uid="email" \
        --mapping-display-name="name" \
        --mapping-email="email" \
        --mapping-groups="groups" \
        --group-provisioning=1 \
        --group-whitelist-regex='/^(admin|household|family-.+)$/' \
        --group-restrict-login-to-whitelist=0 \
        --unique-uid=0 \
        --resolve-nested-claims=1 \
        --check-bearer=0 \
        --bearer-provisioning=0 \
        >/dev/null

    log_debug "OIDC provider '$OIDC_PROVIDER_ID' reasserted (the client secret cannot be read back to compare)"
}

verify_provider() {
    docker exec "$NEXTCLOUD_CONTAINER" php occ user_oidc:provider "$OIDC_PROVIDER_ID" --output=json >/dev/null 2>&1
}

configure_oidc_only_login() {
    docker exec "$NEXTCLOUD_CONTAINER" \
        php occ --no-interaction config:app:set user_oidc allow_multiple_user_backends --type=string --value=0 \
        >/dev/null

    log "Configured Nextcloud for OIDC-only login redirect"
}

verify_oidc_only_login() {
    app_value="$(docker exec "$NEXTCLOUD_CONTAINER" php occ config:app:get user_oidc allow_multiple_user_backends 2>/dev/null | tr -d '\r\n')"
    system_value="$(docker exec "$NEXTCLOUD_CONTAINER" php occ config:system:get hide_login_form 2>/dev/null | tr -d '\r\n')"

    [ "$app_value" = "0" ] && [ "$system_value" = "true" ]
}

main() {
    log_debug "=== Nextcloud OIDC Bootstrap ==="

    if [ ! -f "$ENV_FILE" ]; then
        die ".env missing at $ENV_FILE"
    fi

    HOST_NAME="$(get_env_value HOST_NAME)"
    HOST_NAME="${HOST_NAME:-pi.lan}"

    if ! wait_for_container "$NEXTCLOUD_CONTAINER" "$MAX_RETRIES" "$RETRY_INTERVAL"; then
        exit 1
    fi

    wait_for_nextcloud || exit 1

    ensure_user_oidc_app || exit 1

    OIDC_CLIENT_SECRET="$(get_oidc_secret "nextcloud")" || {
        die "Could not read Nextcloud OIDC client secret"
    }

    configure_provider "$OIDC_CLIENT_SECRET"

    if ! verify_provider; then
        die "OIDC provider verification failed"
    fi

    if verify_oidc_only_login; then
        log_debug "Nextcloud already redirects to OIDC only"
    else
        configure_oidc_only_login
        verify_oidc_only_login || die "OIDC-only login verification failed"
    fi

    ensure_notes_app || die "Could not install Nextcloud's Notes app"

    log_debug "Nextcloud OIDC configured successfully"
}

main "$@"
