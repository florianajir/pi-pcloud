#!/bin/sh
# Tests for scripts/shelfmark-pre-start.sh: a missing ntfy token fails it, once
# the rest of Shelfmark's environment is rendered; a route that cannot be built
# fails it too. Runs in a scratch project where neither Prowlarr nor qBittorrent
# is enabled. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/config/ntfy"
cp "$REPO_DIR/scripts/shelfmark-pre-start.sh" "$REPO_DIR/scripts/lib.sh" "$REPO_DIR/scripts/run-if-enabled.sh" \
    "$WORK/scripts/"
printf 'SMTP_HOST=smtp.example\n' >"$WORK/settings"
ENV_FILE="$WORK/settings"
export ENV_FILE
RENDER="$WORK/config/shelfmark/shelfmark.env"

# Usage: render <ntfy.env's content>
render() {
    printf "$1" >"$WORK/config/ntfy/ntfy.env"
    rc=0
    sh "$WORK/scripts/shelfmark-pre-start.sh" 2>"$WORK/log" || rc=$?
    rendered="$(cat "$RENDER")"
}

render 'NTFY_SHELFMARK_TOKEN=tk_1\nNTFY_SHELFMARK_TOPIC=downloads\n'
ok "a complete ntfy.env succeeds" "$rc" 0
contains "  and gives Shelfmark its route" "$rendered" "ntfy://tk_1@ntfy/downloads?"

render 'NTFY_SHELFMARK_TOPIC=downloads\n'
ok "a missing ntfy token fails the hook" "$rc" 1
contains "  which the log names" "$(cat "$WORK/log")" "ERROR: NTFY_SHELFMARK_TOKEN not found"
lacks "  the route is left out" "$rendered" "ADMIN_NOTIFICATION_ROUTES"
contains "  and the rest is rendered" "$rendered" "EMAIL_SMTP_HOST=smtp.example"

mkdir "$WORK/bin"
printf '#!/bin/sh\nexit 1\n' >"$WORK/bin/jq"
chmod +x "$WORK/bin/jq"
PATH="$WORK/bin:$PATH"
render 'NTFY_SHELFMARK_TOKEN=tk_1\nNTFY_SHELFMARK_TOPIC=downloads\n'
ok "a route that cannot be built fails the hook" "$rc" 1
contains "  which the log names" "$(cat "$WORK/log")" "ERROR: Failed to render"

finish
