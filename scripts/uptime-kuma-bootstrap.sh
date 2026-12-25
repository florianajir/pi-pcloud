#!/bin/sh
# Bootstrap Uptime Kuma: auto-configures admin account, ntfy notifications,
# Docker host, and container monitors for every service compose declares.
# Runs the Python bootstrap script in a throwaway container of the image
# config/uptime-kuma builds, on the same Docker network as Uptime Kuma.

set -eu

. "$(dirname "$0")/lib.sh"

PYTHON_SCRIPT="$SCRIPT_DIR/uptime-kuma-bootstrap.py"
BUILD_CONTEXT="$PROJECT_DIR/config/uptime-kuma"
BOOTSTRAP_IMAGE="pi-uptime-kuma-bootstrap:local"
CONTEXT_LABEL="pi-pcloud.build-context"
MAX_RETRIES=90
RETRY_INTERVAL=2

# Only for files that changed: even from the layer cache, `docker build` asks the
# registry for the base image. Their hash is a label rather than the tag, so that
# the image a build replaces is left untagged, for `make update` to prune.
ensure_bootstrap_image() {
    local wanted="" built=""
    wanted="$(cd "$BUILD_CONTEXT" && find . -type f -exec sha256sum {} + | sort | file_digest -)"
    built="$(docker image inspect -f "{{index .Config.Labels \"$CONTEXT_LABEL\"}}" "$BOOTSTRAP_IMAGE" 2>/dev/null || true)"
    if [ "$built" = "$wanted" ]; then
        log_debug "$BOOTSTRAP_IMAGE is already built from this config/uptime-kuma"
        return 0
    fi
    docker build --quiet --label "$CONTEXT_LABEL=$wanted" --tag "$BOOTSTRAP_IMAGE" "$BUILD_CONTEXT" >/dev/null ||
        die "could not build $BOOTSTRAP_IMAGE from config/uptime-kuma"
    log "Built $BOOTSTRAP_IMAGE"
}

main() {
    log_debug "=== Uptime Kuma Bootstrap ==="

    if [ ! -f "$ENV_FILE" ]; then
        die ".env missing at $ENV_FILE"
    fi

    wait_for_container "pi-uptime-kuma" "$MAX_RETRIES" "$RETRY_INTERVAL"
    wait_for_health "pi-uptime-kuma" "$MAX_RETRIES" "$RETRY_INTERVAL"

    # The healthcheck passes a little before the Socket.IO endpoint answers, on a
    # container that has only just started.
    started="$(docker inspect -f '{{.State.StartedAt}}' pi-uptime-kuma)"
    [ "$(($(date +%s) - $(date -d "$started" +%s 2>/dev/null || echo 0)))" -gt 60 ] || sleep 5

    ensure_bootstrap_image

    HOST_NAME="${HOST_NAME:-$(get_env_value HOST_NAME)}"

    # This one value rather than the .env bind-mounted, which would put every
    # secret in the stack inside the bootstrap container.
    ADMIN_USER="${ADMIN_USER:-$(get_env_value_clean ADMIN_USER)}"
    [ -n "$ADMIN_USER" ] || die "ADMIN_USER is not set in .env"
    export ADMIN_USER

    # Both computed here because the bootstrap container has no docker CLI.
    CONTAINER_SERVICES="$(run_script services-catalogue.py containers)"
    # Monitors of profile-disabled services get paused (not deleted) by the python
    # side. Empty (compose failure) makes it keep every monitor active instead.
    ENABLED_SERVICES="$(selected_services | paste -sd, -)"
    if [ -n "$ENABLED_SERVICES" ]; then
        log_debug "Enabled services: $ENABLED_SERVICES"
    else
        log_warn "could not determine enabled services; no monitors will be paused or resumed"
    fi

    # Run bootstrap Python script inside a temporary container on the frontend
    # network so it can reach pi-uptime-kuma:3001 and pi-ntfy by container name.
    docker run --rm \
        --name pi-uptime-kuma-bootstrap \
        --network frontend \
        -v "$PYTHON_SCRIPT:/bootstrap.py:ro" \
        -v /etc/localtime:/etc/localtime:ro \
        -v "$PROJECT_DIR/config/ntfy/ntfy.env:/project/config/ntfy/ntfy.env:ro" \
        -e PROJECT_DIR=/project \
        -e UPTIME_KUMA_URL=http://pi-uptime-kuma:3001 \
        -e HOST_NAME="$HOST_NAME" \
        -e ADMIN_USER \
        -e CONTAINER_SERVICES="$CONTAINER_SERVICES" \
        -e ENABLED_SERVICES="$ENABLED_SERVICES" \
        -e LOG_LEVEL="${LOG_LEVEL:-info}" \
        -e LOG_STYLE="$LOG_STYLE" \
        "$BOOTSTRAP_IMAGE" \
        python /bootstrap.py
}

main "$@"
