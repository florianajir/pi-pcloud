#!/bin/sh
# Tests for scripts/backrest-env-snapshot.sh, against a scratch project: .env and
# compose.override.yaml are copied as they are now, readable by their owner
# alone, an override the host dropped leaves the copies, and a missing .env fails
# the run without touching the last copy. Run with `make test`.
set -eu

SCRIPT="$(cd "$(dirname "$0")/../scripts" && pwd)/backrest-env-snapshot.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

PROJECT="$WORK/project"
COPIES="$WORK/copies"
mkdir -p "$PROJECT"

snapshot() {
    ENV_SNAPSHOT_SRC_DIR="$PROJECT" ENV_SNAPSHOT_DIR="$COPIES" sh "$SCRIPT" >"$WORK/log" 2>&1
}

same() { cmp -s "$PROJECT/$1" "$COPIES/$1"; }

copies() { find "$COPIES" -type f -exec basename {} \; | LC_ALL=C sort | tr '\n' ' '; }

printf 'KEY=%s\n' "$AWKWARD" >"$PROJECT/.env"
check "a project without an override is copied" snapshot
ok "  .env alone" "$(copies)" ".env "
check "  as it is" same .env

printf 'services: {}\n' >"$PROJECT/compose.override.yaml"
printf 'KEY=changed\n' >"$PROJECT/.env"
check "a project with an override is copied" snapshot
ok "  both files, and no temporary one" "$(copies)" ".env compose.override.yaml "
check "  .env as it is now" same .env
check "  the override as it is" same compose.override.yaml
ok "  readable by their owner alone" "$(stat -c '%a' "$COPIES/.env" "$COPIES/compose.override.yaml" | sort -u)" 600

rm "$PROJECT/compose.override.yaml"
check "a project whose override is gone is copied" snapshot
ok "  without it" "$(copies)" ".env "

rm "$PROJECT/.env"
ok "a missing .env fails the run" "$(snapshot && echo passed || echo failed)" failed
ok "  and leaves the last copy" "$(cat "$COPIES/.env")" "KEY=changed"

finish
