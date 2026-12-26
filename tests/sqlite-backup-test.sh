#!/bin/sh
# Tests for `scripts/sqlite-backup.sh --put-back`, against a scratch snapshot:
# each database becomes its copy, one without a copy from that night is left and
# named, and nothing is created for a service the snapshot lacks.
# tests/backup-restore.py makes the copies, on CI's stack. Run with `make test`.
set -eu

SCRIPT="$(cd "$(dirname "$0")/../scripts" && pwd)/sqlite-backup.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

TREE="$WORK/a snapshot/userdata"
COPIES="$TREE/sqlite-backups"

put_back() { sh "$SCRIPT" --put-back "$WORK/a snapshot" 2>&1; }

mkdir -p "$TREE/kavita"
check "a directory without copies is refused" [ "$(put_back >/dev/null && echo passed)" != passed ]

mkdir -p "$COPIES/openclaw/agents" "$TREE/n8n" "$TREE/lidarr" "$TREE/openclaw/agents"
echo live >"$TREE/kavita/kavita.db"
chmod 640 "$TREE/kavita/kavita.db"
echo stale >"$TREE/kavita/kavita.db-wal"
echo stale >"$TREE/kavita/kavita.db-journal"
echo copy >"$COPIES/kavita.db"
echo live >"$TREE/openclaw/agents/one.sqlite"
echo copy >"$COPIES/openclaw/agents/one.sqlite"
echo live >"$TREE/n8n/database.sqlite"
echo copy >"$COPIES/headscale.db"
echo live >"$TREE/lidarr/lidarr.db"
echo copy >"$COPIES/lidarr.db"
touch -d '2020-01-01 00:00:00' "$COPIES/lidarr.db"
said="$(put_back)"

ok "a database becomes its copy" "$(cat "$TREE/kavita/kavita.db")" copy
ok "  in the file that was there" "$(stat -c '%a' "$TREE/kavita/kavita.db")" 640
ok "  without the live one's journals" "$(ls "$TREE/kavita")" kavita.db
ok "one database per agent: each becomes its own" "$(cat "$TREE/openclaw/agents/one.sqlite")" copy
ok "a database without a copy is left" "$(cat "$TREE/n8n/database.sqlite")" live
ok "one whose copy is from an earlier night too" "$(cat "$TREE/lidarr/lidarr.db")" live
contains "  and both are named" "$said" "no copy from that night of: n8n.db lidarr.db"
check "a service the snapshot lacks gets nothing" [ ! -e "$TREE/headscale" ]
contains "it counts them" "$said" "2 database(s)"

finish
