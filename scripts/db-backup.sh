#!/bin/sh
# Dumps one Postgres database, as a pre-snapshot hook of Backrest's s3-backup
# plan: scripts/backrest-pre-start.sh adds one per service in
# config/postgres/init-databases.sh's SERVICES.
# Usage: db-backup.sh <service>
#
# The role and the database carry the service's name. The password is the
# role's own file under ROLE_PASSWORD_DIR for a role in init-databases.sh's
# OWN_PASSWORD_SERVICES, DB_PASSWORD for the others. Per-service env vars, both
# optional:
#   ${SERVICE}_SQL_BACKUP_DIR   — backup directory (default /userdata/<service>/backups)
#   ${SERVICE}_SQL_BACKUP_KEEP  — number of backups to retain (default 7)
#
# Nextcloud is in maintenance mode for the length of its dump, set in its
# config.php and restored after.

set -eu

# Dumps carry full application data (accounts, messages, vault metadata);
# keep them and any directory this script creates out of group/other reach.
umask 077

SERVICE="${1:-}"
if [ -z "$SERVICE" ]; then
    echo "Usage: $0 <service> (e.g., authelia, lldap, nextcloud)" >&2
    exit 1
fi

# $SERVICE lands inside the evals below, both as an env var prefix and as a
# path, so keep it to characters that cannot alter the expansion.
case "$SERVICE" in
    *[!a-z0-9-]* | [0-9-]* | *-)
        echo "Invalid service name '$SERVICE': expected lowercase letters, digits and inner '-'" >&2
        exit 1
        ;;
esac

# '-' must become '_' as well: a hyphen is not valid in a shell name, and the
# evals below would otherwise reparse ${OPEN-WEBUI_SQL_BACKUP_DIR:-...} as
# parameter OPEN with a default word.
SERVICE_UPPER="$(printf '%s' "$SERVICE" | tr '[:lower:]-' '[:upper:]_')"

eval "BACKUP_DIR=\"\${${SERVICE_UPPER}_SQL_BACKUP_DIR:-/userdata/${SERVICE}/backups}\""
eval "KEEP_COUNT=\"\${${SERVICE_UPPER}_SQL_BACKUP_KEEP:-7}\""

# A role in OWN_PASSWORD_SERVICES refuses DB_PASSWORD, the shared one, so a
# missing file of its own (scripts/postgres-pre-start.sh writes it) must stop
# here rather than end in an authentication failure. The list is read through
# the project directory's mount.
DATABASES_FILE=/pi-web-src/config/postgres/init-databases.sh
ROLE_PASSWORD_DIR=/userdata/postgres-roles
if [ ! -r "$DATABASES_FILE" ]; then
    echo "$DATABASES_FILE is not readable: is the project directory mounted?" >&2
    exit 1
fi
own_password_roles="$(sed -n 's/^OWN_PASSWORD_SERVICES="\([^"]*\)".*/\1/p' "$DATABASES_FILE")"
case " $own_password_roles " in
    *" $SERVICE "*)
        if [ ! -s "$ROLE_PASSWORD_DIR/$SERVICE" ]; then
            echo "The $SERVICE role keeps a password of its own, but $ROLE_PASSWORD_DIR/$SERVICE is missing or empty" >&2
            exit 1
        fi
        DB_PASSWORD="$(cat "$ROLE_PASSWORD_DIR/$SERVICE")"
        ;;
esac

if [ -z "${DB_PASSWORD:-}" ]; then
    echo "No password for the $SERVICE role: DB_PASSWORD is not set" >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"

# A failed pg_dump exits under `set -e` leaving its partial *.bak.tmp, which the
# prune below never matches - one per failing night, inside a restic snapshot.
tmp_file=""
restore_maintenance=0
cleanup() {
    [ -z "$tmp_file" ] || rm -f "$tmp_file"
    [ "$restore_maintenance" = "1" ] || return 0
    set_maintenance_state "$original_state" || true
}
trap cleanup EXIT INT TERM

# --- Nextcloud maintenance mode ---
# No config.php and an empty database: Nextcloud was never installed, and failing
# would cancel the whole snapshot. With tables in it, the file is lost, and a
# snapshot without it must not pass for a good one.
CONFIG_FILE=/userdata/nextcloud-config/config.php
if [ "$SERVICE" = "nextcloud" ] && [ ! -f "$CONFIG_FILE" ]; then
    table_count="$(PGPASSWORD="$DB_PASSWORD" psql -h postgres -U nextcloud -d nextcloud -Atc \
        "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")"
    if [ "$table_count" != "0" ]; then
        echo "The nextcloud database has tables, but its config file is missing: $CONFIG_FILE" >&2
        exit 1
    fi
fi

if [ "$SERVICE" = "nextcloud" ] && [ -f "$CONFIG_FILE" ]; then
    current_maintenance_state() {
        state="$(sed -n "s/.*'maintenance' => \(true\|false\).*/\1/p" "$CONFIG_FILE" | head -n1 || true)"
        [ -n "$state" ] || state="false"
        printf '%s' "$state"
    }

    set_maintenance_state() {
        target_state="$1"
        if grep -Eq "'maintenance' => (true|false)" "$CONFIG_FILE"; then
            sed -E -i "s/'maintenance' => (true|false)/'maintenance' => ${target_state}/" "$CONFIG_FILE"
        else
            # sed -i, like above, keeps the owner and mode Nextcloud reads it with.
            sed -i "s/^);[[:space:]]*\$/  'maintenance' => ${target_state},\n&/" "$CONFIG_FILE"
        fi
        echo "Nextcloud maintenance mode set to ${target_state}"
    }

    original_state="$(current_maintenance_state)"
    restore_maintenance=1
    set_maintenance_state true
fi

# --- Dump ---
timestamp="$(date +%Y%m%d_%H%M%S)"
tmp_file="$BACKUP_DIR/${SERVICE}-sqlbkp_${timestamp}.bak.tmp"
out_file="$BACKUP_DIR/${SERVICE}-sqlbkp_${timestamp}.bak"

export PGPASSWORD="$DB_PASSWORD"
pg_dump -h postgres -U "$SERVICE" -d "$SERVICE" -f "$tmp_file"
mv "$tmp_file" "$out_file"
tmp_file=""
unset PGPASSWORD

echo "${SERVICE} PostgreSQL backup created: ${out_file}"

# --- Restore nextcloud maintenance state ---
if [ "$restore_maintenance" = "1" ]; then
    set_maintenance_state "$original_state"
    restore_maintenance=0
fi

# --- Prune ---
case "$KEEP_COUNT" in
    ''|*[!0-9]*) KEEP_COUNT=7 ;;
esac

if [ "$KEEP_COUNT" -gt 0 ]; then
    old_backups="$(ls -1t "$BACKUP_DIR"/${SERVICE}-sqlbkp_*.bak 2>/dev/null | tail -n +$((KEEP_COUNT + 1)) || true)"
    if [ -n "$old_backups" ]; then
        echo "Pruning old ${SERVICE} backups (keeping ${KEEP_COUNT})"
        echo "$old_backups" | xargs -r rm -f
    fi
fi
