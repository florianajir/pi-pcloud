#!/bin/sh
# Tests for the database dump hooks scripts/backrest-pre-start.sh keeps in the
# s3-backup plan, one per service in init-databases.sh's SERVICES. The config is
# rendered from the template in a scratch project, never read from the live
# install: a fresh render gets every hook, an unchanged config is left in place,
# an operator's edits survive, a deleted hook comes back, and a service added
# later gets its hook and nothing else changes. A stub `docker` answers `ps` and records the restart.
# Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/bin" "$WORK/compose" "$WORK/config/backrest" "$WORK/config/postgres"
cp "$REPO_DIR/scripts/backrest-pre-start.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
cp "$REPO_DIR/compose/compose-monitoring.yaml" "$WORK/compose/"
cp "$REPO_DIR/config/backrest/config.json.template" "$WORK/config/backrest/"
cp "$REPO_DIR/config/postgres/init-databases.sh" "$WORK/config/postgres/"
CONFIG="$WORK/config/backrest/config.json"

cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    "ps --format {{.Names}}") printf '%s\n' ${RUNNING-} ;;
    *) printf '%s\n' "$*" >>"$WORK/calls" ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

printf 'DATA_LOCATION=%s/data\nHOST_NAME=pi.example\nBACKREST_LOCAL_REPO_PASSWORD=l%s\n' "$WORK" "$AWKWARD" >"$WORK/settings"
ENV_FILE="$WORK/settings"
BACKREST_S3_URI="s3:s3.example/bucket/restic"
BACKREST_S3_REPO_PASSWORD="$(printf '%s\nsecond line' "$AWKWARD")"
S3_ACCESS_KEY_ID="i$AWKWARD"
S3_SECRET_ACCESS_KEY="k$AWKWARD"
# shellcheck disable=SC2090 # the quotes are part of the value
export ENV_FILE BACKREST_S3_URI BACKREST_S3_REPO_PASSWORD S3_ACCESS_KEY_ID S3_SECRET_ACCESS_KEY

# TMPDIR is nowhere: config.json holds the repositories' passwords, and is
# prepared beside itself, where the rename that ends the write is atomic.
run_hook() {
    : >"$WORK/calls"
    TMPDIR="$WORK/nowhere" sh "$WORK/scripts/backrest-pre-start.sh" >"$WORK/log" 2>&1 ||
        { cat "$WORK/log"; return 1; }
}

s3_hooks() {
    jq -r '.plans[] | select(.id == "s3-backup") | .hooks[]
        | "\(.onError) \(.actionCommand.command)"' "$CONFIG"
}

dump_hooks() {
    s3_hooks | grep ' /bin/sh /hooks/db-backup.sh ' | sort
}

inode() { stat -c '%i' "$CONFIG"; }

# One hook per database in SERVICES, failing the snapshot for those in
# FATAL_DUMPS, both read out of the scripts that declare them.
list_of() {
    sed -n "s/^$1=\"\([^\"]*\)\".*/\1/p" "$2"
}
EXPECTED_DUMPS="$(
    fatal=" $(list_of FATAL_DUMPS "$WORK/scripts/backrest-pre-start.sh") "
    for db in $(list_of SERVICES "$WORK/config/postgres/init-databases.sh"); do
        case "$fatal" in *" $db "*) policy=ON_ERROR_FATAL ;; *) policy=ON_ERROR_IGNORE ;; esac
        printf '%s /bin/sh /hooks/db-backup.sh %s\n' "$policy" "$db"
    done | sort
)"

# --- A fresh install renders the template, then adds every dump hook ---
run_hook
ok "a fresh render names the instance" "$(jq -r .instance "$CONFIG")" pi.example
ok "a fresh render dumps every Postgres database" "$(dump_hooks)" "$EXPECTED_DUMPS"
ok "  after the template's own start hooks" "$(s3_hooks | sed -n 3p)" \
    "ON_ERROR_IGNORE /bin/sh /hooks/sqlite-backup.sh"
contains "  and before the error notification" "$(s3_hooks | tail -n1)" "backrest-post-hook.sh errors"
ok "  in a file only its owner reads" "$(stat -c '%a' "$CONFIG")" 600
repo() {
    jq -r --arg id "$1" '.repos[] | select(.id == $id) | .password, (.env[] | select(test("_KEY(_ID)?=")))' "$CONFIG"
}
ok "  with the off-site repository's password and keys as given" "$(repo s3)" \
    "$(printf '%s\nAWS_ACCESS_KEY_ID=%s\nAWS_SECRET_ACCESS_KEY=%s' "$BACKREST_S3_REPO_PASSWORD" "$S3_ACCESS_KEY_ID" "$S3_SECRET_ACCESS_KEY")"
ok "  and the local one's" "$(repo usb)" "l$AWKWARD"
ok "  without restarting a Backrest that is not running" "$(cat "$WORK/calls")" ""

# --- An unchanged config is left exactly as it is ---
before="$(inode)"
cp "$CONFIG" "$WORK/before.json"
RUNNING=pi-backrest run_hook
ok "an unchanged config is not rewritten" "$(inode)" "$before"
ok "  byte for byte" "$(cmp -s "$CONFIG" "$WORK/before.json" && echo same)" same
ok "  and Backrest is not restarted" "$(cat "$WORK/calls")" ""

# --- Edits made in Backrest's UI survive ---
jq '(.plans[] | select(.id == "s3-backup")) |= (
        .retention.policyTimeBucketed.daily = 3
        | .hooks |= map(if .actionCommand.command == "/bin/sh /hooks/db-backup.sh nextcloud"
                        then .onError = "ON_ERROR_IGNORE"
                        elif .actionCommand.command == "/bin/sh /hooks/db-backup.sh paperless"
                        then .actionCommand.command = "sh  /hooks/db-backup.sh paperless --verbose"
                        else . end)
        | .hooks = [{conditions: ["CONDITION_SNAPSHOT_END"], onError: "ON_ERROR_IGNORE",
                     actionCommand: {command: "/bin/sh /hooks/db-backup.sh retired"}}] + .hooks)
    | .auth.disabled = false' "$CONFIG" >"$WORK/edited.json"
cp "$WORK/edited.json" "$CONFIG"
before="$(inode)"
RUNNING=pi-backrest run_hook
ok "an operator's edits are kept: policy, spelling, a retired database's dump" "$(inode)" "$before"
ok "  untouched" "$(cmp -s "$CONFIG" "$WORK/edited.json" && echo same)" same
ok "  and Backrest is not restarted" "$(cat "$WORK/calls")" ""

# --- A restored config names a local repository that a new data disk lacks ---
usb_state() { jq -c '.repos[] | select(.id == "usb") | [.guid, .autoInitialize]' "$CONFIG"; }
jq '(.repos[] | select(.id == "usb")) |= (.guid = "lost" | .autoInitialize = false)' \
    "$WORK/edited.json" >"$CONFIG"
mkdir "$WORK/data/backrest/repos/env"
run_hook
ok "a local repository that is there keeps its guid" "$(usb_state)" '["lost",false]'
rmdir "$WORK/data/backrest/repos/env"
run_hook
ok "  and one that is gone is left for Backrest to initialize" "$(usb_state)" '[null,true]'
cp "$WORK/edited.json" "$CONFIG"

# --- A deleted dump hook comes back on the next start ---
jq '(.plans[] | select(.id == "s3-backup") | .hooks) |=
        map(select(.actionCommand.command != "/bin/sh /hooks/db-backup.sh vaultwarden"))' \
    "$WORK/edited.json" >"$CONFIG"
RUNNING=pi-backrest run_hook
ok "a deleted dump hook is added back" "$(dump_hooks | grep vaultwarden)" \
    "ON_ERROR_FATAL /bin/sh /hooks/db-backup.sh vaultwarden"
ok "  and Backrest restarts to load it" "$(cat "$WORK/calls")" "compose restart backrest"
cp "$WORK/edited.json" "$CONFIG"

# --- A service added to SERVICES later gets its hook, and only that ---
sed -i 's/^SERVICES="\([^"]*\)"/SERVICES="\1 newdb"/' "$WORK/config/postgres/init-databases.sh"
RUNNING=pi-backrest run_hook
ok "a new Postgres database gets its dump hook" \
    "$(dump_hooks | grep newdb)" "ON_ERROR_IGNORE /bin/sh /hooks/db-backup.sh newdb"
contains "  before the error notification" "$(s3_hooks | tail -n1)" "backrest-post-hook.sh errors"
ok "  and nothing else in the config changes" \
    "$(jq -c 'del(.plans[].hooks[]? | select(.actionCommand.command == "/bin/sh /hooks/db-backup.sh newdb"))' "$CONFIG")" \
    "$(jq -c . "$WORK/edited.json")"
ok "  Backrest restarts to load it" "$(cat "$WORK/calls")" "compose restart backrest"
contains "  and says so" "$(cat "$WORK/log")" "Added the db-backup.sh hooks of newdb"

# --- A config jq cannot read is left as it is ---
printf '{"instance": "pi' >"$CONFIG"
rc=0
run_hook >/dev/null || rc=$?
ok "a damaged config fails the hook, and stays" "$rc $(cat "$CONFIG")" '1 {"instance": "pi'
ok "no temporary copy is left behind" "$(find "$WORK/config/backrest" -name 'config.json.??????')" ""

# --- Without the off-site repo there is no plan to add them to ---
rm -rf "$CONFIG" "$WORK/data"
BACKREST_S3_URI="" run_hook
ok "no s3-backup plan, no dump hook" "$(jq '[.plans[].id]' "$CONFIG" | jq -c .)" '["usb-env"]'

finish
