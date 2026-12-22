#!/bin/sh
# Tests for scripts/check-secrets.sh (`make check-secrets`, and the last block
# of `make doctor`), scripts/doctor.sh and scripts/headscale-nodes.sh
# (`make headscale-register`, `make headscale-reset`).
#
# Each runs in a throwaway checkout: rotate-secret.sh is a stub answering a
# fixed set of statuses, and docker and sudo are stubs on PATH that record
# their calls - so no container is touched and no secret is read. Run with
# `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

CALLS="$WORK/calls"
export CALLS

mkdir -p "$WORK/bin"

cat >"$WORK/bin/sudo" <<'STUB'
#!/bin/sh
echo "sudo $*" >>"$CALLS"
[ "$1" != "-v" ] || exit "${SUDO_FAILS:-0}"
exec "$@"
STUB

# Answers the two listings headscale-nodes.sh parses, and fails the node
# listing or a node delete when asked to.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
echo "docker $*" >>"$CALLS"
case "$*" in
    *"headscale nodes list -o json")
        [ -z "${FAIL_LIST:-}" ] || exit 1
        echo '[{"id":1},{"id":2}]'
        ;;
    *"headscale preauthkeys list -o json") echo '[{"id":7}]' ;;
    *"nodes delete --identifier 1 --force") [ -z "${FAIL_DELETE:-}" ] ;;
    "compose config --services") printf '%s\n' ${STUB_SERVICES-} ;;
    "compose config --format json --no-env-resolution") printf '%s\n' "${STUB_RENDER-}" ;;
    "compose up -d"*) [ -z "${FAIL_UP:-}" ] ;;
esac
STUB

chmod +x "$WORK/bin/"*
PATH="$WORK/bin:$PATH"
export PATH

APP="$WORK/app"
mkdir -p "$APP/scripts"
cp "$REPO_DIR/scripts/lib.sh" "$REPO_DIR/scripts/check-secrets.sh" \
    "$REPO_DIR/scripts/headscale-nodes.sh" "$REPO_DIR/scripts/doctor.sh" \
    "$REPO_DIR/scripts/run-if-enabled.sh" "$APP/scripts/"

cat >"$APP/scripts/ram-usage.sh" <<'STUB'
#!/bin/sh
echo "ram-usage $*" >>"$CALLS"
STUB

# good is in sync, root needs privileges the caller lacks, drifted has drifted.
cat >"$APP/scripts/rotate-secret.sh" <<'STUB'
#!/bin/sh
case "$1" in
    --list) printf '%s\n' ${STUB_TARGETS-good root drifted} ;;
    good) exit 0 ;;
    root) exit 2 ;;
    *) exit 1 ;;
esac
STUB

printf 'EMAIL=ops@example.test\n' >"$APP/.env"

# Sets $out, $rc and $calls.
run() {
    : >"$CALLS"
    rc=0
    out="$(env -u PROJECT_DIR -u ENV_FILE -u EMAIL "$@" 2>&1)" || rc=$?
    calls="$(cat "$CALLS")"
}

# --- check-secrets --------------------------------------------------------------

run sh "$APP/scripts/check-secrets.sh"
ok "a drifted secret fails the check" "$rc" 1
ok "every target is reported" "$out" "$(cat <<'EOF'
  ✔ good
  · root (not verifiable here)
  ✘ drifted - run: make rotate-secret TARGET=drifted
EOF
)"
if [ "$(id -u)" != "0" ]; then
    contains "  each through sudo" "$calls" "sudo /bin/sh $APP/scripts/rotate-secret.sh good --check"

    run env SUDO_FAILS=1 sh "$APP/scripts/check-secrets.sh"
    ok "a sudo that cannot authenticate fails the check" "$rc" 1
    lacks "  without reporting any secret as drifted" "$out" "✘"
fi

run sh "$APP/scripts/check-secrets.sh" --without-sudo
contains "--without-sudo says what sudo would verify" "$out" "· root (not verifiable without sudo)"
lacks "  and never calls it" "$calls" "sudo"

run env STUB_TARGETS="good root" sh "$APP/scripts/check-secrets.sh"
ok "no drift passes the check" "$rc" 0

run env STUB_TARGETS="" sh "$APP/scripts/check-secrets.sh"
[ "$rc" -ne 0 ] && failed=yes || failed=no
ok "an empty target list is an error, not a pass" "$failed" yes

run sh "$APP/scripts/check-secrets.sh" --bogus
[ "$rc" -ne 0 ] && failed=yes || failed=no
ok "an unknown argument is refused" "$failed" yes

# --- headscale-register ----------------------------------------------------------

run sh "$APP/scripts/headscale-nodes.sh" register ""
ok "a missing key is refused" "$rc" 1
contains "  by name" "$out" "Key missing"
ok "  before docker is called" "$calls" ""

run sh "$APP/scripts/headscale-nodes.sh" register abc123
ok "a key registers the node under EMAIL" "$calls" \
    "docker compose run --rm headscale nodes register --key abc123 --user ops@example.test"

run env EMAIL=other@example.test sh "$APP/scripts/headscale-nodes.sh" register abc123
contains "an exported EMAIL wins over .env" "$calls" "--user other@example.test"

# --- headscale-reset --------------------------------------------------------------

# Usage: reset <answer> [FAIL_DELETE=1|FAIL_LIST=1]
reset() {
    : >"$CALLS"
    rc=0
    out="$(printf '%s\n' "$1" | env -u PROJECT_DIR -u ENV_FILE ${2:-} \
        sh "$APP/scripts/headscale-nodes.sh" reset 2>&1)" || rc=$?
    calls="$(cat "$CALLS")"
}

reset no
ok "anything but yes aborts the reset" "$rc" 1
ok "  before docker is called" "$calls" ""

reset yes
ok "yes resets" "$rc" 0
contains "  every node is deleted" "$calls" "nodes delete --identifier 2 --force"
contains "  every preauth key expired" "$calls" "preauthkeys expire --id 7 --force"
contains "  and headscale restarted" "$calls" "docker compose restart headscale"

reset yes FAIL_DELETE=1
contains "a node that will not delete is named" "$out" "node 1 was not deleted"
contains "  and the reset carries on" "$calls" "preauthkeys expire --id 7 --force"
ok "  but does not report success" "$rc" 1

reset yes FAIL_LIST=1
contains "a listing that fails is named" "$out" "could not list the nodes"
lacks "  not reported as a completed reset" "$out" "reset complete"
ok "  and fails the command" "$rc" 1

run sh "$APP/scripts/headscale-nodes.sh" bogus
[ "$rc" -ne 0 ] && failed=yes || failed=no
ok "an unknown subcommand is refused" "$failed" yes

# --- doctor -----------------------------------------------------------------------

run COMPOSE_PROFILES=system-tools sh "$APP/scripts/doctor.sh"
contains "doctor asks system-tools for the anomalies" "$calls" "docker compose exec -T system-tools"
lacks "  and reports no skip" "$out" "skipped"

run COMPOSE_PROFILES=kavita sh "$APP/scripts/doctor.sh"
contains "a disabled system-tools skips the diagnostic" "$out" "skipped: system-tools is disabled"
lacks "  without calling into it" "$calls" "system-tools"
contains "  and the memory ceilings still follow" "$calls" "ram-usage report"
ok "  without failing doctor" "$rc" 0

# --- rotate-secret ----------------------------------------------------------------

ROT="$WORK/rot"
mkdir -p "$ROT/scripts" "$ROT/config/ntfy"
cp "$REPO_DIR/scripts/lib.sh" "$REPO_DIR/scripts/rotate-secret.sh" "$ROT/scripts/"
printf 'ADMIN_USER=admin\n' >"$ROT/.env"

run sh "$ROT/scripts/rotate-secret.sh" --list
targets="$out"
ok "--list names the targets usage describes" "$(printf '%s\n' "$targets" | tr '\n' ' ')" \
    "backrest-auth restic-s3 restic-usb s3-keys beszel-token n8n-runner vaultwarden ntfy qbittorrent redis-auth postgres-roles "
for target in $targets; do
    fn="$(printf '%s' "$target" | tr '-' '_')"
    contains "$target has a check" "$(cat "$ROT/scripts/rotate-secret.sh")" "
check_$fn() {"
    contains "  and a rotation" "$(cat "$ROT/scripts/rotate-secret.sh")" "
rotate_$fn() {"
done

run sh "$ROT/scripts/rotate-secret.sh" bogus --check
ok "an unknown target is refused" "$rc" 1
contains "  by name" "$out" "unknown target 'bogus'"

# The real NTFY_PUBLISHERS table, behind a hook that records the file it was
# handed and renders a new credential instead of running.
{
    printf '#!/bin/sh\nnf="$(dirname "$0")/../config/ntfy/ntfy.env"\n'
    printf 'cp "$nf" "$nf.seen"\nprintf "NTFY_BACKREST_PASSWORD=new\\n" >"$nf"\nexit 0\n'
    cat "$REPO_DIR/scripts/ntfy-pre-start.sh"
} >"$ROT/scripts/ntfy-pre-start.sh"
# The pre-start phase stands for shelfmark-pre-start.sh, which copies its token
# into an env file of its own.
cat >"$ROT/scripts/run-hooks.sh" <<'STUB'
#!/bin/sh
echo "run-hooks $*" >>"$CALLS"
[ "$1" != pre-start ] || printf 'TOKEN=new\n' >"$(dirname "$0")/../config/shelfmark/shelfmark.env"
STUB
mkdir -p "$ROT/config/shelfmark" "$ROT/config/authelia"
printf 'NTFY_BACKREST_PASSWORD=old\nNTFY_BACKREST_HASH=h\nUPTIME_KUMA_ADMIN_PASSWORD=kept\n' \
    >"$ROT/config/ntfy/ntfy.env"
printf 'TOKEN=old\n' >"$ROT/config/shelfmark/shelfmark.env"
printf 'KEY=same\n' >"$ROT/config/authelia/authelia.env"
# The services loading an env file, as the compose render lists them.
STUB_RENDER="$(jq -nc --arg root "$ROT/config" '{services: {
    ntfy: {env_file: [{path: "\($root)/ntfy/ntfy.env"}]},
    backrest: {env_file: [{path: "\($root)/ntfy/ntfy.env"}]},
    "uptime-kuma": {env_file: [{path: "\($root)/ntfy/ntfy.env"}]},
    shelfmark: {env_file: [{path: "\($root)/shelfmark/shelfmark.env"}]},
    authelia: {env_file: [{path: "\($root)/authelia/authelia.env"}]},
    dockhand: {}}}')"
export STUB_RENDER
hooks="$(sed -n "/^NTFY_PUBLISHERS='/,/^'/p" "$REPO_DIR/scripts/ntfy-pre-start.sh" |
    awk -F'|' 'NF == 4 && $3 != "" { gsub(",", " ", $3); printf "%s%s", sep, $3; sep = " " }')"
entries="$(sed -n "/^PRE_START_HOOKS='/,/^'/p; /^POST_START_HOOKS='/,/^'/p" \
    "$REPO_DIR/scripts/run-hooks.sh" | sed 's/.*://')"
for hook in $hooks; do
    ok "the ntfy table's $hook is a run-hooks.sh entry" \
        "$(printf '%s\n' "$entries" | grep -cx -- "$hook")" 1
done

run env FAIL_UP=1 STUB_SERVICES="ntfy backrest dockhand shelfmark" sh "$ROT/scripts/rotate-secret.sh" ntfy --yes
ok "an ntfy rotation that cannot recreate fails" "$rc" 1
ok "  and puts the old credentials back" "$(cat "$ROT/config/ntfy/ntfy.env")" \
    "$(printf 'NTFY_BACKREST_PASSWORD=old\nNTFY_BACKREST_HASH=h\nUPTIME_KUMA_ADMIN_PASSWORD=kept')"
ok "  the publisher's own copy too" "$(cat "$ROT/config/shelfmark/shelfmark.env")" "TOKEN=old"
find "$ROT" -name '*.rotate-secret.bak' -delete

run env STUB_SERVICES="ntfy backrest dockhand shelfmark authelia" sh "$ROT/scripts/rotate-secret.sh" ntfy --yes
ok "an ntfy rotation succeeds" "$rc" 0
ok "  hands the hook a file without the publisher credentials" \
    "$(cat "$ROT/config/ntfy/ntfy.env.seen")" "UPTIME_KUMA_ADMIN_PASSWORD=kept"
contains "  re-runs the pre-start hooks that hand a credential over" "$calls" \
    "run-hooks pre-start blocking --only $hooks"
ok "  recreates the enabled services whose env file changed, nothing else, pulling nothing" \
    "$(grep 'compose up' "$CALLS")" "docker compose up -d --no-deps --pull=never ntfy backrest shelfmark"
contains "  then re-runs the post-start ones" "$calls" \
    "run-hooks post-start keep-going --only $hooks"
ok "  and keeps no backup of the old credentials" \
    "$(find "$ROT" -name '*.rotate-secret.bak' | wc -l | tr -d ' ')" 0

finish
