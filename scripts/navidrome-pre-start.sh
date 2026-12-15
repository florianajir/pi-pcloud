#!/bin/sh
# Pre-start: the music folder Navidrome mounts read-only. Started without Lidarr,
# it would leave the Docker daemon to create download/ and download/music/
# root-owned, which qBittorrent and Lidarr (PUID 1000) then cannot write into.
#
# A pre-start hook (scripts/stack-up.sh). Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

main() {
    local data_location=""

    data_location="$(resolve_data_location_path)"
    # Both levels: mkdir -p would create download/ as root too under systemd.
    ensure_dir "$data_location/download"
    ensure_dir "$data_location/download/music"

    log_debug "Ensured Navidrome's music directory"
}

main "$@"
