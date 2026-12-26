#!/bin/sh
# Consistent point-in-time copies of the stack's live SQLite databases.
#
# With `--put-back <directory>`, the reverse, for a snapshot restored in that
# directory: each copy replaces the database restic read live (docs/BACKUP.md).
#
# Runs as a Backrest CONDITION_SNAPSHOT_START hook, the SQLite counterpart of
# db-backup.sh. Without it, restic copies kavita.db and its -wal at different
# instants while the service is mid-write, so the restored pair can disagree.
# `sqlite3 .backup` takes a proper read transaction instead: the copy it writes
# is a single consistent state with the WAL already applied.
#
# The sources stay mounted read-only. That works because the owning service
# holds the database open, so the -shm index already exists and SQLite can map
# it read-only. A WAL-mode database with no -shm (checkpointed and closed, like
# beszel's auxiliary.db) cannot be opened read-only at all, because SQLite would
# have to create the -shm; see the immutable=1 fallback below. Anything that
# still fails is logged and skipped, and restic ships the raw files as before.
#
# Most of these are small and dedupe well between snapshots. The exception is
# aiostreams' db.sqlite, ~38 MB because AIOStreams keeps its stream cache in the
# database rather than beside it - so its copy is the one line item here that
# actually costs something in the bucket.
# Deliberately NOT listed:
#   - lldap, open-webui, nextcloud, immich, vaultwarden, authelia - on Postgres
#     in this stack; db-backup.sh already dumps them. Their leftover .db files
#     are stale stubs and restoring one would be actively misleading.
#   - kavita/cache.db, prowlarr/logs.db, pihole-FTL.db - caches and logs the
#     service rebuilds by itself.
#   - pihole/gravity.db - 99.99% regenerable (670k downloaded block domains
#     against ~67 rows of actual configuration), so it gets a config-only SQL
#     dump instead; see GRAVITY_TABLES below.

set -eu

# The copies carry account tables and API keys; keep them out of group/other
# reach, like db-backup.sh's dumps.
umask 077

DEST="${SQLITE_BACKUP_DIR:-/userdata/sqlite-backups}"

# <name>:<source path>. The name is the output basename, so it must be unique. A
# path ending in / is for a service with one database per something: every
# *.sqlite under it is copied to <name>/, at the path it has there.
DATABASES='
kavita:/userdata/kavita/kavita.db
n8n:/userdata/n8n/database.sqlite
ntfy-user:/userdata/ntfy/user.db
headscale:/userdata/headscale/db.sqlite
headplane:/userdata/headplane/hp_persist.db
beszel-data:/userdata/beszel/data.db
beszel-auxiliary:/userdata/beszel/auxiliary.db
uptime-kuma:/userdata/uptime-kuma/kuma.db
prowlarr:/userdata/prowlarr/prowlarr.db
kapowarr:/userdata/kapowarr-db/Kapowarr.db
lidarr:/userdata/lidarr/lidarr.db
shelfmark:/userdata/shelfmark/users.db
audiobookshelf:/userdata/audiobookshelf/absdatabase.sqlite
navidrome:/userdata/navidrome/navidrome.db
agentgateway:/userdata/agentgateway/agentgateway.db
trilium:/userdata/trilium/document.db
yubal:/userdata/yubal/yubal/yubal.db
open-webui-vectors:/userdata/open-webui-data/vector_db/chroma.sqlite3
aiostreams:/userdata/aiostreams/db.sqlite
aiometadata:/userdata/aiometadata/db.sqlite
openclaw:/userdata/openclaw/
'

failed=""
copied=0

# for_each_database <root> <command>: calls it with the path of each listed
# database under the root, and that of its copy in $DEST.
for_each_database() {
    # Word splitting on the lists is the parse. On newlines alone: the root can
    # hold a space.
    local IFS='
'
    # shellcheck disable=SC2086
    for entry in $DATABASES; do
        name="${entry%%:*}"
        path="$1${entry#*:}"
        case "$path" in
            */)
                databases="$(find "$path" -name '*.sqlite')" || failed="$failed $name"
                for database in $databases; do
                    "$2" "$database" "$name/${database#"$path"}"
                done
                ;;
            *) "$2" "$path" "$name.db" ;;
        esac
    done
}

# put_back <database> <path of the copy in $DEST>
put_back() {
    [ -f "$1" ] || return 0
    copy="$root$DEST/$2"
    # A failed run leaves the last good copy in $DEST. More than a day older than
    # the database, it is from another night than the snapshot.
    if [ ! -f "$copy" ] || [ $(($(date -r "$1" +%s) - $(date -r "$copy" +%s))) -gt 86400 ]; then
        failed="$failed $2"
        return 0
    fi
    # Into the file that is there, which keeps its owner, and with the copy's
    # date, for a second run. A journal beside it is of another moment, and would
    # be replayed into the copy.
    cat "$copy" > "$1"
    touch -r "$copy" "$1"
    rm -f "$1-wal" "$1-shm" "$1-journal"
    copied=$((copied + 1))
}

if [ "${1:-}" = --put-back ]; then
    root="${2:?--put-back takes the directory the snapshot is restored in}"
    root="${root%/}"
    [ -d "$root$DEST" ] || { echo "ERROR: no $DEST in $root" >&2; exit 1; }
    for_each_database "$root" put_back
    echo "SQLite copies put back in ${root}: ${copied} database(s)"
    [ -z "$failed" ] || echo "WARNING: no copy from that night of:${failed} (left as the snapshot read it)" >&2
    exit 0
fi

mkdir -p "$DEST"

# copy_database <source> <path of the copy in $DEST>
copy_database() {
    src="$1"
    out="$DEST/$2"

    # A service that is not in COMPOSE_PROFILES has no database. Not an error.
    [ -f "$src" ] || return 0

    mkdir -p "$(dirname "$out")"
    tmp="$(dirname "$out")/.$(basename "$out").tmp"
    rm -f "$tmp"

    # mode=ro so a bug here can never write to the service's live database,
    # and so the open succeeds against the read-only bind mount.
    if sqlite3 "file:$src?mode=ro" ".backup '$tmp'" 2>/dev/null; then
        :
    elif [ ! -e "$src-wal" ] && sqlite3 "file:$src?immutable=1" ".backup '$tmp'" 2>/dev/null; then
        # A WAL-mode database whose -wal is gone has been fully checkpointed,
        # so the main file alone IS the whole database and reading it without
        # locking is consistent. Only ever taken when -wal is absent: with one
        # present, immutable=1 would silently skip every uncommitted frame.
        :
    else
        rm -f "$tmp"
        failed="$failed $2"
        return 0
    fi

    # Rename only after a clean copy: a snapshot that catches the partial write
    # would otherwise replace a good backup with a truncated one.
    mv "$tmp" "$out"
    copied=$((copied + 1))
}

for_each_database "" copy_database

# --- Pi-hole gravity: configuration only ---
#
# gravity.db is 39 MB, but 670k of its rows are the block-list domains `pihole
# -g` re-downloads, and only ~67 are configuration: which lists are subscribed,
# the allow/deny entries, and the group/client assignments. Excluding the file
# and dumping those tables turns 39 MB of daily churn into 8 KB of SQL that
# also happens to be readable when you need to know what was configured.
#
# docs/BACKUP.md, step 7 of the restore, reads it back.
GRAVITY_DB="${GRAVITY_DB:-/userdata/pihole/gravity.db}"
GRAVITY_TABLES="adlist domainlist group client adlist_by_group domainlist_by_group client_by_group"

if [ -f "$GRAVITY_DB" ]; then
    tmp="$DEST/.pihole-gravity-config.sql.tmp"
    rm -f "$tmp"
    # shellcheck disable=SC2086
    if sqlite3 "file:$GRAVITY_DB?mode=ro" ".dump $GRAVITY_TABLES" > "$tmp" 2>/dev/null && [ -s "$tmp" ]; then
        mv "$tmp" "$DEST/pihole-gravity-config.sql"
        copied=$((copied + 1))
    else
        rm -f "$tmp"
        failed="$failed pihole-gravity-config"
    fi
fi

echo "SQLite backups written to ${DEST}: ${copied} database(s)"

if [ -n "$failed" ]; then
    echo "WARNING: could not back up:${failed} (raw files are still in the snapshot)" >&2
    exit 1
fi
