#!/bin/sh
# Configure Nextcloud OIDC provider for Authelia integration.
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
# The hash of the last provider write, kept beside Nextcloud's own config and
# read through the container, whoever owns that directory on the host.
PROVIDER_FINGERPRINT_FILE=/var/www/html/config/.oidc-provider-fingerprint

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

verify_provider() {
    docker exec "$NEXTCLOUD_CONTAINER" php occ user_oidc:provider "$OIDC_PROVIDER_ID" --output=json >/dev/null 2>&1
}

# `occ user_oidc:provider <id> --output=json` returns no client secret, so the
# field most likely to change - a regenerated Authelia secret - cannot be read
# back. The write is skipped only when the hash of everything it would apply,
# secret included, matches the last write's and the provider still exists.
configure_provider() {
    local client_secret="$1" fingerprint=""

    set -- user_oidc:provider "$OIDC_PROVIDER_ID" \
        --clientid="$OIDC_CLIENT_ID" \
        --clientsecret-env=OIDC_CLIENT_SECRET \
        --discoveryuri="https://auth.${HOST_NAME}/.well-known/openid-configuration" \
        --endsessionendpointuri="$(end_session_endpoint_uri)" \
        --scope="openid email profile groups" \
        --mapping-uid="email" \
        --mapping-display-name="name" \
        --mapping-email="email" \
        --mapping-groups="groups" \
        --group-provisioning=1 \
        --group-restrict-login-to-whitelist=0 \
        --unique-uid=0 \
        --resolve-nested-claims=1 \
        --check-bearer=0 \
        --bearer-provisioning=0

    fingerprint="$(printf '%s\n' "$@" "$client_secret" | sha256sum | cut -d' ' -f1)"
    [ -n "$fingerprint" ] || die "could not hash the OIDC provider settings"

    if [ "$(docker exec "$NEXTCLOUD_CONTAINER" cat "$PROVIDER_FINGERPRINT_FILE" 2>/dev/null || true)" = "$fingerprint" ] &&
        verify_provider; then
        log_debug "OIDC provider '$OIDC_PROVIDER_ID' is already up to date"
        return 0
    fi

    ensure_user_oidc_app || exit 1

    # The secret reaches occ through the environment: `-e NAME` with no value
    # copies it from this one, so it is in no argv on the host.
    OIDC_CLIENT_SECRET="$client_secret" docker exec -e OIDC_CLIENT_SECRET \
        "$NEXTCLOUD_CONTAINER" php occ "$@" >/dev/null
    verify_provider || die "OIDC provider verification failed"

    printf '%s\n' "$fingerprint" |
        docker exec -i -u www-data "$NEXTCLOUD_CONTAINER" sh -c 'cat > "$1"' sh "$PROVIDER_FINGERPRINT_FILE" ||
        log_warn "could not record the OIDC provider's fingerprint; the next start writes the provider again"
    log "Configured OIDC provider '$OIDC_PROVIDER_ID'"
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

    OIDC_CLIENT_SECRET="$(get_oidc_secret "nextcloud" "NEXTCLOUD_OIDC_CLIENT_SECRET")" || {
        die "Could not read Nextcloud OIDC client secret"
    }

    if [ -z "$OIDC_CLIENT_SECRET" ]; then
        die "Nextcloud OIDC client secret is empty"
    fi

    configure_provider "$OIDC_CLIENT_SECRET"

    if verify_oidc_only_login; then
        log_debug "Nextcloud already redirects to OIDC only"
    else
        configure_oidc_only_login
        verify_oidc_only_login || die "OIDC-only login verification failed"
    fi

    log_debug "Nextcloud OIDC configured successfully"
}

main "$@"
