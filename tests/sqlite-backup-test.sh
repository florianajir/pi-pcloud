#!/bin/sh
# Tests for scripts/sqlite-backup.sh on scratch trees. `--put-back` makes each
# database its copy, leaves and names one without, and creates nothing for a
# service the snapshot lacks. A copy that fails leaves none behind, and Pi-hole's
# dump replaces the tables it finds. tests/backup-restore.py runs both ways on
# CI's stack, with real databases. Run with `make test`.
set -eu

SCRIPT="$(cd "$(dirname "$0")/../scripts" && pwd)/sqlite-backup.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

TREE="$WORK/a snapshot/userdata"
COPIES="$TREE/sqlite-backups"

put_back() { sh "$SCRIPT" --put-back "$WORK/a snapshot" 2>&1; }

mkdir -p "$TREE/kavita" "$TREE/n8n"
ok "a directory without copies is refused" "$(put_back >/dev/null && echo passed || echo failed)" failed

mkdir "$COPIES"
echo live >"$TREE/kavita/kavita.db"
chmod 640 "$TREE/kavita/kavita.db"
echo stale >"$TREE/kavita/kavita.db-wal"
echo stale >"$TREE/kavita/kavita.db-journal"
echo copy >"$COPIES/kavita.db"
echo live >"$TREE/n8n/database.sqlite"
echo copy >"$COPIES/headscale.db"
said="$(put_back)"

ok "a database becomes its copy" "$(cat "$TREE/kavita/kavita.db")" copy
ok "  in the file that was there" "$(stat -c '%a' "$TREE/kavita/kavita.db")" 640
ok "  without the live one's journals" "$(ls "$TREE/kavita")" kavita.db
ok "a database without a copy is left" "$(cat "$TREE/n8n/database.sqlite")" live
contains "  and named, alone" "$said" "no copy from that night of: n8n.db ("
check "a service the snapshot lacks gets nothing" [ ! -e "$TREE/headscale" ]
contains "it counts them" "$said" "1 database(s)"

mkdir -p "$TREE/openclaw/agents" "$COPIES/openclaw/agents"
echo live >"$TREE/openclaw/agents/one.sqlite"
echo copy >"$COPIES/openclaw/agents/one.sqlite"
put_back >/dev/null
ok "one database per agent: each becomes its own" "$(cat "$TREE/openclaw/agents/one.sqlite")" copy

# --- The backup, with a sqlite3 that copies nothing and dumps one table ---
mkdir -p "$WORK/bin" "$WORK/live/kavita" "$WORK/copies"
cat >"$WORK/bin/sqlite3" <<'EOF'
#!/bin/sh
case "$2" in
    .dump*) printf '%s\n' 'BEGIN TRANSACTION;' 'CREATE TABLE IF NOT EXISTS "group"' '(id INTEGER);' 'COMMIT;' ;;
    *) exit 1 ;;
esac
EOF
chmod +x "$WORK/bin/sqlite3"
sed "s#:/userdata/#:$WORK/live/#" "$SCRIPT" >"$WORK/sqlite-backup.sh"
echo live >"$WORK/live/kavita/kavita.db"
echo live >"$WORK/live/gravity.db"
echo old >"$WORK/copies/kavita.db"
said="$(PATH="$WORK/bin:$PATH" SQLITE_BACKUP_DIR="$WORK/copies" GRAVITY_DB="$WORK/live/gravity.db" \
    sh "$WORK/sqlite-backup.sh" 2>&1 || echo "exit $?")"

ok "a copy that fails leaves none, the last one included" "$(ls -A "$WORK/copies")" pihole-gravity-config.sql
contains "  and is named" "$said" "could not back up: kavita.db"
contains "  in a run that fails" "$said" "exit 1"
ok "Pi-hole's dump drops each table before it makes it" "$(cat "$WORK/copies/pihole-gravity-config.sql")" \
    'BEGIN TRANSACTION;
DROP TABLE IF EXISTS "group";
CREATE TABLE IF NOT EXISTS "group"
(id INTEGER);
COMMIT;'

finish
