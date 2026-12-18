#!/bin/sh
# Pre-start: ensure Kapowarr's data directories exist with the right ownership.
# The image entrypoint chowns /app/db and /app/temp_downloads to PUID:PGID, but NOT
# the /comics and /manga library roots. Docker would create them root:root and
# Kapowarr (PUID 1000) could not write imported comics into it. Create it up front
# and hand it (plus the config dirs) to the project owner. Idempotent.
# A pre-start hook (scripts/stack-up.sh), so it runs before docker compose up.
#
# The directories only, never the trees under them: a recursive chown bumps the
# ctime of every file in the library, and the nightly backup then reads all of
# it again.

set -eu

. "$(dirname "$0")/lib.sh"

main() {
    local data_location="" dir=""

    data_location="$(resolve_data_location_path)"

    for dir in "$data_location/comics" \
               "$data_location/manga" \
               "$data_location/kapowarr" \
               "$data_location/kapowarr/db" \
               "$data_location/kapowarr/downloads"; do
        ensure_dir "$dir"
    done
    # Nextcloud and Kavita mount both as well, and a Docker daemon that started
    # either of them first created the folder root-owned.
    repair_handoff_ownership "$data_location/comics" Kapowarr
    repair_handoff_ownership "$data_location/manga" Kapowarr

    log_debug "Ensured Kapowarr data directories"
}

main "$@"
