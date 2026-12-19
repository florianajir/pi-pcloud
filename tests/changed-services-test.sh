#!/bin/sh
# Tests for scripts/changed-services.sh, which decides what `make update` does
# with a pull: recreate one container, recreate a few, or take all 46 down.
#
# Both wrong answers are expensive and only one of them is loud. Naming too much
# costs a restart nobody needed; naming too little leaves a service reading the
# config the pull replaced, with nothing on the host to say so. So the
# conventions are asserted here in both directions, against the real exception
# lists in the script.
#
# Everything runs against a throwaway git repository with a stub `docker` on
# PATH, so no container, no compose render and no host change. Run with
# `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
SCRIPT="$REPO_DIR/scripts/changed-services.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

# The compose render, stubbed: `all` is the ownership list (every declared
# service), anything else is the enablement one. They differ on purpose, the
# way a real host differs: freshrss stands for a service the operator turned
# off.
ALL_SERVICES='traefik kavita ntfy backrest uptime-kuma immich-server
immich-machine-learning gluetun qbittorrent kapowarr beszel beszel-agent
postgres tuwunel livekit agentgateway n8n openclaw freshrss'
ENABLED_SERVICES='traefik kavita ntfy backrest uptime-kuma immich-server
immich-machine-learning gluetun qbittorrent kapowarr beszel beszel-agent
postgres tuwunel livekit agentgateway n8n openclaw'
RENDERS="$WORK/renders"
export ALL_SERVICES ENABLED_SERVICES RENDERS

mkdir -p "$WORK/scripts" "$WORK/bin"
cp "$SCRIPT" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"

cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
if [ "$1" = compose ] && [ "$2" = config ] && [ "$3" = --services ]; then
    echo render >>"$RENDERS"
    case "${COMPOSE_PROFILES:-}" in
        all) printf '%s\n' $ALL_SERVICES ;;
        *) printf '%s\n' $ENABLED_SERVICES ;;
    esac
    exit 0
fi
exit 0
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

# Not `all`, or the stub could not tell the two questions apart.
printf 'COMPOSE_PROFILES=kavita,ntfy\n' >"$WORK/.env"

export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid
git -C "$WORK" init -q
# Every commit below may start `git maintenance run --auto`, which detaches by
# default and can still be writing into .git when the EXIT trap removes $WORK:
# `rm -rf` then fails on a directory that refilled under it, and the test exits
# non-zero with every assertion passed (CI, git 2.55).
git -C "$WORK" config maintenance.auto false
git -C "$WORK" add -A
git -C "$WORK" commit -qm base

# answer <label> <expected> <path>... : commit the paths as one change, ask the
# script about that commit, and compare. The expected value is the whole stdout
# with newlines folded to spaces, so "" asserts that nothing is recreated - the
# answer that is right for a host-only script and wrong for everything else.
answer() {
    _label="$1"
    _want="$2"
    shift 2
    # A comment line, because one of the paths under test is the copy of
    # lib.sh this very script sources: the change has to be visible to git and
    # invisible to everything else.
    for _p in "$@"; do
        mkdir -p "$(dirname "$WORK/$_p")"
        printf '# %s\n' "$(date +%s%N)" >>"$WORK/$_p"
    done
    git -C "$WORK" add -A
    git -C "$WORK" commit -qm "$_label"
    _got="$(env -u COMPOSE_PROFILES /bin/sh "$WORK/scripts/changed-services.sh" HEAD~1 HEAD |
        tr '\n' ' ' | sed 's/ $//')"
    ok "$_label" "$_got" "$_want"
}

# --- the conventions ---------------------------------------------------------

answer "a config tree names its own service"       "kavita" config/kavita/settings.json
answer "so does a script prefix"                   "kavita" scripts/kavita-oidc-bootstrap.sh
answer "and both together name it once"            "kavita" \
    config/kavita/settings.json scripts/kavita-oidc-bootstrap.sh

# The longest prefix wins: beszel-agent-*.sh is not beszel's.
answer "the longest service name owns a script"    "beszel-agent" \
    scripts/beszel-agent-pre-start.sh

# --- the couplings -----------------------------------------------------------

# ntfy.env is an env_file for backrest and uptime-kuma, and env_file values are
# frozen at container creation: a restart keeps the old token.
answer "an env_file drags its readers along" "backrest ntfy uptime-kuma" \
    config/ntfy/ntfy.env

# The env file is gitignored, so a pull only ever shows the hook that writes it.
answer "so does the hook that writes one" "livekit tuwunel" \
    scripts/livekit-pre-start.sh

# agentgateway-pre-start.sh mints the keys n8n's and openclaw's own pre-start
# hooks copy into their env_files.
answer "so does a key another hook copies" "agentgateway n8n openclaw" \
    scripts/agentgateway-pre-start.sh

# qbittorrent and kapowarr run in gluetun's network namespace, which docker
# resolves to a container id at create time.
answer "a shared namespace does too" "gluetun kapowarr qbittorrent" \
    config/gluetun/gluetun.env

answer "a config tree read under another name" \
    "immich-machine-learning immich-server" config/immich/config.yaml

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

# /docker-entrypoint-initdb.d/ is read over an empty data directory and never
# again, so recreating postgres for it applies nothing - while `--no-deps`
# leaves every service holding a connection to that database unrestarted through
# the bounce. Exempt by path and not by directory, which the second assertion is
# what proves.
answer "nor a file only a first init reads"         "" \
    config/postgres/init-databases.sh
answer "but the rest of that tree still counts"     "postgres" \
    config/postgres/postgresql.conf

# backrest mounts its backup hooks as single files, which pin the inode the
# file had at creation; git replaces a changed file with a new inode. Only a
# recreate shows backrest the pulled hook.
answer "a backup hook recreates the backrest that runs it" "backrest" scripts/db-backup.sh
answer "and so does the other one"                      "backrest" scripts/sqlite-backup.sh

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

# --- usage -------------------------------------------------------------------

rc=0
env -u COMPOSE_PROFILES /bin/sh "$WORK/scripts/changed-services.sh" HEAD >/dev/null 2>&1 || rc=$?
ok "one revision is a usage error" "$rc" 1

finish
