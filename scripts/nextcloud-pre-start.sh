#!/bin/sh
# Pre-start: let Nextcloud organise the media libraries it mounts, not just
# share them.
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
# A pre-start hook (scripts/stack-up.sh). Idempotent. A tree is walked only
# while its root lacks the entries: a recursive setfacl bumps the ctime of every
# file under it, and the nightly backup then reads the whole library again.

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

MEDIA_ACL="d:u:${NEXTCLOUD_UID}:rwx,u:${NEXTCLOUD_UID}:rwX,d:u:${SERVICES_UID}:rwx,u:${SERVICES_UID}:rwX"

# Whether <dir> itself carries the entries, as getfacl prints them on a
# directory.
acl_in_place() {
    getfacl -n -p "$1" 2>/dev/null | awk \
        -v want="user:$NEXTCLOUD_UID:rwx user:$SERVICES_UID:rwx default:user:$NEXTCLOUD_UID:rwx default:user:$SERVICES_UID:rwx" '
        { have[$1] = 1 }
        END { n = split(want, w, " "); for (i = 1; i <= n; i++) if (!(w[i] in have)) exit 1 }'
}

# The contents first and <dir> last, so a walk that fails part-way leaves <dir>
# without its entries and the next start walks it again. Symlinks are skipped,
# as setfacl -R skips them below its arguments: followed, one could carry the
# ACL out of the tree.
grant_write_access() {
    find -H "$1" -mindepth 1 -maxdepth 1 ! -type l -exec setfacl -R -m "$MEDIA_ACL" {} + &&
        setfacl -m "$MEDIA_ACL" "$1"
}

main() {
    local data_location="" dir=""

    if ! command -v setfacl >/dev/null 2>&1; then
        log_warn "setfacl not found (install the 'acl' package); Nextcloud will be able to read the libraries but not reorganise them"
        return 0
    fi

    data_location="$(resolve_data_location_path)"

    for dir in $MEDIA_DIRS; do
        [ -d "$data_location/$dir" ] || continue
        if acl_in_place "$data_location/$dir"; then
            log_debug "uid $NEXTCLOUD_UID can already write to $data_location/$dir"
        elif grant_write_access "$data_location/$dir" 2>/dev/null; then
            log "Granted uid $NEXTCLOUD_UID write access to $data_location/$dir for Nextcloud"
        else
            # Not fatal: a filesystem without ACL support, or a non-root run
            # over files this user does not own, leaves the tree readable.
            log_warn "could not set ACLs on $data_location/$dir; Nextcloud will not be able to reorganise it"
        fi
    done
}

main "$@"
