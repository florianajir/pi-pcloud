#!/bin/sh
# Tests for scripts/check-secrets.sh (`make check-secrets`, and the last block
# of `make doctor`), scripts/doctor.sh, scripts/headscale-nodes.sh
# (`make headscale-register`, `make headscale-reset`) and
# scripts/pg-major-upgrade.sh (`make pg-upgrade`).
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

# Answers the two listings headscale-nodes.sh parses, and fails the call a
# FAIL_ variable names. The Pi's node is listed once headscale-init.sh has run
# ENROLLED_AFTER times.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
echo "docker $*" >>"$CALLS"
case "$*" in
    *"headscale nodes list -o json")
        [ -z "${FAIL_LIST:-}" ] || exit 1
        runs="$(grep -c '^headscale-init$' "$CALLS")"
        if [ "$runs" -ge "${ENROLLED_AFTER:-1}" ]; then
            echo '[{"id":3,"name":"tailscale"}]'
        else
            echo '[{"id":1,"name":"phone"},{"id":2,"name":"headplane-agent"}]'
        fi
        ;;
    *"headscale preauthkeys list -o json") echo '[{"id":7}]' ;;
    *"nodes delete --identifier 1 --force") [ -z "${FAIL_DELETE:-}" ] ;;
    "compose stop headplane") [ -z "${FAIL_STOP:-}" ] ;;
    "compose config --format json --no-env-resolution") printf '%s\n' "${STUB_RENDER-}" ;;
    "compose up -d"*) [ -z "${FAIL_UP:-}" ] ;;
    "ps --format {{.Names}}") printf '%s\n' ${STUB_RUNNING-} ;;
    "inspect --format {{if .State.Health}}"*) echo "${STUB_HEALTH-healthy}" ;;
    "inspect "*" --format {{range .Config.Env}}"*) printf '%s\n' "${STUB_ENV-}" ;;
    *"--entrypoint ldapwhoami "*) [ -z "${FAIL_BIND:-}" ] ;;
    "exec pi-beszel /beszel superuser upsert "*) [ -z "${FAIL_UPSERT:-}" ] ;;
    *" occ user:resetpassword "*) [ -z "${FAIL_RESET:-}" ] ;;
    *" psql -v ON_ERROR_STOP=1 -U postgres -q") [ -z "${FAIL_ALTER:-}" ] ;;
    *" psql -U nextcloud -d nextcloud "*) [ -z "${FAIL_VERIFY:-}" ] ;;
    "exec -i pi-redis valkey-cli") echo PONG ;;
    "exec pi-vaultwarden cat /run/secrets/admin_token_hash") echo "${STUB_DIGEST-}" ;;
    "exec pi-qbittorrent cat /config/qBittorrent/qBittorrent.conf") printf '%s\n' "${STUB_QB_CONF-}" ;;
esac
STUB

printf '#!/bin/sh\n' >"$WORK/bin/sleep"

chmod +x "$WORK/bin/"*
PATH="$WORK/bin:$PATH"
export PATH

APP="$WORK/app"
mkdir -p "$APP/scripts"
cp "$REPO_DIR/scripts/lib.sh" "$REPO_DIR/scripts/check-secrets.sh" \
    "$REPO_DIR/scripts/headscale-nodes.sh" "$REPO_DIR/scripts/doctor.sh" \
    "$REPO_DIR/scripts/run-if-enabled.sh" "$REPO_DIR/scripts/run-hooks.sh" "$APP/scripts/"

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
    out="$(env -u EMAIL "$@" 2>&1)" || rc=$?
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

cat >"$APP/scripts/headscale-init.sh" <<'STUB'
#!/bin/sh
echo "headscale-init" >>"$CALLS"
[ -z "${FAIL_INIT:-}" ] && [ "$(grep -c '^headscale-init$' "$CALLS")" -gt "${INIT_FAILURES:-0}" ]
STUB

# The hooks marked @tailnet, which the real run-hooks.sh runs.
for hook in tailscale-post-start homepage-widgets-bootstrap; do
    cat >"$APP/scripts/$hook.sh" <<STUB
#!/bin/sh
echo "$hook" >>"\$CALLS"
[ "\${FAIL_HOOK:-}" != "$hook" ]
STUB
done

# Usage: reset <answer> ["<VARIABLE>=<value> ..."]
reset() {
    : >"$CALLS"
    rc=0
    out="$(printf '%s\n' "$1" | env ${2:-} sh "$APP/scripts/headscale-nodes.sh" reset 2>&1)" || rc=$?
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
lacks "  leaving a disabled Headplane alone" "$calls" "headplane"

reset yes COMPOSE_PROFILES=headplane
ok "the Pi enrols on an empty tailnet, before Headplane's agent can" "$calls" "$(cat <<'EOF'
docker compose stop headplane
docker compose exec -T headscale headscale nodes list -o json
docker compose exec -T headscale headscale nodes delete --identifier 1 --force
docker compose exec -T headscale headscale nodes delete --identifier 2 --force
docker compose exec -T headscale headscale preauthkeys list -o json
docker compose exec -T headscale headscale preauthkeys expire --id 7 --force
docker compose restart headscale
headscale-init
docker compose exec -T headscale headscale nodes list -o json
tailscale-post-start
homepage-widgets-bootstrap
docker compose stop headplane
docker compose run --rm --no-deps -T --entrypoint /nodejs/bin/node headplane -e require("node:fs").rmSync("/var/lib/headplane/agent/tailscaled.state", { force: true })
docker compose start headplane
EOF
)"

reset yes "COMPOSE_PROFILES=headplane ENROLLED_AFTER=2"
ok "a Pi that does not know yet its node is gone is enrolled on a later try" "$rc" 0
contains "  before Headplane starts" "$calls" "compose start headplane"

reset yes "COMPOSE_PROFILES=headplane INIT_FAILURES=1 ENROLLED_AFTER=2"
ok "a hook the Tailscale container's restart cut short is run again" "$rc" 0

reset yes "COMPOSE_PROFILES=headplane FAIL_HOOK=tailscale-post-start"
contains "a hook that fails on the new node is named" "$out" "errors above: tailscale-post-start.sh"
contains "  with the command that runs it again" "$out" "run-hooks.sh post-start keep-going --only @tailnet"
contains "  the next one still runs" "$calls" "homepage-widgets-bootstrap"
contains "  and Headplane still starts" "$calls" "compose start headplane"
ok "  but the command fails" "$rc" 1

reset yes "COMPOSE_PROFILES=headplane ENROLLED_AFTER=99"
contains "another node left in the list does not pass for the Pi" "$out" "the Pi was not enrolled"
lacks "  so Headplane stays stopped" "$calls" "compose start headplane"
ok "  and the command fails" "$rc" 1

reset yes "COMPOSE_PROFILES=headplane FAIL_INIT=1"
contains "a hook that fails with the Pi enrolled is named" "$out" "the Pi is enrolled, but headscale-init.sh failed"
contains "  and Headplane starts again" "$calls" "compose start headplane"
ok "  but the command fails" "$rc" 1

reset yes "COMPOSE_PROFILES=headplane FAIL_INIT=1 ENROLLED_AFTER=99"
contains "a Pi that does not enrol is named" "$out" "the Pi was not enrolled"
lacks "  with Headplane left stopped" "$calls" "compose start headplane"
ok "  and fails the command" "$rc" 1

reset yes "COMPOSE_PROFILES=headplane FAIL_STOP=1"
lacks "a Headplane that will not stop aborts the reset" "$calls" "nodes delete"
ok "  and fails the command" "$rc" 1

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

# --- pg-upgrade -------------------------------------------------------------------

PGU="$WORK/pgu"
mkdir -p "$PGU/scripts" "$PGU/config/postgres" "$PGU/compose" "$PGU/data/postgres1" "$WORK/pg-bin"
cp "$REPO_DIR/scripts/lib.sh" "$REPO_DIR/scripts/pg-major-upgrade.sh" "$PGU/scripts/"
echo 'SERVICES="immich authelia"' >"$PGU/config/postgres/init-databases.sh"
printf 'PASSWORD=pw\nDATA_LOCATION=%s\n' "$PGU/data" >"$PGU/.env"

# A cluster on Postgres 1 that answers every query. STUB_FAIL is a pattern for
# the calls that fail, STUB_SIGNAL a signal the script gets during a dump.
cat >"$WORK/pg-bin/docker" <<'STUB'
#!/bin/sh
echo "docker $*" >>"$CALLS"
case "$*" in ${STUB_FAIL:-none}) echo "stub: refused" >&2; exit 1 ;; esac
case "$*" in
    "ps --format {{.Names}}") printf '%s\n' ${STUB_RUNNING-} ;;
    *"SHOW server_version;") echo 1.4 ;;
    *pg_database_size*) echo 1 ;;
    *pg_stat_user_tables*) echo "SELECT count" ;;
    *"SELECT count") echo "db|users|3" ;;
    "exec pi-postgres pg_dump "*)
        [ -z "${STUB_SIGNAL:-}" ] || kill -s "$STUB_SIGNAL" "$PPID"
        echo "a dump"
        ;;
    "exec pi-postgres pg_dumpall "*) echo "CREATE ROLE immich;" ;;
esac
STUB
chmod +x "$WORK/pg-bin/docker"

# Immich was stopped before the upgrade, and Vaultwarden has no database here.
# The script names the live containers: DOCKER_HOST keeps them out of reach of a
# docker that would not be the stub. Sets $moves as well: the calls that start,
# stop, run or remove a container, and the wait for the old cluster.
# Usage: pg_upgrade <VARIABLE>=<value> [option...]
pg_upgrade() {
    fault="$1"
    shift
    cp "$REPO_DIR/compose/compose-core.yaml" "$PGU/compose/"
    rm -rf "$PGU/data/postgres99" "$PGU/data/postgres-upgrade-1-to-99"
    run "$fault" DOCKER_HOST=unix:///nonexistent PATH="$WORK/pg-bin:$PATH" \
        STUB_RUNNING="pi-vaultwarden pi-authelia pi-postgres pi-backrest" \
        sh "$PGU/scripts/pg-major-upgrade.sh" --to ghcr.io/immich-app/postgres:99-test "$@"
    moves="$(sed -n -e 's/^docker \(st[a-z]* .*\)/\1/p' -e 's/^docker \(rm\|run\) .*/\1/p' \
        -e 's/^docker exec pi-postgres pg_isready.*/wait/p' "$CALLS")"
}
way_back="start pi-postgres
wait
start pi-authelia pi-backrest"

pg_upgrade STUB_FAIL="exec pi-postgres pg_dump *" --apply
ok "an upgrade whose dump fails exits 1" "$rc" 1
ok "  after starting only what it stopped, Postgres first" "$moves" "stop pi-authelia pi-backrest
rm
$way_back"
contains "  saying so" "$out" "are running again"
contains "  and what compose has to name" "$out" "must name the Postgres 1 image"
lacks "  with no new cluster to move aside" "$out" "sudo mv"

for step in "whose new cluster is refused|run *" \
    "whose restore fails|exec -i pg-upgrade-target psql * -d authelia *" \
    "whose new cluster does not answer|exec pg-upgrade-target pg_isready *"; do
    pg_upgrade STUB_FAIL="${step#*|}" --apply
    ok "an upgrade ${step%%|*} exits 1" "$rc" 1
    ok "  after going back to the old cluster" "$moves" "stop pi-authelia pi-backrest
stop pi-postgres
rm
run
rm
$way_back"
done
contains "  with the log of the new one, which is removed" "$calls" "docker logs --tail 30 pg-upgrade-target"
contains "  and the directory the next attempt refuses" "$out" \
    "sudo mv $PGU/data/postgres99 $PGU/data/postgres99.failed"

pg_upgrade STUB_SIGNAL=TERM --apply
ok "an interrupted upgrade exits 1" "$rc" 1
ok "  after going back too" "$moves" "stop pi-authelia pi-backrest
rm
$way_back"

pg_upgrade STUB_FAIL="stop *" --apply
ok "an upgrade that cannot stop a service exits 1" "$rc" 1
lacks "  before a dump the service would still write behind" "$calls" "pg_dump"
contains "  after starting them all again" "$moves" "$way_back"

pg_upgrade STUB_FAIL="exec pi-postgres pg_*" --apply
ok "an upgrade whose old cluster does not come back exits 1" "$rc" 1
lacks "  with its clients left stopped" "$moves" "start pi-authelia"
contains "  and the command that starts them" "$out" "docker start pi-postgres && until docker exec pi-postgres pg_isready -U postgres; do sleep 2; done && docker start pi-authelia pi-backrest"

pg_upgrade STUB_FAIL= --rehearse
ok "a rehearsal succeeds" "$rc" 0
lacks "  without stopping or starting a service" "$moves" "pi-"
pg_upgrade STUB_FAIL="exec -i pg-upgrade-target *" --rehearse
ok "a rehearsal that fails exits 1" "$rc" 1
lacks "  without stopping or starting one either" "$moves" "pi-"

upgraded="stop pi-authelia pi-backrest
stop pi-postgres
rm
run
stop pg-upgrade-target
rm"
pg_upgrade STUB_FAIL=
ok "an upgrade without --apply succeeds" "$rc" 0
ok "  with nothing started on the old cluster" "$moves" "$upgraded"
check "  and the compose file untouched" cmp "$REPO_DIR/compose/compose-core.yaml" "$PGU/compose/compose-core.yaml"
pg_upgrade STUB_FAIL= --apply
ok "an upgrade with --apply succeeds" "$rc" 0
ok "  with nothing started on the old cluster" "$moves" "$upgraded"
ok "  and the compose file on the new one" \
    "$(grep -c -e '/postgres99:/var/lib/postgresql$' -e 'postgres:99-test$' "$PGU/compose/compose-core.yaml")" 2

cat >"$WORK/pg-bin/sed" <<STUB
#!/bin/sh
[ "\$1" != -i ] || exit 1
exec $(command -v sed) "\$@"
STUB
chmod +x "$WORK/pg-bin/sed"
pg_upgrade STUB_FAIL= --apply
ok "an upgrade that cannot edit the compose file exits 1" "$rc" 1
contains "  after going back to the old cluster" "$moves" "$way_back"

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

# Records the file it was handed, then renders a new credential.
cat >"$ROT/scripts/ntfy-pre-start.sh" <<'STUB'
#!/bin/sh
nf="$(dirname "$0")/../config/ntfy/ntfy.env"
cp "$nf" "$nf.seen"
printf 'NTFY_BACKREST_PASSWORD=new\nNTFY_AUTH_USERS=new\n' >"$nf"
STUB
# The pre-start phase stands for shelfmark-pre-start.sh, which copies its token
# into an env file of its own.
cat >"$ROT/scripts/run-hooks.sh" <<'STUB'
#!/bin/sh
echo "run-hooks $*" >>"$CALLS"
[ -z "${FAIL_HOOKS:-}" ] || exit 1
[ "$1" != post-start ] || [ -z "${FAIL_POST_START:-}" ] || { echo "$FAIL_POST_START"; exit 1; }
[ "$1" != pre-start ] || printf 'TOKEN=new\n' >"$(dirname "$0")/../config/shelfmark/shelfmark.env"
STUB
mkdir -p "$ROT/config/shelfmark" "$ROT/config/authelia"
printf 'NTFY_BACKREST_PASSWORD=old\nNTFY_BACKREST_HASH=h\nUPTIME_KUMA_ADMIN_PASSWORD=kept\n' \
    >"$ROT/config/ntfy/ntfy.env"
printf 'TOKEN=old\n' >"$ROT/config/shelfmark/shelfmark.env"
printf 'KEY=same\n' >"$ROT/config/authelia/authelia.env"
# The enabled services, as the compose render lists them.
STUB_RENDER="$(jq -nc --arg root "$ROT/config" '{services: {
    ntfy: {env_file: [{path: "\($root)/ntfy/ntfy.env"}]},
    backrest: {env_file: [{path: "\($root)/ntfy/ntfy.env"}]},
    "uptime-kuma": {env_file: [{path: "\($root)/ntfy/ntfy.env"}]},
    shelfmark: {env_file: [{path: "\($root)/shelfmark/shelfmark.env"}]},
    authelia: {env_file: [{path: "\($root)/authelia/authelia.env"}], depends_on: {redis: {}}},
    "immich-server": {depends_on: {redis: {}, postgres: {}}},
    n8n: {env_file: [{path: "\($root)/n8n/n8n.env"}], depends_on: {postgres: {}}},
    "n8n-runners": {env_file: [{path: "\($root)/n8n/n8n.env"}]},
    prowlarr: {}, lidarr: {}, vaultwarden: {}, redis: {}}}')"
export STUB_RENDER

backups() {
    find "$ROT" -name '*.bak.rotate-secret' | wc -l | tr -d ' '
}

# A rotation with a step that failed once the new credential was in place.
# Usage: unfinished <description> <what the report names>
unfinished() {
    ok "$1 fails" "$rc" 1
    contains "  naming it" "$out" "$2"
    contains "  and keeping the new credential" "$out" "the new credential stays in place"
    lacks "  without claiming success" "$out" "rotated and verified"
    ok "  nor leaving a backup of the old one" "$(backups)" 0
}

run env FAIL_UP=1 sh "$ROT/scripts/rotate-secret.sh" ntfy --yes
ok "an ntfy rotation that cannot recreate fails" "$rc" 1
ok "  and puts the old credentials back" "$(cat "$ROT/config/ntfy/ntfy.env")" \
    "$(printf 'NTFY_BACKREST_PASSWORD=old\nNTFY_BACKREST_HASH=h\nUPTIME_KUMA_ADMIN_PASSWORD=kept')"
ok "  the publisher's own copy too" "$(cat "$ROT/config/shelfmark/shelfmark.env")" "TOKEN=old"
ok "  leaving no other copy of them" "$(backups)" 0

run env sh "$ROT/scripts/rotate-secret.sh" ntfy --yes
ok "an ntfy rotation succeeds" "$rc" 0
ok "  hands the hook a file without the publisher credentials" \
    "$(cat "$ROT/config/ntfy/ntfy.env.seen")" "UPTIME_KUMA_ADMIN_PASSWORD=kept"
contains "  re-runs the pre-start hooks that hand a credential over" "$calls" \
    "run-hooks pre-start keep-going --only @ntfy"
ok "  recreates the services whose env file changed, nothing else, pulling nothing" \
    "$(grep 'compose up' "$CALLS")" "docker compose up -d --no-deps --pull=never ntfy backrest uptime-kuma shelfmark"
contains "  then re-runs the post-start ones" "$calls" \
    "run-hooks post-start keep-going --only @ntfy"
ok "  and keeps no backup of the old credentials" "$(backups)" 0
contains "  then says so" "$out" "ntfy: rotated and verified"

printf 'NTFY_BACKREST_PASSWORD=old\n' >"$ROT/config/ntfy/ntfy.env"
run env FAIL_POST_START="dockhand-oidc-bootstrap.py prowlarr-bootstrap.sh" \
    sh "$ROT/scripts/rotate-secret.sh" ntfy --yes
unfinished "an ntfy rotation whose publisher hooks fail" \
    "failed post-start hooks: dockhand-oidc-bootstrap.py prowlarr-bootstrap.sh"
contains "  which stays in ntfy.env" "$(cat "$ROT/config/ntfy/ntfy.env")" "NTFY_BACKREST_PASSWORD=new"
# Against the real run-hooks.sh, which --dry-run keeps from running any hook.
repair="$(printf '%s\n' "$out" | sed -n 's/^ *run: sudo //p')"
run env COMPOSE_PROFILES=dockhand,prowlarr sh -c "cd '$REPO_DIR' && ${repair:-false} --dry-run"
contains "  and the command it gives re-runs them" "$out" "DRY-RUN: prowlarr-bootstrap.sh"

run env STUB_RUNNING=pi-ntfy STUB_ENV="NTFY_AUTH_USERS=old" sh "$ROT/scripts/rotate-secret.sh" ntfy --yes
unfinished "an ntfy rotation whose server kept the old users" "the check above did not pass"

# A credential that only reaches its readers through one env file.
cat >"$ROT/scripts/n8n-pre-start.sh" <<'STUB'
#!/bin/sh
printf 'N8N_RUNNERS_AUTH_TOKEN=new\n' >"$(dirname "$0")/../config/n8n/n8n.env"
STUB
mkdir -p "$ROT/config/n8n"
printf 'TOKEN=old\n' >"$ROT/config/n8n/n8n.env"
run env sh "$ROT/scripts/rotate-secret.sh" n8n-runner --yes
ok "an n8n-runner rotation succeeds" "$rc" 0
ok "  and recreates the services that load its env file" \
    "$(grep 'compose up' "$CALLS")" "docker compose up -d --no-deps --pull=never n8n n8n-runners"
rm -f "$ROT/config/n8n/n8n.env"
run env sh "$ROT/scripts/rotate-secret.sh" n8n-runner --yes
ok "  even when that file was missing" \
    "$(grep 'compose up' "$CALLS")" "docker compose up -d --no-deps --pull=never n8n n8n-runners"

printf 'S3_ACCESS_KEY_ID=i%s\nS3_SECRET_ACCESS_KEY=k%s\n' "$AWKWARD" "$AWKWARD" >>"$ROT/.env"
mkdir -p "$ROT/config/backrest"
echo '{"repos":[{"id":"s3","env":["AWS_ACCESS_KEY_ID=old","AWS_SECRET_ACCESS_KEY=old"]}]}' \
    >"$ROT/config/backrest/config.json"
run env STUB_RUNNING=pi-backrest sh "$ROT/scripts/rotate-secret.sh" s3-keys --yes
ok "an s3-keys rotation succeeds" "$rc" 0
ok "  writes the keys as they are in .env" "$(jq -r '.repos[].env[]' "$ROT/config/backrest/config.json")" \
    "$(printf 'AWS_ACCESS_KEY_ID=i%s\nAWS_SECRET_ACCESS_KEY=k%s' "$AWKWARD" "$AWKWARD")"
ok "  restarts Backrest, which reads config.json only then" \
    "$(grep 'compose up' "$CALLS")" "docker compose up -d --force-recreate backrest"
contains "  then re-runs the hooks that hand the keys over" "$calls" \
    "run-hooks post-start keep-going --only @s3-keys"
run env COMPOSE_PROFILES=beszel sh "$REPO_DIR/scripts/run-hooks.sh" post-start --only @s3-keys --dry-run
contains "  Beszel's among them, for a hub running without its agent" "$out" "DRY-RUN: beszel-agent-bootstrap.py"

echo 'BACKREST_S3_REPO_PASSWORD=old' >>"$ROT/.env"
run env STUB_RUNNING=pi-backrest sh "$ROT/scripts/rotate-secret.sh" restic-s3 --yes
ok "a restic-s3 rotation succeeds" "$rc" 0
ok "  config.json opens the repository with .env's new password" \
    "$(jq -r '.repos[].password' "$ROT/config/backrest/config.json")" \
    "$(sed -n 's/^BACKREST_S3_REPO_PASSWORD=//p' "$ROT/.env" | grep -v '^old$')"

# Homepage's hook also fails on another widget's key, so its copy decides.
cat >"$ROT/scripts/backrest-pre-start.sh" <<'STUB'
#!/bin/sh
printf 'BACKREST_AUTH_PASSWORD=new\n' >"$(dirname "$0")/../config/backrest/backrest.env"
STUB
mkdir -p "$ROT/config/homepage/secrets"
echo new >"$ROT/config/homepage/secrets/backrest_password"
run env STUB_RUNNING=pi-backrest FAIL_POST_START=homepage-widgets-bootstrap.sh \
    sh "$ROT/scripts/rotate-secret.sh" backrest-auth --yes
ok "a backrest-auth rotation succeeds when Homepage has the password, whatever else its hook failed on" "$rc" 0
run env STUB_RUNNING=pi-backrest FAIL_POST_START="homepage-widgets-bootstrap.sh other-bootstrap.sh" \
    sh "$ROT/scripts/rotate-secret.sh" backrest-auth --yes
unfinished "a backrest-auth rotation another hook fails" "failed post-start hooks: other-bootstrap.sh"
echo old >"$ROT/config/homepage/secrets/backrest_password"
run env STUB_RUNNING=pi-backrest FAIL_POST_START=homepage-widgets-bootstrap.sh \
    sh "$ROT/scripts/rotate-secret.sh" backrest-auth --yes
unfinished "a backrest-auth rotation Homepage missed" "the check above did not pass"
echo new >"$ROT/config/homepage/secrets/backrest_password"
run env STUB_RUNNING=pi-backrest STUB_HEALTH=starting \
    sh "$ROT/scripts/rotate-secret.sh" backrest-auth --yes
unfinished "a backrest-auth rotation Backrest does not come back from" "pi-backrest did not become healthy"

# The admin token's digest is a mounted file: the container has to be recreated.
cat >"$ROT/scripts/vaultwarden-pre-start.sh" <<'STUB'
#!/bin/sh
secrets="$(dirname "$0")/../data/vaultwarden-secrets"
mkdir -p "$secrets"
echo new >"$secrets/vaultwarden_admin_token"
echo digest >"$secrets/vaultwarden_admin_token_hash"
STUB
run env STUB_RUNNING=pi-vaultwarden STUB_DIGEST=digest sh "$ROT/scripts/rotate-secret.sh" vaultwarden --yes
ok "a vaultwarden rotation succeeds" "$rc" 0
ok "  and forces the recreate its mounted digest needs" \
    "$(grep 'compose up' "$CALLS")" "docker compose up -d --force-recreate vaultwarden"
run env STUB_RUNNING=pi-vaultwarden STUB_DIGEST=old sh "$ROT/scripts/rotate-secret.sh" vaultwarden --yes
unfinished "a vaultwarden rotation the container missed" "the check above did not pass"

# Prowlarr and Lidarr are stopped: their hooks write the password when they start.
cat >"$ROT/scripts/qbittorrent-pre-start.sh" <<'STUB'
#!/bin/sh
printf 'QBITTORRENT_PASSWORD=new\n' >"$(dirname "$0")/../config/qbittorrent/qbittorrent.env"
STUB
printf '#!/bin/sh\n' >"$ROT/scripts/qbittorrent-bootstrap.sh"
mkdir -p "$ROT/config/qbittorrent"
printf 'QBITTORRENT_PASSWORD=old\n' >"$ROT/config/qbittorrent/qbittorrent.env"
run env STUB_RUNNING=pi-qbittorrent sh "$ROT/scripts/rotate-secret.sh" qbittorrent --yes
ok "a qbittorrent rotation with Prowlarr and Lidarr stopped succeeds" "$rc" 0
contains "  running the hooks that hand the password over" "$calls" \
    "run-hooks post-start keep-going --only @qbittorrent"

printf 'TOKEN=old\n' >"$ROT/config/shelfmark/shelfmark.env"
run env STUB_RUNNING=pi-qbittorrent FAIL_UP=1 sh "$ROT/scripts/rotate-secret.sh" qbittorrent --yes
unfinished "a qbittorrent rotation that cannot recreate a client" "could not recreate the services"
contains "  still goes on to the post-start hooks" "$calls" "run-hooks post-start keep-going --only @qbittorrent"

# Its hook also fails on any other setting: only a login qBittorrent does not hold
# is a reason to put the old password back.
printf '#!/bin/sh\nexit 1\n' >"$ROT/scripts/qbittorrent-bootstrap.sh"
qb_conf="$(python3 -c '
import base64, hashlib
digest = hashlib.pbkdf2_hmac("sha512", b"new", b"salt", 100000)
login = ":".join(base64.b64encode(part).decode() for part in (b"salt", digest))
print(f"[WebUI]\nUsername=admin\nPassword_PBKDF2=\"@ByteArray({login})\"")')"
printf 'QBITTORRENT_PASSWORD=old\n' >"$ROT/config/qbittorrent/qbittorrent.env"
run env STUB_RUNNING="pi-qbittorrent pi-lidarr" STUB_QB_CONF="$qb_conf" \
    sh "$ROT/scripts/rotate-secret.sh" qbittorrent --yes
unfinished "a qbittorrent rotation whose hook fails once the login is set" "qbittorrent-bootstrap.sh failed"
ok "  which stays in qbittorrent.env" "$(cat "$ROT/config/qbittorrent/qbittorrent.env")" "QBITTORRENT_PASSWORD=new"

printf 'QBITTORRENT_PASSWORD=old\n' >"$ROT/config/qbittorrent/qbittorrent.env"
run env STUB_RUNNING="pi-qbittorrent pi-lidarr" sh "$ROT/scripts/rotate-secret.sh" qbittorrent --yes
ok "one whose login qBittorrent does not hold fails" "$rc" 1
contains "  saying it was aborted" "$out" "rotation aborted"
ok "  and puts the old password back" "$(cat "$ROT/config/qbittorrent/qbittorrent.env")" "QBITTORRENT_PASSWORD=old"

# The hook leaves the login alone then, so it failed on something else.
printf 'ADMIN_USER=me\n' >"$ROT/.env"
run env STUB_RUNNING="pi-qbittorrent pi-lidarr" sh "$ROT/scripts/rotate-secret.sh" qbittorrent --yes
unfinished "one whose ADMIN_USER is too short for qBittorrent" "qbittorrent-bootstrap.sh failed"
ok "  goes on with the new password" "$(cat "$ROT/config/qbittorrent/qbittorrent.env")" "QBITTORRENT_PASSWORD=new"
printf 'ADMIN_USER=admin\n' >"$ROT/.env"

# A credential in mounted files, which its target only rotates as root.
mkdir -p "$WORK/root-bin"
printf '#!/bin/sh\necho 0\n' >"$WORK/root-bin/id"
chmod +x "$WORK/root-bin/id"
cat >"$ROT/scripts/redis-pre-start.sh" <<'STUB'
#!/bin/sh
secrets="$(dirname "$0")/../data/authelia-config/secrets"
mkdir -p "$secrets"
echo new >"$secrets/redis_password"
STUB
run env PATH="$WORK/root-bin:$PATH" STUB_RUNNING=pi-redis sh "$ROT/scripts/rotate-secret.sh" redis-auth --yes
ok "a redis-auth rotation succeeds" "$rc" 0
ok "  recreates redis, re-runs the hooks that copy the password, then recreates what depends on redis" \
    "$(grep -e 'compose up' -e run-hooks "$CALLS")" "docker compose up -d --force-recreate redis
run-hooks pre-start keep-going --only @redis-auth
docker compose up -d --force-recreate authelia immich-server"

echo old >"$ROT/data/authelia-config/secrets/redis_password"
run env PATH="$WORK/root-bin:$PATH" STUB_RUNNING=pi-redis FAIL_HOOKS=1 \
    sh "$ROT/scripts/rotate-secret.sh" redis-auth --yes
unfinished "a redis-auth rotation failing once redis has the new password" "failed pre-start hooks: @redis-auth"
ok "  which stays in the secrets directory" "$(cat "$ROT/data/authelia-config/secrets/redis_password")" new
contains "  after recreating the clients, which would otherwise be locked out" "$calls" \
    "docker compose up -d --force-recreate authelia immich-server"

# Once the roles are altered, a hook that fails must not leave their services on
# the old passwords.
mkdir -p "$ROT/config/postgres"
echo 'OWN_PASSWORD_SERVICES="vaultwarden authelia"' >"$ROT/config/postgres/init-databases.sh"
cat >"$ROT/scripts/postgres-pre-start.sh" <<'STUB'
#!/bin/sh
roles="$(dirname "$0")/../data/postgres-secrets/roles"
mkdir -p "$roles"
for role in vaultwarden authelia; do echo new >"$roles/$role"; done
STUB
run env STUB_RUNNING=pi-postgres FAIL_HOOKS=1 sh "$ROT/scripts/rotate-secret.sh" postgres-roles --yes
unfinished "a postgres-roles rotation whose hooks fail" "failed pre-start hooks: @postgres-roles"
contains "  after recreating the services named after the roles" "$calls" \
    "docker compose up -d --force-recreate vaultwarden authelia"

run env PATH="$WORK/root-bin:$PATH" STUB_RENDER="" sh "$ROT/scripts/rotate-secret.sh" redis-auth --yes
ok "a rotation that cannot render the compose files is refused" "$rc" 1
lacks "  before it changes anything" "$calls" "compose up"

# --- rotate-password ---------------------------------------------------------------

cp "$REPO_DIR/scripts/rotate-password.sh" "$REPO_DIR/scripts/run-if-enabled.sh" "$ROT/scripts/"
mkdir -p "$ROT/data/authelia-config/secrets"
printf 'ADMIN_USER=admin\nPASSWORD=old\nEMAIL=ops@example.test\n' >"$ROT/.env"

run env COMPOSE_PROFILES= STUB_RUNNING="pi-lldap pi-postgres" sh "$ROT/scripts/rotate-password.sh" --yes
ok "a password rotation with the optional services disabled succeeds" "$rc" 0
contains "  reporting them as skipped" "$out" "… Skipped Navidrome"
# Backrest dumps every database, enabled or not, with the new PASSWORD: a role
# that waits for its service leaves a dump that fails, and Nextcloud's fails the
# whole S3 snapshot. FreshRSS's does wait: only its CLI can update its config.php.
roles() { sed -n "s/^$1=\"\([^\"]*\)\".*/\1/p" "$REPO_DIR/config/postgres/init-databases.sh"; }
own_password_roles="$(roles OWN_PASSWORD_SERVICES)"
for role in $(roles SERVICES); do
    case " $own_password_roles freshrss " in *" $role "*) continue ;; esac
    contains "  and rotating the $role role all the same" "$out" "✔ Rotated + verified postgres role '$role'"
done
run env COMPOSE_PROFILES=nextcloud STUB_RUNNING="pi-lldap pi-postgres" \
    sh "$ROT/scripts/rotate-password.sh" --yes
ok "  and fails when an enabled one is stopped" "$rc" 1
contains "  whose own account keeps the old password" "$out" \
    "✘ FAILED to rotate Nextcloud admin password (pi-nextcloud not running)"
contains "  but whose role is rotated" "$out" "✔ Rotated + verified postgres role 'nextcloud'"
contains "  after going through the others" "$out" "… Skipped Dockhand"
run env COMPOSE_PROFILES= FAIL_UPSERT=1 STUB_RUNNING="pi-lldap pi-postgres pi-beszel" \
    sh "$ROT/scripts/rotate-password.sh" --yes
ok "  or when Beszel refuses the new password" "$rc" 1

# It reads PASSWORD itself, which has to be the new one by then.
cat >"$ROT/scripts/dockhand-oidc-bootstrap.py" <<'STUB'
import os, pathlib, sys
settings = pathlib.Path(__file__).parent.parent / ".env"
if sys.argv[1:] != ["rotate-password"] or "PASSWORD=old" in settings.read_text().split() or "FAIL_DOCKHAND" in os.environ:
    sys.exit(1)
print(os.environ["STUB_ACCOUNT"])
STUB
rotate_with_dockhand() {
    printf 'ADMIN_USER=admin\nPASSWORD=old\nEMAIL=ops@example.test\n' >"$ROT/.env"
    run env COMPOSE_PROFILES=dockhand STUB_RUNNING="pi-lldap pi-postgres pi-dockhand" "$@" \
        sh "$ROT/scripts/rotate-password.sh" --yes
}
rotate_with_dockhand STUB_ACCOUNT=admin
ok "a password rotation with Dockhand running succeeds" "$rc" 0
contains "  naming the account that has the new password" "$out" "✔ Rotated Dockhand password for local user 'admin'"
rotate_with_dockhand STUB_ACCOUNT=
ok "  or with no password to rotate there" "$rc" 0
contains "  which it does not call rotated" "$out" "… Skipped Dockhand (no account there has a password)"
rotate_with_dockhand FAIL_DOCKHAND=1
ok "  and fails when Dockhand keeps the old password" "$rc" 1
contains "  saying so" "$out" "✘ FAILED to rotate Dockhand's local administrator"

rotate_with_nextcloud() {
    run env COMPOSE_PROFILES=nextcloud STUB_RUNNING="pi-lldap pi-postgres pi-nextcloud" "$@" \
        sh "$ROT/scripts/rotate-password.sh" --yes
}
rotate_with_nextcloud
ok "a password rotation with Nextcloud running succeeds" "$rc" 0
ok "  its admin account first, then its role, then the container at once" \
    "$(grep -v '^docker ps' "$CALLS" | sed -n -e '/occ /p' -e '/-U nextcloud /{p;n;p;}')" \
    "docker exec -e OC_PASS pi-nextcloud php occ user:resetpassword --password-from-env ops@example.test
docker compose exec -T -e PGPASSWORD postgres psql -U nextcloud -d nextcloud -h postgres -tAc SELECT 1;
docker compose up -d --force-recreate --no-deps nextcloud"
rotate_with_nextcloud FAIL_RESET=1
ok "  and fails when Nextcloud refuses its admin's new password" "$rc" 1
contains "  after recreating it on its role's new password" "$calls" "--no-deps nextcloud"
rotate_with_nextcloud FAIL_ALTER=1
ok "  or when Postgres refuses the role's" "$rc" 1
lacks "  leaving it on the old one" "$calls" "--no-deps nextcloud"
rotate_with_nextcloud FAIL_VERIFY=1
ok "  or when the role's new password cannot be checked" "$rc" 1
contains "  still recreating it, since the old one no longer works" "$calls" "--no-deps nextcloud"

run env STUB_RUNNING="pi-lldap pi-authelia" sh "$ROT/scripts/rotate-password.sh" --yes --skip-postgres
ok "an SSO password rotation succeeds" "$rc" 0
for fault in STUB_RUNNING=pi-authelia FAIL_BIND=1 STUB_HEALTH=unhealthy; do
    run env STUB_RUNNING="pi-lldap pi-authelia" "$fault" sh "$ROT/scripts/rotate-password.sh" --yes --skip-postgres
    ok "  and fails with $fault" "$rc" 1
done

finish
