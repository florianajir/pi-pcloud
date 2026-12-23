#!/bin/sh
# Feed kapowarr-bootstrap.py to the Kapowarr container's own python3.
#
# The logic lives in the .py; this is the part that cannot. Kapowarr shares
# gluetun's network namespace, so its API answers on localhost:5656 only from
# inside that container, and the image ships no curl and no jq - a bootstrap
# running on the host would have nothing to connect to.
#
# qBittorrent's login goes in through `docker exec -e`, never as arguments: argv
# is world-readable in the host's process table for the length of the call.
#
# A post-start hook (scripts/run-hooks.sh), so it runs after docker compose up.
# Fails when Kapowarr refused a root folder, a setting or qBittorrent's login, once
# every step has run; the error logged names the step. `rotate-secret.sh qbittorrent`
# runs it too and reports a failure of any of them.

set -eu

. "$(dirname "$0")/lib.sh"

KAPOWARR_CONTAINER="${KAPOWARR_CONTAINER:-pi-kapowarr}"

main() {
    container_is_running "$KAPOWARR_CONTAINER" || { log "Kapowarr not running, skipping"; return 0; }

    local user="" password=""
    # The selection, not the password file, which outlives a disabled qBittorrent.
    if service_selected qbittorrent; then
        user="$(get_env_value ADMIN_USER)"
        password="$(read_env_value_from_file "$QBITTORRENT_ENV_FILE" QBITTORRENT_PASSWORD)"
    fi

    QB_USER="$user" QB_PASS="$password" docker exec -i \
        -e QB_USER -e QB_PASS -e LOG_LEVEL="${LOG_LEVEL:-info}" "$KAPOWARR_CONTAINER" \
        python3 - < "$SCRIPT_DIR/kapowarr-bootstrap.py"

    log_debug "Kapowarr bootstrap complete"
}

main "$@"
