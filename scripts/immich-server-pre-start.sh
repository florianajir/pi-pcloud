#!/bin/sh
# Renders Immich's config file: the OAuth block from
# config/immich-server/oauth-config.yaml.template, with the OIDC client secret
# authelia-pre-start.sh generates, followed by config/immich-server/config.yaml.
# Immich takes its whole config from IMMICH_CONFIG_FILE, so the secret cannot
# come from an environment variable of its own.
set -eu

. "$(dirname "$0")/lib.sh"

OAUTH_TEMPLATE="$PROJECT_DIR/config/immich-server/oauth-config.yaml.template"
SETTINGS="$PROJECT_DIR/config/immich-server/config.yaml"
# Under authelia-config/ for the secret it holds; compose mounts this one file.
AUTHELIA_DATA_DIR="$(resolve_data_location_path)/authelia-config"
SECRET_FILE="$AUTHELIA_DATA_DIR/secrets/oidc_immich_secret.txt"
CONFIG_FILE="$AUTHELIA_DATA_DIR/immich-oauth-config.yaml"

[ -f "$OAUTH_TEMPLATE" ] || die "Immich OAuth config template not found at $OAUTH_TEMPLATE"
[ -f "$SETTINGS" ] || die "Immich config not found at $SETTINGS"
[ -s "$SECRET_FILE" ] || die "no Immich OIDC client secret at $SECRET_FILE: authelia-pre-start.sh writes it"

HOST_NAME="${HOST_NAME:-$(get_env_value HOST_NAME)}"
HOST_NAME="${HOST_NAME:-pi.lan}"
SECRET="$(cat "$SECRET_FILE")"

# sed_escape: an '&' in HOST_NAME would otherwise stand for the whole match,
# and a '\' or '|' corrupt the expression.
RENDERED="$(
    sed \
        -e "s|__HOST_NAME__|$(sed_escape "$HOST_NAME")|g" \
        -e "s|__OIDC_IMMICH_SECRET__|$(sed_escape "$SECRET")|g" \
        "$OAUTH_TEMPLATE"
    printf '\n'
    cat "$SETTINGS"
)"

if [ -f "$CONFIG_FILE" ] && [ "$RENDERED" = "$(cat "$CONFIG_FILE")" ]; then
    log_debug "$CONFIG_FILE already up to date"
else
    write_file_atomic "$CONFIG_FILE" printf '%s\n' "$RENDERED" ||
        die "could not render $CONFIG_FILE"
    safe_chmod 600 "$CONFIG_FILE"
    log "Rendered $CONFIG_FILE"

    # Immich reads IMMICH_CONFIG_FILE at boot only, and compose does not
    # recreate a container whose bind-mounted file changed.
    if container_is_running pi-immich; then
        log "Restarting Immich to load its new config"
        docker restart pi-immich >/dev/null 2>&1 ||
            log_warn "could not restart Immich; it keeps the config it loaded"
    fi
fi
fix_ownership "$CONFIG_FILE"
