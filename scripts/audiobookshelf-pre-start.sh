#!/bin/sh
# Pre-start: create the directories Audiobookshelf binds, and make sure the
# audiobook library is writable by the service that fills it.
#
# Audiobookshelf itself runs as root and would be happy with whatever the Docker
# daemon creates. The reason this hook exists is the folder it shares with
# Shelfmark (DESTINATION_AUDIOBOOK), which has no writer until a download
# completes, so the Docker daemon creates it root-owned.
#
# A pre-start hook (scripts/stack-up.sh). Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

main() {
    local data_location=""

    data_location="$(resolve_data_location_path)"

    ensure_dir "$data_location/audiobookshelf"
    ensure_dir "$data_location/audiobookshelf/config"
    ensure_dir "$data_location/audiobookshelf/metadata"
    # Both levels: mkdir -p would create download/ as root too under systemd.
    ensure_dir "$data_location/download"
    ensure_dir "$data_location/download/audiobooks"
    repair_handoff_ownership "$data_location/download/audiobooks" Shelfmark

    log_debug "Ensured Audiobookshelf directories"
}

main "$@"
