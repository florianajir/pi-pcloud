#!/bin/sh
# Pre-start: the folder yubal downloads into. Started before any other service
# that uses download/, it would leave the Docker daemon to create download/
# root-owned: yubal's entrypoint hands over only its own folder, and qBittorrent
# (PUID 1000) could then create no category folder beside it.
#
# A pre-start hook (scripts/stack-up.sh). Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

main() {
    local data_location=""

    data_location="$(resolve_data_location_path)"
    # Both levels: mkdir -p would create download/ as root too under systemd.
    ensure_dir "$data_location/download"
    ensure_dir "$data_location/download/youtube-music"

    log_debug "Ensured yubal's download directory"
}

main "$@"
