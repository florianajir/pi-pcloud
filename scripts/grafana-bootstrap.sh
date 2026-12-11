#!/bin/sh
# Post-start for Grafana: restart it when a key it mounts under /run/secrets/
# changed since it started. Provisioning reads each $__file{} once, at start,
# and most of those keys are minted after `docker compose up`, by the hooks
# before this one.
#
# A post-start hook (scripts/run-hooks.sh). Idempotent: nothing newer than the
# running container, nothing done.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

CONTAINER="pi-grafana"

# The host path of every file mounted under /run/secrets/, one per line.
secret_sources() {
    docker inspect -f '{{range .Mounts}}{{.Destination}} {{.Source}}{{println}}{{end}}' "$CONTAINER" \
        | while read -r destination source; do
            case "$destination" in
                /run/secrets/*) printf '%s\n' "$source" ;;
            esac
        done
}

main() {
    local started_at="" started="" newer=""

    if ! container_is_running "$CONTAINER"; then
        log_debug "$CONTAINER is not running; nothing to reload"
        return 0
    fi

    # Read apart: `date -d ""` is today's midnight, not an error.
    started_at="$(docker inspect -f '{{.State.StartedAt}}' "$CONTAINER")" && [ -n "$started_at" ] \
        && started="$(date -d "$started_at" +%s)" \
        || die "could not read when $CONTAINER started"

    newer="$(secret_sources | while read -r source; do
        if [ "$(stat -c %Y "$source" 2>/dev/null || echo 0)" -ge "$started" ]; then
            printf '%s ' "${source##*/}"
        fi
    done)"
    if [ -z "$newer" ]; then
        log_debug "$CONTAINER started after its keys last changed"
        return 0
    fi

    log "Restarting $CONTAINER for the keys changed since it started: $newer"
    docker restart "$CONTAINER" >/dev/null || die "could not restart $CONTAINER"
    wait_for_health "$CONTAINER" 60 2 || die "$CONTAINER did not come back healthy"
}

main "$@"
