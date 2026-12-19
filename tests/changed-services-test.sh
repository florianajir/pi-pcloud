#!/bin/sh
# Tests for scripts/changed-services.sh, which decides what `make update` does
# with a pull: recreate one container, recreate a few, or take them all down.
#
# Both wrong answers are expensive and only one of them is loud. Naming too much
# costs a restart nobody needed; naming too little leaves a service reading the
# config the pull replaced, with nothing on the host to say so. So the
# conventions are asserted here in both directions, against the real exception
# lists in the script.
#
# The rules run against a throwaway git repository with a stub `docker` on
# PATH that answers a fixture render. The couplings then run against a copy of
# the real compose files, rendered once by the real docker without .env, so a
# compose change that drops one fails here. No container, no host change. Run
# with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
SCRIPT="$REPO_DIR/scripts/changed-services.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
REAL_DOCKER="$(command -v docker || true)"

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

# The services the fixture declares, and the ones the operator selected: they
# differ on purpose, the way a real host differs. freshrss stands for a service
# the operator turned off.
ENABLED_SERVICES='traefik kavita ntfy backrest uptime-kuma immich-server
immich-machine-learning gluetun qbittorrent kapowarr beszel beszel-agent
postgres tuwunel livekit agentgateway n8n openclaw headscale headplane'
RENDERS="$WORK/renders"
FIXTURE="$WORK/render.json"
export ENABLED_SERVICES RENDERS FIXTURE

mkdir -p "$WORK/scripts" "$WORK/bin"
cp "$SCRIPT" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"

# Who reads what, the way compose renders it: absolute paths, env_file entries
# as objects.
write_fixture() {
    cat >"$FIXTURE" <<EOF
{"services": {
  "traefik": {}, "kavita": {}, "immich-server": {}, "immich-machine-learning": {},
  "beszel": {}, "beszel-agent": {}, "postgres": {}, "agentgateway": {}, "n8n": {},
  "openclaw": {}, "freshrss": {}, "gluetun": {},
  "ntfy": {"env_file": [{"path": "$WORK/config/ntfy/ntfy.env", "required": false}]},
  "uptime-kuma": {"env_file": [{"path": "$WORK/config/ntfy/ntfy.env", "required": false}]},
  "backrest": {
    "env_file": [{"path": "$WORK/config/ntfy/ntfy.env", "required": false}],
    "volumes": [
      {"type": "bind", "source": "$WORK/config/backrest", "target": "/config/backrest"},
      {"type": "bind", "source": "$WORK/scripts/db-backup.sh", "target": "/hooks/db-backup.sh"},
      {"type": "bind", "source": "${1:-$WORK}/data/backrest", "target": "/data"},
      {"type": "volume", "source": "beszel_data", "target": "/userdata/beszel"}
    ]},
  "livekit": {"env_file": [{"path": "$WORK/config/livekit/livekit.env", "required": false}]},
  "tuwunel": {"env_file": [{"path": "$WORK/config/livekit/livekit.env", "required": false}]},
  "headscale": {"volumes": [{"type": "bind", "source": "$WORK/config/headscale", "target": "/etc/headscale"}]},
  "headplane": {"volumes": [{"type": "bind", "source": "$WORK/config/headscale", "target": "/etc/headscale"}]},
  "qbittorrent": {"network_mode": "service:gluetun"},
  "kapowarr": {"network_mode": "service:gluetun"}
}}
EOF
}
write_fixture

cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    "compose config --format json --no-env-resolution")
        echo render >>"$RENDERS"
        cat "$FIXTURE" ;;
    "compose config --services")
        echo render >>"$RENDERS"
        printf '%s\n' $ENABLED_SERVICES ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

# Not `all`, so the enablement question reaches the stub's --services answer.
printf 'COMPOSE_PROFILES=kavita,ntfy\n' >"$WORK/.env"

export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid

# Every commit below may start `git maintenance run --auto`, which detaches by
# default and can still be writing into .git when the EXIT trap removes $WORK:
# `rm -rf` then fails on a directory that refilled under it, and the test exits
# non-zero with every assertion passed (CI, git 2.55).
init_tree() {
    git -C "$1" init -q
    git -C "$1" config maintenance.auto false
    git -C "$1" add -A
    git -C "$1" commit -qm base
}
init_tree "$WORK"

# answer_in <tree> <label> <expected> <path>... : commit the paths as one
# change, ask the tree's copy of the script about that commit, and compare. The
# expected value is the whole stdout with newlines folded to spaces, so ""
# asserts that nothing is recreated - the answer that is right for a host-only
# script and wrong for everything else.
answer_in() {
    _tree="$1"
    _label="$2"
    _want="$3"
    shift 3
    # A comment line, because one of the paths under test is the copy of
    # lib.sh this very script sources: the change has to be visible to git and
    # invisible to everything else.
    for _p in "$@"; do
        mkdir -p "$(dirname "$_tree/$_p")"
        printf '# %s\n' "$(date +%s%N)" >>"$_tree/$_p"
    done
    git -C "$_tree" add -A
    git -C "$_tree" commit -qm "$_label"
    _got="$(env -u COMPOSE_PROFILES /bin/sh "$_tree/scripts/changed-services.sh" HEAD~1 HEAD |
        tr '\n' ' ' | sed 's/ $//')"
    ok "$_label" "$_got" "$_want"
}

answer() {
    answer_in "$WORK" "$@"
}

# --- the conventions ---------------------------------------------------------

answer "a config tree names its own service"       "kavita" config/kavita/settings.json
answer "so does a script prefix"                   "kavita" scripts/kavita-oidc-bootstrap.sh
answer "and both together name it once"            "kavita" \
    config/kavita/settings.json scripts/kavita-oidc-bootstrap.sh

# The longest prefix wins: beszel-agent-*.sh is not beszel's.
answer "the longest service name owns a script"    "beszel-agent" \
    scripts/beszel-agent-pre-start.sh

# --- the couplings the render shows ------------------------------------------

# ntfy.env is an env_file for backrest and uptime-kuma, and env_file values are
# frozen at container creation: a restart keeps the old token.
answer "an env_file drags its readers along" "backrest ntfy uptime-kuma" \
    config/ntfy/ntfy.env

# The env file is gitignored, so a pull only ever shows the hook that writes it.
answer "so does the hook that writes one" "livekit tuwunel" \
    scripts/livekit-pre-start.sh

answer "a config tree another service binds" "headplane headscale" \
    scripts/headscale-pre-start.sh

# qbittorrent and kapowarr run in gluetun's network namespace, which docker
# resolves to a container id at create time.
answer "a shared namespace does too" "gluetun kapowarr qbittorrent" \
    config/gluetun/gluetun.env

# backrest mounts its backup hooks as single files, which pin the inode the
# file had at creation; git replaces a changed file with a new inode.
answer "a bound script recreates the service that runs it" "backrest" scripts/db-backup.sh

# --- the couplings it cannot show --------------------------------------------

# agentgateway-pre-start.sh mints the keys n8n's and openclaw's own pre-start
# hooks copy into their env_files.
answer "a key another hook copies" "agentgateway n8n openclaw" \
    scripts/agentgateway-pre-start.sh

answer "a config tree another service's hook renders" "immich-server" config/immich/config.yaml

# --- nothing to recreate -----------------------------------------------------

answer "host-side tooling touches no container"     "" scripts/lint.sh
answer "nor a file install-system copies to /etc"   "" config/completion/pi-pcloud.bash
answer "nor the sysctl drop-in"                     "" config/sysctl.d/pi-pcloud.conf
answer "nor the journald drop-in"                   "" config/journald/pi-pcloud.conf
: >"$RENDERS"
answer "nor a path outside config/ and scripts/"    "" docs/COMMANDS.md
# Each render loads the whole project, and such a pull needs none.
ok "which is answered without a render"          "$(wc -l <"$RENDERS" | tr -d ' ')" 0
answer "nor a disabled service's own config"        "" config/freshrss/x.php
: >"$RENDERS"
answer "one render answers who reads what"           "kavita" config/kavita/settings.json
ok "  and one more which services run"           "$(wc -l <"$RENDERS" | tr -d ' ')" 2

# /docker-entrypoint-initdb.d/ is read over an empty data directory and never
# again, so recreating postgres for it applies nothing - while `--no-deps`
# leaves every service holding a connection to that database unrestarted through
# the bounce. Exempt by path and not by directory, which the second assertion is
# what proves.
answer "nor a file only a first init reads"         "" \
    config/postgres/init-databases.sh
answer "but the rest of that tree still counts"     "postgres" \
    config/postgres/postgresql.conf

# --- everything ---------------------------------------------------------------
#
# A systemd unit is copied to /etc like the two above, but install-system only
# reloads the definition - it never restarts the unit - so a changed
# ExecStartPre or Environment= would sit loaded and unapplied until the next
# reboot. Only the restart applies it.
#
# The fallback is the whole safety argument: a config nothing recreates is a
# config nothing reads, so a path the convention cannot attribute must answer
# ALL rather than silently answer nothing.

answer "the shared start path answers ALL"   "ALL" scripts/lib.sh
answer "a systemd unit does too"             "ALL" config/systemd/system/pi-pcloud.service
answer "an unowned config tree too"          "ALL" config/notaservice/settings.yaml
answer "a loose file straight under config/" "ALL" config/settings.yaml
answer "a script naming no service"          "ALL" scripts/nothing-owns-this.sh
answer "a script in a subdirectory of it"    "ALL" scripts/helpers/thing.sh

# One unattributable path is enough, however much else in the same pull is
# perfectly attributable.
answer "and one such path outvotes the rest" "ALL" \
    config/kavita/settings.json config/notaservice/settings.yaml

# A render whose paths are not under this checkout (a symlinked project
# directory, a compose release spelling them differently) shows nobody reading
# anything: the couplings would all vanish, so it answers ALL instead.
write_fixture /elsewhere
sed -i "s|$WORK/|/elsewhere/|g" "$FIXTURE"
answer "a render showing no reader at all"   "ALL" config/kavita/settings.json
write_fixture

# --- usage -------------------------------------------------------------------

rc=0
env -u COMPOSE_PROFILES /bin/sh "$WORK/scripts/changed-services.sh" HEAD >/dev/null 2>&1 || rc=$?
ok "one revision is a usage error" "$rc" 1

# --- the real compose files ---------------------------------------------------
#
# The couplings the stack relies on, read off the real render, so a compose
# change that drops one fails here. The copy has no .env, and the cached render
# keeps only the fields read here, so no value is ever on disk. One render,
# served to every question.

REAL="$WORK/real"
mkdir -p "$REAL/bin"
git -C "$REPO_DIR" ls-files -z -- compose.yaml compose config scripts |
    (cd "$REPO_DIR" && xargs -0 cp --parents -t "$REAL")
init_tree "$REAL"
REAL_CACHE="$WORK/real-render.json"
export REAL_DOCKER REAL_CACHE

cat >"$REAL/bin/docker" <<'STUB'
#!/bin/sh
if [ ! -s "$REAL_CACHE" ]; then
    # A relative bind source fails compose 2.38's render, so DATA_LOCATION gets
    # an absolute one. It is never created.
    env -i PATH="$PATH" HOME="$HOME" COMPOSE_PROFILES=all DATA_LOCATION=/nonexistent/changed-services-test \
        "$REAL_DOCKER" compose --env-file /dev/null config --format json --no-env-resolution 2>/dev/null |
        jq '{services: (.services | map_values({env_file, volumes, network_mode}))}' >"$REAL_CACHE"
fi
case "$*" in
    "compose config --format json --no-env-resolution") cat "$REAL_CACHE" ;;
    "compose config --services") jq -r '.services | keys[]' "$REAL_CACHE" ;;
    *) exit 1 ;;
esac
STUB
chmod +x "$REAL/bin/docker"

real() {
    PATH="$REAL/bin:$PATH" answer_in "$REAL" "$@"
}

if [ -z "$REAL_DOCKER" ]; then
    ok "docker is installed, for the real render" "" "docker"
else
    real "real: ntfy.env's readers"              "backrest ntfy uptime-kuma" scripts/ntfy-pre-start.sh
    real "real: n8n.env's"                       "n8n n8n-runners" scripts/n8n-pre-start.sh
    real "real: livekit.env's"                   "livekit tuwunel" scripts/livekit-pre-start.sh
    real "real: config/headscale's"              "headplane headscale" scripts/headscale-pre-start.sh
    real "real: config/homepage's"               "grafana homepage system-tools" \
        scripts/homepage-pre-start.sh
    real "real: gluetun's network namespace"     "gluetun kapowarr qbittorrent" config/gluetun/x.conf
    real "real: backrest's bound hooks"          "backrest" scripts/db-backup.sh scripts/sqlite-backup.sh
    real "real: agentgateway's copied keys"      "agentgateway n8n openclaw" \
        scripts/agentgateway-pre-start.sh
    real "real: redis's client that never reconnects" "aiometadata redis" config/redis/x.conf
    real "real: the Immich config"               "immich-server" config/immich/config.yaml
fi

finish
