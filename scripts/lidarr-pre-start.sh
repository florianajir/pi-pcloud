#!/bin/sh
# Pre-start: Lidarr's API key, and the music library folder it fills.
#
# The key goes in through LIDARR__AUTH__APIKEY rather than being scraped out of
# Lidarr's config.xml, so lidarr-bootstrap.py, the Homepage widget and the
# Prowlarr registration all read it before Lidarr has ever started.
#
# download/music is Lidarr's root folder, which it refuses to register before
# the folder exists, and bind-sources.py creates it only while Navidrome binds
# it: Lidarr binds download/ whole, so that an import can hardlink.
#
# A pre-start hook (scripts/stack-up.sh). Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

main() {
    local root_folder=""

    ensure_env_secrets "$PROJECT_DIR/config/lidarr/lidarr.env" LIDARR__AUTH__APIKEY

    root_folder="$(resolve_data_location_path)/download/music"
    if [ ! -d "$root_folder" ]; then
        mkdir "$root_folder"
        log "Created $root_folder"
        chown --reference="${root_folder%/*}" "$root_folder" 2>/dev/null ||
            log_warn "could not give $root_folder the owner of download/ (needs root): Lidarr cannot import into it"
    fi

    log_debug "Ensured Lidarr's API key and root folder"
}

main "$@"
