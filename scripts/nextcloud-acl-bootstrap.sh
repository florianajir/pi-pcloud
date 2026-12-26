#!/bin/sh
# Lets Nextcloud organise the media libraries it mounts, not just share them.
#
# Making those bind mounts read-write in compose/compose-cloud.yaml is necessary but not
# sufficient. Nextcloud's PHP runs as uid 33 (www-data) while everything under
# DATA_LOCATION belongs to uid/gid 1000 in mode 0755, so uid 33 would still get
# r-x and could not create, move or delete anything - the Files app would show
# a permission error on every attempt. A supplementary group cannot fix that:
# Apache's initgroups() discards `group_add`. This hook grants uid 33 itself
# write access to the tree.
#
# POSIX ACLs rather than `chmod -R g+w`, because a chmod does not survive. The
# services that fill these folders - qBittorrent, Kapowarr, Shelfmark - all run
# with umask 022, so every directory they create afterwards would come back
# 0755 and Nextcloud would silently lose access to exactly the new downloads it
# is most likely to be asked to tidy up. A *default* ACL is inherited by
# whatever is created later, umask notwithstanding, which is why it is set here
# instead of chasing a UMASK setting through four different images.
#
# `rwX`, not `rwx`, for the access entry: capital X grants execute on
# directories only, so files do not come out spuriously executable.
#
# uid 1000 gets the same entries back: a folder made in the Files app is uid
# 33's in mode 0755, so Paperless could not delete what it imported from it.
#
# A post-start hook (scripts/run-hooks.sh), because no container waits for it and
# the walk can take half a minute. Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

# The uid Nextcloud's PHP runs as: www-data in the official image, which is
# Debian's 33. If a future image moves it, Nextcloud keeps read access and the
# Files app starts refusing writes - visible, not silent.
NEXTCLOUD_UID="${NEXTCLOUD_UID:-33}"
# The uid every PUID here and Paperless's USERMAP_UID default to.
SERVICES_UID=1000

# The roots behind the writable files_external mounts. download/ covers the
# books/ and audiobooks/ mounts, which are subdirectories of it.
MEDIA_DIRS="download comics manga paperless/consume"

main() {
    local data_location="" dir="" failed=0
    local acl="d:u:${NEXTCLOUD_UID}:rwx,u:${NEXTCLOUD_UID}:rwX,d:u:${SERVICES_UID}:rwx,u:${SERVICES_UID}:rwX"

    command -v setfacl >/dev/null 2>&1 ||
        die "setfacl not found (install the 'acl' package); Nextcloud can read the libraries but not reorganise them"

    data_location="$(resolve_data_location_path)"

    for dir in $MEDIA_DIRS; do
        [ -d "$data_location/$dir" ] || continue
        # Tried twice: a download that moves during the walk fails the first.
        if wait_for_cmd 2 0 $SUDO setfacl -R -m "$acl" "$data_location/$dir"; then
            log_debug "Uid $NEXTCLOUD_UID can write to $data_location/$dir"
        else
            log_error "could not set ACLs on $data_location/$dir; Nextcloud cannot reorganise all of it"
            failed=1
        fi
    done

    return "$failed"
}

main "$@"
