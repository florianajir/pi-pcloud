#!/bin/sh
# Pre-start: Lidarr's API key, and the music library folder it fills.
#
# The key goes in through LIDARR__AUTH__APIKEY rather than being scraped out of
# Lidarr's config.xml, so lidarr-bootstrap.py, the Homepage widget and the
# Prowlarr registration all read it before Lidarr has ever started.
#
# download/music is a handoff: Lidarr (PUID 1000) writes it and Navidrome reads
# it. Left root-owned, by a Docker daemon that created it before either hook
# existed, Lidarr cannot import into it.
#
# A pre-start hook (scripts/stack-up.sh). Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

main() {
    local data_location=""

    ensure_env_secrets "$PROJECT_DIR/config/lidarr/lidarr.env" LIDARR__AUTH__APIKEY

    data_location="$(resolve_data_location_path)"
    ensure_dir "$data_location/lidarr"
    # Both levels: mkdir -p would create download/ as root too under systemd.
    ensure_dir "$data_location/download"
    ensure_dir "$data_location/download/music"
    repair_handoff_ownership "$data_location/download/music" Lidarr

    log_debug "Ensured Lidarr's API key and directories"
}

main "$@"
