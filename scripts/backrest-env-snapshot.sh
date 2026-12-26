#!/bin/sh
# Copy the live .env, and compose.override.yaml when there is one, into the
# backed-up tree, as a Backrest CONDITION_SNAPSHOT_START hook. config/ is
# mounted beside the copies (compose/compose-monitoring.yaml).
#
# Why a copy and not a bind mount of ./.env: a single-FILE bind mount pins the
# inode. lib.sh's set_env_value, the one writer in this repo, renames a copy
# over .env rather than rewriting it, and most editors do the same. Neither
# recreates backrest, so the container would keep the pre-edit inode and every
# later snapshot would silently ship a stale .env. Reading it by name out of a
# read-only mount of the project directory picks up whatever is there now.
#
# It also removes a sharp edge: with ./.env bind-mounted as a file, a
# `docker compose up` run when .env is missing makes Docker create ./.env as a
# DIRECTORY, which then breaks every get_env_value in scripts/lib.sh.
#
# Two plans consume this copy: s3-backup, whose repository cannot be opened
# without BACKREST_S3_REPO_PASSWORD (a value inside the very file it stores),
# and usb-env, a local repository on the data disk that keeps its own password
# beside it precisely so this file can be recovered without the other one. See
# docs/BACKUP.md.

set -eu

# .env holds every secret in the stack.
umask 077

SRC_DIR="${ENV_SNAPSHOT_SRC_DIR:-/pi-web-src}"
DEST_DIR="${ENV_SNAPSHOT_DIR:-/userdata/pi-web-env}"
OVERRIDE=compose.override.yaml

# Write via a temp file in the same directory so a snapshot that starts
# mid-copy never sees a truncated file. One name for both files: it is the one
# the usb-env plan excludes.
copy() {
    tmp="$DEST_DIR/.env.tmp"
    if cat "$SRC_DIR/$1" > "$tmp"; then
        chmod 600 "$tmp"
        mv "$tmp" "$DEST_DIR/$1"
        echo "Copied $1 into the backup set ($DEST_DIR/$1)"
    else
        rm -f "$tmp"
        echo "ERROR: failed to copy $SRC_DIR/$1 to $DEST_DIR/$1" >&2
        exit 1
    fi
}

if [ ! -f "$SRC_DIR/.env" ]; then
    echo "WARNING: $SRC_DIR/.env not found; leaving the previous .env copy in place" >&2
    exit 1
fi

mkdir -p "$DEST_DIR"
copy .env

# A copy kept after the host dropped the file would come back with a restore.
if [ -f "$SRC_DIR/$OVERRIDE" ]; then
    copy "$OVERRIDE"
else
    rm -f "$DEST_DIR/$OVERRIDE"
fi
