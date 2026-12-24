#!/bin/sh
# Tests for scripts/services.sh, the enable/disable/config front end for the
# COMPOSE_PROFILES selection.
#
# Everything runs against a throwaway copy of the repo's scripts and its real
# compose.yaml, with DRY_RUN=1 and a stub `docker` on PATH, so no container and
# no host change. The real compose.yaml on purpose: the rules under test are
# read out of it (profile lists, the pi-pcloud.* labels), so a fixture would let
# the two drift apart.
# Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

cp -r "$REPO_DIR/scripts" "$WORK/scripts"
cp "$REPO_DIR/compose.yaml" "$WORK/compose.yaml"
cp -r "$REPO_DIR/compose" "$WORK/compose"

# Enough of `docker compose config` for services.sh, answered from the same
# compose/*.yaml the script reads: the declared profiles, and the services a
# selection enables (a service runs when it declares no profile at all, or when
# one of its profiles is selected — which is how gluetun follows qbittorrent).
mkdir -p "$WORK/bin"
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
set -eu
# `docker ps` is what ram-usage.sh asks for the running containers, and it is
# answered only when a test set RAM_STUB_PS. Everywhere else it fails, which is
# how the rest of this suite keeps seeing the unmeasured note.
if [ "${1:-}" = ps ]; then
    [ -n "${RAM_STUB_PS:-}" ] || exit 1
    printf '%s\n' "$RAM_STUB_PS"
    exit 0
fi
[ "${1:-}" = compose ] && shift || exit 1
# `up`, `stop` and `rm` are answered too, for the section that runs without
# DRY_RUN, `up` failing for the service UP_FAILS names; everything else is a
# command these tests never expect to reach a real daemon.
case "${1:-}" in
    config) shift ;;
    up)
        echo "docker compose $*"
        case " $* " in *" ${UP_FAILS:-none} "*) exit 1 ;; esac
        exit 0
        ;;
    stop | rm) exit 0 ;;
    *) exit 1 ;;
esac
# A selection compose refuses, for the case that checks it is put back.
[ "${COMPOSE_PROFILES-}" != refused ] || exit 1
# Another terminal's `make enable`, once prune has read the line.
if [ "${1:-}" = --profiles ] && [ -n "${ENABLED_MEANWHILE:-}" ]; then
    printf 'COMPOSE_PROFILES=%s\n' "$ENABLED_MEANWHILE" >"$ENV_FILE"
fi
awk -v mode="${1:-}" -v selection="${COMPOSE_PROFILES-all}" '
    BEGIN { gsub(/[ \t]*,[ \t]*/, ",", selection) }
    function flush() {
        if (svc == "") return
        if (mode == "--profiles") {
            n = split(list, part, ",")
            for (i = 1; i <= n; i++) if (part[i] != "") print part[i]
        } else if (list == "") {
            print svc
        } else {
            n = split(list, part, ",")
            for (i = 1; i <= n; i++)
                if (part[i] != "" && index("," selection ",", "," part[i] ",")) {
                    print svc
                    break
                }
        }
        svc = ""; list = ""
    }
    /^services:[ \t]*$/ { in_services = 1; next }
    /^[A-Za-z0-9_-]+:/ { flush(); in_services = 0; next }
    !in_services { next }
    /^  [A-Za-z0-9_-]+:[ \t]*$/ {
        flush()
        svc = $0
        gsub(/[ :]/, "", svc)
        next
    }
    /^[ \t]+profiles:/ {
        list = $0
        sub(/^[^[]*\[/, "", list)
        sub(/\].*$/, "", list)
        gsub(/["\t ]/, "", list)
        next
    }
    END { flush() }
' "$PROJECT_DIR"/compose/*.yaml | sort -u
STUB
chmod +x "$WORK/bin/docker"

ENV_FILE="$WORK/.env"
export PROJECT_DIR="$WORK" ENV_FILE
PATH="$WORK/bin:$PATH"
export PATH

# Run a subcommand against a .env holding <selection>; "none" writes no
# COMPOSE_PROFILES line at all.
run_rc() {
    if [ "$1" = none ]; then
        : >"$ENV_FILE"
    else
        printf 'COMPOSE_PROFILES=%s\n' "$1" >"$ENV_FILE"
    fi
    shift
    out="$(DRY_RUN=1 sh "$WORK/scripts/services.sh" "$@" 2>&1)" && rc=0 || rc=$?
}

# The COMPOSE_PROFILES value the run would have written (empty if none).
written() {
    printf '%s\n' "$out" | sed -n 's/^DRY-RUN: would write to .*: COMPOSE_PROFILES=//p' | tail -n1
}

# The hooks a dry run named, in the order it named them.
ran() {
    printf '%s\n' "$1" | sed -nE 's/^DRY-RUN: ([a-z0-9-]+\.(sh|py))$/\1/p'
}

# Every hook run-hooks.sh declares, in the order a boot with everything
# selected runs them.
declared_hooks="$(ran "$(for phase in pre-start post-start; do
    COMPOSE_PROFILES=all sh "$WORK/scripts/run-hooks.sh" "$phase" --dry-run 2>&1
done)")"
# The live section stubs exactly these, so an empty list would run real hooks.
[ -n "$declared_hooks" ] || {
    echo "FAIL run-hooks.sh --dry-run named no hook" >&2
    exit 1
}

# "in order" when a dry run named at least two hooks, in the order run-hooks.sh
# declares them; otherwise the hooks it named, so an empty run cannot pass.
hooks_order() {
    _ran="$(ran "$1")"
    if [ "$(printf '%s\n' "$_ran" | grep -c .)" -ge 2 ] &&
        [ "$_ran" = "$(printf '%s\n' "$declared_hooks" | grep -xF "$_ran")" ]; then
        echo "in order"
    else
        printf '%s\n' "$_ran" | tr '\n' ' '
    fi
}

# --- "all" is expanded to the explicit list ----------------------------------
#
# A disable on a default install writes out what "all" stands for, minus the
# service named.

run_rc all disable kavita
ok       "disable on all succeeds"            "$rc" 0
contains "  keeping the others"               ",$(written)," ",aiostreams,"
lacks    "  and dropping the named service"   ",$(written)," ",kavita,"
contains "  then stopping the container"      "$out" "docker compose stop kavita"

run_rc none enable kavita
ok       "enable with no line succeeds"       "$rc" 0
ok       "  selecting only that service"      "$(written)" "kavita"
contains "  and starts the service"           "$out" "docker compose up -d kavita"
contains "  naming its mem_limit as the ceiling" "$out" "1.0G ceiling · never run on this host"

# Compose starts more than the service named - agentgateway carries open-webui's
# profile - and the dependency's own pre-start hook is what writes the keys its
# entrypoint reads. Asking for `<svc>-pre-start.sh` alone left it unconfigured
# while the command reported success.
run_rc beszel enable open-webui
ok       "enable open-webui succeeds"          "$rc" 0
contains "  and runs the dependency's hook"    "$out" "agentgateway-pre-start.sh"
contains "  starting both"                     "$out" "agentgateway open-webui"

# Hooks run in run-hooks.sh's order, not in the order of the services they
# belong to: OpenClaw starts five services with it, and its render reads what
# the Matrix and gateway hooks declared before it write.
run_rc beszel enable openclaw
ok       "enable openclaw succeeds"            "$rc" 0
ok       "  runs its hooks in run-hooks.sh's order" "$(hooks_order "$out")" "in order"
contains "  the Matrix ones included"          "$out" "DRY-RUN: tuwunel-pre-start.sh"
contains "  and OpenClaw's render"             "$out" "DRY-RUN: openclaw-pre-start.py"

# A hook is picked by its gate, so a service another of its profiles starts runs
# its hooks only if the gate names that profile too (compose-invariants.py's
# GATE check holds every entry to it).
run_rc beszel enable n8n-runners
contains "enable n8n-runners configures the n8n it starts" "$out" "n8n-pre-start.sh"

# Grafana's OIDC client secret is written by authelia-pre-start.sh, not by a
# hook of its own, and compose bind-mounts that one file straight into the
# container with `create_host_path: false`: until the hook has written it, `up`
# refuses to create Grafana. So this asserts the hook runs, and runs before the
# container is created rather than after.
run_rc beszel enable grafana
ok       "enable grafana succeeds"             "$rc" 0
contains "  runs the authelia hook"            "$out" "authelia-pre-start.sh"
contains "  pulling prometheus in with it"     "$out" "grafana"
ok       "  before the container is created" \
    "$(printf '%s\n' "$out" | grep -nE 'authelia-pre-start\.sh|docker compose up -d' \
        | head -n1 | grep -c 'authelia-pre-start')" 1
ok       "  first of all the hooks but the bind sources" \
    "$(ran "$out" | head -n2 | tr '\n' ' ')" "bind-sources.py authelia-pre-start.sh "

# Every optional service's Homepage widget key is minted by homepage's own
# bootstrap rather than the service's, so enabling changedetection without
# running it left its widget unauthenticated until the next full update.
run_rc beszel enable changedetection
ok       "enable changedetection succeeds"      "$rc" 0
contains "  runs its own bootstrap"             "$out" "changedetection-bootstrap.sh"
contains "  and homepage's widget bootstrap"    "$out" "homepage-widgets-bootstrap.sh"
ok "  after the container is started" \
    "$(printf '%s\n' "$out" \
        | grep -nE 'homepage-widgets-bootstrap\.sh|docker compose up -d' \
        | head -n1 | grep -c 'docker compose up -d')" 1
lacks    "  and not Uptime Kuma's, which is off" "$out" "uptime-kuma-bootstrap.sh"
lacks    "  nor Grafana's, which is off too"     "$out" "grafana-bootstrap.sh"

# Grafana reads some of those keys once, at start, so it is restarted onto a
# key minted for the service just enabled.
run_rc beszel,grafana enable changedetection
contains "with Grafana on, its bootstrap reloads the new key" "$out" "grafana-bootstrap.sh"
ok "  once the widget bootstrap has minted it" \
    "$(printf '%s\n' "$out" \
        | grep -nE 'homepage-widgets-bootstrap\.sh|grafana-bootstrap\.sh' \
        | head -n1 | grep -c 'homepage-widgets')" 1

# Uptime Kuma pauses the monitors of services COMPOSE_PROFILES leaves out, so
# the newly enabled one stays paused until its bootstrap reconciles them.
run_rc beszel,uptime-kuma enable changedetection
ok       "enable with Uptime Kuma on succeeds"                "$rc" 0
contains "the monitors are reconciled when Uptime Kuma runs"  "$out" "uptime-kuma-bootstrap.sh"

# ...and exactly once when Uptime Kuma is itself the service being enabled: its
# own post-start hook already ran it, and each run starts a throwaway container.
run_rc beszel,uptime-kuma enable uptime-kuma
ok "its own bootstrap is not run twice" \
    "$(printf '%s\n' "$out" | grep -c 'uptime-kuma-bootstrap\.sh')" 1

# The same reconciliation on the way out: a monitor left active against a
# container that was removed alerts as down until something pauses it, so it is
# paused before the container goes.
run_rc changedetection,uptime-kuma disable changedetection
ok       "disable changedetection succeeds"          "$rc" 0
contains "  reconciles the monitors too"             "$out" "uptime-kuma-bootstrap.sh"
ok "  before the container is stopped" \
    "$(printf '%s\n' "$out" \
        | grep -nE 'uptime-kuma-bootstrap\.sh|docker compose stop' \
        | head -n1 | grep -c 'uptime-kuma-bootstrap')" 1

# Run again once .env no longer names it, the same disable finishes the job: a
# first run that wrote the line and then failed on a hook or the stop left the
# container up, and running the command again is what that failure says to do.
run_rc uptime-kuma disable changedetection
ok       "disable again after the write succeeds"    "$rc" 0
contains "  still reconciling the monitors"          "$out" "uptime-kuma-bootstrap.sh"
contains "  and stopping the container"              "$out" "docker compose stop changedetection"

# A disable stops what only the disabled service's profile started: gluetun
# runs for qbittorrent, agentgateway and searxng for open-webui.
run_rc qbittorrent disable qbittorrent
ok       "disable qbittorrent succeeds"        "$rc" 0
contains "  stopping gluetun with it"          "$out" "docker compose stop gluetun qbittorrent"
run_rc open-webui disable open-webui
contains "disable open-webui stops what it started" "$out" \
    "docker compose stop agentgateway open-webui searxng"

# ...on a second run too, which has no difference left to read them from.
run_rc beszel disable open-webui
contains "  and a second run stops the same"   "$out" \
    "docker compose stop agentgateway open-webui searxng"

# ...and keeps what an enabled service still starts, rather than stopping a
# container another one cannot run without.
run_rc gluetun,qbittorrent disable gluetun
ok       "disable gluetun under qbittorrent succeeds" "$rc" 0
ok       "  taking it out of COMPOSE_PROFILES"  "$(written)" "qbittorrent"
lacks    "  without stopping anything"          "$out" "docker compose stop"
contains "  and says why"                       "$out" "gluetun keeps running"
run_rc qbittorrent disable gluetun
lacks    "  nor on a second run"                "$out" "docker compose stop"
lacks    "  which restarts nothing either"      "$out" "docker compose up"

# An enable applies the service it names even when another profile already
# starts it, so naming it brings back a container that is down.
run_rc qbittorrent enable gluetun
contains "enable gluetun under qbittorrent starts it" "$out" "docker compose up -d gluetun"
run_rc gluetun,qbittorrent enable gluetun
contains "  and again on a second run"         "$out" "docker compose up -d gluetun"

# What ran before cannot be told from a render compose refuses: taken for an
# empty list, every enabled service would count as just started.
run_rc refused enable kavita
ok       "enable stops when compose cannot say what ran before" "$([ "$rc" -ne 0 ] && echo failed)" failed
lacks    "  starting nothing"                  "$out" "docker compose up"
lacks    "  and writing nothing"               "$out" "would write"

# config/postgres/init-databases.sh only runs on a fresh PGDATA, so a
# Postgres-backed service enabled later has no role and cannot authenticate at
# all. Its hook has to run *before* the container it would otherwise leave
# crash-looping - the one place a post-start hook is run early.
run_rc beszel enable freshrss
ok       "enable freshrss succeeds"             "$rc" 0
contains "  runs the postgres hook"             "$out" "postgres-bootstrap.sh"
ok "  before the container is created" \
    "$(printf '%s\n' "$out" \
        | grep -nE 'postgres-bootstrap\.sh|docker compose up -d' \
        | head -n1 | grep -c 'postgres-bootstrap')" 1

# The assistant's memory follows Forgejo: openclaw-sync.py runs the moment
# Forgejo starts or stops, not at the next quarter hour. On the way in, only
# once Forgejo's own bootstrap has it answering; on the way out, while it still
# runs, so what was edited there reaches the volume before it goes.
run_rc openclaw enable forgejo
ok       "enable forgejo with the assistant on succeeds"  "$rc" 0
contains "  hands the memory over to it"                  "$out" "openclaw-sync.py"
ok "  after Forgejo's own bootstrap" \
    "$(printf '%s\n' "$out" \
        | grep -nE 'forgejo-oidc-bootstrap\.sh|openclaw-sync\.py' \
        | head -n1 | grep -c 'forgejo-oidc-bootstrap')" 1

run_rc beszel enable forgejo
lacks    "enable forgejo without the assistant syncs nothing" "$out" "openclaw-sync.py"

run_rc forgejo,openclaw disable forgejo
ok       "disable forgejo with the assistant on succeeds" "$rc" 0
ok "  takes the memory back before Forgejo stops" \
    "$(printf '%s\n' "$out" \
        | grep -nE 'openclaw-sync\.py|docker compose stop' \
        | head -n1 | grep -c 'openclaw-sync')" 1

run_rc forgejo,openclaw,kavita disable kavita
lacks    "another service's change leaves the memory alone" "$out" "openclaw-sync.py"

# A dependent that reads an env_file is recreated once its pre-start hook has
# rewritten it, since the values are frozen at creation, and before its
# bootstrap, which reads them back from the container.
recreates() {
    printf '%s\n' "$out" | sed -nE \
        's/^DRY-RUN: (COMPOSE_PROFILES=[^ ]* )?(docker compose (up -d|stop)|n8n-[a-z-]+\.(sh|py)).*/\2/p' |
        paste -sd, -
}
run_rc n8n enable agentgateway
ok "enable agentgateway hands n8n its credential" "$(recreates)" \
    "docker compose up -d,n8n-pre-start.sh,docker compose up -d,n8n-bootstrap.py"
contains "  recreating n8n alone"              "$out" "docker compose up -d n8n"
run_rc agentgateway,n8n disable agentgateway
ok "disable agentgateway takes it back before the gateway stops" "$(recreates)" \
    "n8n-pre-start.sh,docker compose up -d,n8n-bootstrap.py,docker compose stop"

# The label names the service that starts, whichever profile starts it, and a
# second run of the same command reaches the same dependents.
run_rc n8n enable open-webui
contains "enable open-webui reaches n8n through the gateway it starts" "$out" "docker compose up -d n8n"
run_rc n8n,open-webui enable open-webui
contains "  and again on a second run"         "$out" "docker compose up -d n8n"
run_rc n8n,open-webui,openclaw enable open-webui
lacks    "  but not when the gateway already ran" "$out" "n8n-pre-start.sh"

# The assistant's tools follow maigret through openclaw's pi-pcloud.reconfigure-on
# label: its config is re-rendered, and its bootstrap restarts the gateway onto
# it, the moment maigret starts or stops.
# On the way in once maigret runs; on the way out before it stops, so the tool
# is gone before the service it calls.
run_rc openclaw enable maigret
ok       "enable maigret with the assistant on succeeds"  "$rc" 0
contains "  re-renders the assistant's config"            "$out" "openclaw-pre-start.py"
ok "  once maigret runs" \
    "$(printf '%s\n' "$out" \
        | grep -nE 'docker compose up -d|openclaw-pre-start\.py' \
        | head -n1 | grep -c 'docker compose up')" 1
ok "  then restarts the gateway onto it" \
    "$(printf '%s\n' "$out" \
        | grep -nE 'openclaw-pre-start\.py|openclaw-bootstrap\.py' \
        | head -n1 | grep -c 'openclaw-pre-start')" 1

run_rc beszel enable maigret
lacks    "enable maigret without the assistant renders nothing" "$out" "openclaw-"

run_rc maigret,openclaw disable maigret
ok       "disable maigret with the assistant on succeeds" "$rc" 0
ok "  drops the tool before maigret stops" \
    "$(printf '%s\n' "$out" \
        | grep -nE 'openclaw-bootstrap\.py|docker compose stop' \
        | head -n1 | grep -c 'openclaw-bootstrap')" 1

run_rc maigret,openclaw,kavita disable kavita
lacks    "another service's change leaves the tools alone" "$out" "openclaw-bootstrap.py"

# Nextcloud's tools follow it too, its Family calendar once it can hold one.
run_rc openclaw enable nextcloud
ok "enable nextcloud with the assistant on sets it up after Nextcloud's own bootstrap" \
    "$(ran "$out" | grep -E '^(nextcloud-oidc|openclaw)-bootstrap\.' | paste -sd, -)" \
    "nextcloud-oidc-bootstrap.sh,openclaw-bootstrap.py"

# Voice notes follow parakeet the same way, and spoken replies piper.
run_rc openclaw enable parakeet
contains "enable parakeet with the assistant on re-renders its config" "$out" "openclaw-pre-start.py"
run_rc openclaw enable piper
contains "enable piper with the assistant on re-renders its config" "$out" "openclaw-pre-start.py"

# --- prune: what a hand-edited COMPOSE_PROFILES leaves behind -----------------
#
# stack-up.sh ends every start on it. The containers are what `docker ps` lists,
# the start's selection what SELECTED_SERVICES holds, unset for a run by hand.

# prune <selection> <service...> : with a container for each service.
prune() {
    _selection="$1"
    shift
    RAM_STUB_PS="$(printf '%s\n' "$@")"
    export RAM_STUB_PS
    run_rc "$_selection" prune
    unset RAM_STUB_PS
}

prune openclaw traefik forgejo kavita openclaw
ok       "prune succeeds"                      "$rc" 0
contains "  naming what it removes"            "$out" "Removing forgejo kavita:"
ok "  the assistant's memory synced first, no hook run again" \
    "$(printf '%s\n' "$out" | sed -n 's/^DRY-RUN: //p' | paste -sd, -)" \
    "openclaw-sync.py --strict,docker compose stop forgejo kavita,docker compose rm -f forgejo kavita"

prune kavita forgejo kavita
ok "a Forgejo the assistant does not use goes without a sync" \
    "$(printf '%s\n' "$out" | sed -n 's/^DRY-RUN: //p' | paste -sd, -)" \
    "docker compose stop forgejo,docker compose rm -f forgejo"

# The stub answers every `docker ps` alike: the second line is the state's.
prune openclaw openclaw forgejo forgejo:exited
ok "a Forgejo already stopped, which no sync can reach, goes without one" \
    "$(printf '%s\n' "$out" | sed -n 's/^DRY-RUN: //p' | paste -sd, -)" \
    "docker compose stop forgejo,docker compose rm -f forgejo"

prune kapowarr gluetun kapowarr qbittorrent
contains "a dependency an enabled service still starts stays" "$out" "docker compose stop qbittorrent"
prune kavita gluetun kavita qbittorrent
contains "  and goes with the last one"        "$out" "docker compose stop gluetun qbittorrent"

prune "openclaw, kavita" kavita openclaw forgejo
ok "spaces around a name are no typo" \
    "$(printf '%s\n' "$out" | sed -n 's/^DRY-RUN: docker compose stop //p')" forgejo

prune kavita traefik kavita "" unknown
ok       "a container of no known service stays" "$rc:$out" "0:"

# Everything below would stop services people use if it removed anything.
for selection in "" " " "," "kavitta,openclaw" "openclaw kavita" "openclaw,kavita # a selection"; do
    prune "$selection" kavita openclaw
    ok       "COMPOSE_PROFILES=[$selection] is no failure" "$rc" 0
    contains "  names what stays"              "$out" "what it leaves out stays: kavita"
    lacks    "  and removes nothing"           "$out" "docker compose"
done

prune refused kavita
ok       "a selection compose refuses fails"   "$rc" 1
lacks    "  removing nothing"                  "$out" "docker compose stop"

run_rc openclaw prune
ok       "so does a daemon that lists nothing" "$rc" 1
lacks    "  removing nothing"                  "$out" "docker compose stop"

# `make enable kavita` while a start that did not select it yet still runs.
export SELECTED_SERVICES="traefik openclaw"
prune openclaw,kavita kavita openclaw
ok       "a service enabled during the start stays" "$rc:$out" "0:"
# Each render costs a start seconds on a Pi: this one would fail.
prune refused traefik openclaw
ok       "nothing left over renders nothing"   "$rc:$out" "0:"
unset SELECTED_SERVICES

# The same while prune itself works, which takes it seconds.
export ENABLED_MEANWHILE="openclaw,kavita"
prune openclaw kavita n8n openclaw
ok       "a service enabled during the removal stays" \
    "$(printf '%s\n' "$out" | sed -n 's/^DRY-RUN: docker compose stop //p')" n8n
prune openclaw kavita openclaw
ok       "  and nothing is left to remove"     "$rc:$out" "0:"
unset ENABLED_MEANWHILE

# --- list ------------------------------------------------------------------

run_rc all list
contains "all lists aiostreams as enabled"    "$out" "✅ aiostreams enabled"

# --- the row the picker is handed -------------------------------------------

{
    sed -n '/^compose_rows()/,/^}$/p' "$WORK/scripts/services.sh"
    sed -n '/^observed_mib()/,/^}$/p' "$WORK/scripts/services.sh"
    sed -n '/^config_rows()/,/^}$/p' "$WORK/scripts/services.sh"
    sed -n '/^always_on_ram_mib()/,/^}$/p' "$WORK/scripts/services.sh"
    sed -n '/^always_on_observed_mib()/,/^}$/p' "$WORK/scripts/services.sh"
    # lib.sh is not sourced here, and ram-usage.sh is the only thing these reach
    # for; it reads the cache from PROJECT_DIR, which is $WORK.
    echo 'run_script() { sh "$PROJECT_DIR/scripts/$1" "$2"; }'
    echo '"$@"'
} >"$WORK/rows.sh"
sh "$WORK/rows.sh" config_rows >"$WORK/rows.txt"

# Column 3 is the companion a row nests under, column 4 what it cannot run
# without; column 5 is the mem_limit ceiling in MiB.
ok "config_rows nests a companion under its service" \
    "$(grep -c '^aiometadata::aiostreams::' "$WORK/rows.txt")" 1
ok "  and names what a service needs" \
    "$(grep -c '^qbittorrent:Download::gluetun:' "$WORK/rows.txt")" 1

# --- the memory ceilings -----------------------------------------------------

ok "every optional service carries a ceiling" \
    "$(awk -F: '$5 !~ /^[0-9]+$/ || $5 == 0 { print $1 }' "$WORK/rows.txt" | tr '\n' ' ')" ""
ok "  and so does every always-on one" \
    "$(sh "$WORK/rows.sh" compose_rows | awk -F'|' '$9 == 0 && $8 == 0 { print $4 }' \
        | tr '\n' ' ')" ""

ok "a core service is read but kept off the list" \
    "$(sh "$WORK/rows.sh" compose_rows | awk -F'|' '$4 == "postgres" { print $8, $9 }')" \
    "1536 0"
ok "  while an optional one is on it" \
    "$(sh "$WORK/rows.sh" compose_rows | awk -F'|' '$4 == "kavita" { print $8, $9 }')" \
    "1024 1"
ok "  and postgres never reaches the picker" \
    "$(grep -c '^postgres:' "$WORK/rows.txt")" 0

# --- the measured columns beside them ----------------------------------------
#
# A ceiling is all there is to say about a service until this host has run it
# once. ram-usage.sh files what it saw; config_rows joins it back on, so the
# picker can put a number beside a box that is currently unticked - which is
# the only box anyone needs a number for.

ok "an unmeasured host reports zeroes, not blanks" \
    "$(awk -F: '$6 !~ /^[0-9]+$/ || $7 !~ /^[0-9]+$/ { print $1 }' "$WORK/rows.txt" \
        | tr '\n' ' ')" ""

cat >"$WORK/.ram-observed" <<'OBS'
# service held peak updated-epoch
kavita 330 1024 1700000000
freshrss 94 213 1700000000
OBS
sh "$WORK/rows.sh" config_rows >"$WORK/rows-observed.txt"
ok "a measured service carries what it held and its peak" \
    "$(awk -F: '$1 == "kavita" { print $5, $6, $7 }' "$WORK/rows-observed.txt")" \
    "1024 330 1024"
ok "  and an unmeasured one still carries only its ceiling" \
    "$(awk -F: '$1 == "kapowarr" { print $5, $6, $7 }' "$WORK/rows-observed.txt")" \
    "512 0 0"

# The picker draws two header lines over two different populations, so the
# always-on floor has to be handed over measured as well as declared.
ok "the always-on floor has a measured half" \
    "$(sh "$WORK/rows.sh" always_on_observed_mib)" "0 0"
cat >>"$WORK/.ram-observed" <<'OBS'
postgres 977 1100 1700000000
OBS
ok "  counting the core services and nothing else" \
    "$(sh "$WORK/rows.sh" always_on_observed_mib)" "977 1100"
rm -f "$WORK/.ram-observed"

# The picker lists none of the always-on services, so their ceilings have to
# reach it another way or every total it prints is short by a third.
base_ram="$(sh "$WORK/rows.sh" always_on_ram_mib)"
ok "the always-on total is a number" \
    "$(printf '%s' "$base_ram" | grep -cE '^[0-9]+$')" 1
ok "  larger than the largest core service alone" \
    "$([ "$base_ram" -gt 1536 ] && echo yes || echo "$base_ram")" yes
ok "  and counting no optional service" \
    "$([ "$base_ram" -lt "$(awk -F: '{ t += $5 } END { print t }' "$WORK/rows.txt")" ] \
        && echo yes || echo "$base_ram")" yes

# --- the picker acts on those columns ----------------------------------------
#
# Ticking pulls in what a service needs, unticking drops what needs it, so the
# picker never hands back a selection the stack cannot run.

cat >"$WORK/picker-test.py" <<'PYCASE'
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("picker", sys.argv[1])
picker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(picker)



def load(ticked):
    rows = picker.read_rows(sys.argv[2])
    for row in rows:
        row["on"] = row["service"] in ticked
    return rows


def index(rows, service):
    return [row["service"] for row in rows].index(service)


def ticked(rows):
    return ",".join(row["service"] for row in rows if row["on"])


# Ticking pulls in what the service cannot run without.
rows = load({"aiostreams"})
print("TICK:" + picker.toggle(rows, index(rows, "qbittorrent")) + "|" + ticked(rows))

# Unticking drops its companion, and nothing else.
rows = load({"gluetun", "aiostreams", "aiometadata"})
print("DROP:" + picker.toggle(rows, index(rows, "aiostreams")) + "|" + ticked(rows))

rows = load({"aiostreams"})
picker.set_all(rows, True)
print("ALL:" + ticked(rows))

# The header adds up what is ticked plus the always-on floor it is handed, and
# says which of the three things that is on this host: gluetun, aiostreams and
# aiometadata are 1792 MiB on top of a 1024 MiB floor.
rows = load({"gluetun", "aiostreams", "aiometadata"})
print("RAM:" + picker.ram_line(rows, {"base": 1024, "ram": 8192})[0])
print("KEYS:" + ",".join(
    picker.ram_line(rows, {"base": 1024, "ram": size})[1] for size in (8192, 2048, 512)))

# A ceiling is heavy relative to the host, not in absolute terms: 1 GB is a
# rounding error on 16 GB and a quarter of a 4 GB Pi.
print("HEAVY:" + ",".join(
    str(picker.ram_key(1024, size)) for size in (4096, 8192, 16384)))

# The measured half. The column carries what the service holds over what it may
# take, the second header line totals the ticked set against the same always-on
# floor the ceilings use, and the colour grades the peak once there is one.
rows = load({"gluetun", "aiostreams", "aiometadata"})
view = {"base": 1024, "base_held": 400, "base_peak": 700, "ram": 8192}
print("CELLS:" + ",".join(picker.ram_cell(row) for row in rows))
print("MEASURED:" + str(picker.measured_line(rows, view)))
print("GRADE:" + ",".join(
    str(picker.row_key(row, 4096)) for row in rows if row["service"] == "aiostreams"))
print("CEILING:" + str(picker.ram_key(1024, 4096)))
print("UNMEASURED:" + str(picker.measured_line(load(set()),
    {"base": 1024, "base_held": 0, "base_peak": 0, "ram": 8192})))
PYCASE

# ram and peak disagree on purpose: aiostreams is allowed 1 GB of a 4 GB host -
# a quarter, which is "untick this first" - but has never held more than 900 MB,
# which is not. aiometadata and qbittorrent have no measurement here at all.
cat >"$WORK/picker-rows.txt" <<'ROWS'
gluetun:Download:::256:64:96:on:VPN
qbittorrent:Download::gluetun:512:0:0:off:Torrents
aiostreams:Video:::1024:300:900:on:Streams
aiometadata::aiostreams::512:0:0:on:Addon
ROWS

out="$(python3 "$WORK/picker-test.py" "$WORK/scripts/services-picker.py" "$WORK/picker-rows.txt" 2>&1 || true)"
contains "ticking pulls in what it needs"     "$out" "TICK:also ticked: gluetun|gluetun,qbittorrent,aiostreams"
contains "unticking drops its companion"      "$out" "DROP:also unticked: aiometadata|gluetun"
contains "select-all ticks every box"         "$out" "ALL:gluetun,qbittorrent,aiostreams,aiometadata"
contains "the header sums the ticked ceilings" "$out" "RAM:RAM ceilings 2.8G of 8.0G · 0.3x"
contains "  and grades them against the host"  "$out" "KEYS:ok,warn,over"
contains "  a heavy service is one on a share" "$out" "HEAVY:over,warn,None"
contains "the column pairs held with the ceiling" "$out" \
    "CELLS:64M/256M,512M,300M/1.0G,512M"
contains "the second header totals what was measured" "$out" \
    "MEASURED:measured here 764M held, 1.7G at their peaks · 1 never run here"
contains "a row is graded on its peak once there is one" "$out" "GRADE:warn"
contains "  which its ceiling alone would have overstated" "$out" "CEILING:over"
contains "and an unmeasured selection has no second line" "$out" "UNMEASURED:None"

# --- the ceilings are reported outside the picker too ------------------------
#
# `make config` needs python3 and a terminal; `make services` needs neither, and
# is the only place a host without them can see what its selection costs.

run_rc all list
contains "list reports the RAM ceilings"      "$out" "🧠 RAM ceilings"
contains "  against the host RAM"             "$out" " of "

run_rc beszel list
first="$(printf '%s\n' "$out" | sed -n 's/^🧠 RAM ceilings \([0-9.]*[MG]\).*/\1/p')"
run_rc all list
second="$(printf '%s\n' "$out" | sed -n 's/^🧠 RAM ceilings \([0-9.]*[MG]\).*/\1/p')"
ok "  and a smaller selection is a smaller total" \
    "$(printf '%s\n%s\n' "$first" "$second" | sort -h | head -n1)" "$first"
ok "  counting the ticked services' ceilings" \
    "$([ "$first" != "$second" ] && echo yes || echo "$first = $second")" yes

# --- and give way to what the stack actually holds ---------------------------
#
# The declared total is a near-constant: the shipped selection declares twice
# this host's RAM, holds a quarter of it, and barely moves when one service is
# toggled - so on its own it trains the reader to skip the line. When
# ram-usage.sh can read the cgroups, the measured figure leads and the ceilings
# follow it as context. Everything above this point runs with no `docker ps` to
# answer, which is the other half of the rule.

scope="$WORK/cgroup/system.slice/docker-d15ea5e.scope"
mkdir -p "$scope"
echo 268435456 >"$scope/memory.current"
echo 268435456 >"$scope/memory.peak"
echo 536870912 >"$scope/memory.max"
printf 'low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n' >"$scope/memory.events"
export CGROUP_ROOT="$WORK/cgroup" RAM_STUB_PS="kavita d15ea5e"

run_rc all list
contains "the note leads with what is held"    "$out" "🧠 RAM 256M held by 1 container ·"
contains "  and the ceilings follow as context" "$out" "   ceilings "
lacks "  so the ceiling total is no longer the headline" "$out" "🧠 RAM ceilings"

unset CGROUP_ROOT RAM_STUB_PS

# --- config applies a selection the same way ---------------------------------
#
# Services enabled together run their hooks in run-hooks.sh's order: Lidarr's
# bootstrap registers it in Prowlarr and qBittorrent in it, and Immich's mints
# keys for the people OpenClaw's has listed. `make config` used to run them
# alphabetically.
#
# The picker is a stub ticking what PICK names, and script(1) gives it the
# terminal pick_profiles insists on. It replaces the real picker, which the
# section above has finished with.

cat >"$WORK/scripts/services-picker.py" <<'PICKER'
import os
import sys

with open(sys.argv[2], "w") as picked:
    picked.write(os.environ["PICK"].replace(",", "\n") + "\n")
PICKER

# run_config <selection-before> <selection-picked>
run_config() {
    printf 'COMPOSE_PROFILES=%s\n' "$1" >"$ENV_FILE"
    PICK="$2" SHELL=/bin/sh script -qec \
        "DRY_RUN=1 sh '$WORK/scripts/services.sh' config >'$WORK/config.out' 2>&1" \
        /dev/null </dev/null >/dev/null && rc=0 || rc=$?
    out="$(cat "$WORK/config.out")"
}

run_config beszel beszel,lidarr,prowlarr,qbittorrent
ok       "config enabling the music downloads succeeds" "$rc" 0
contains "  starting them"                     "$out" "up -d gluetun lidarr prowlarr qbittorrent"
ok       "  running their hooks in run-hooks.sh's order" "$(hooks_order "$out")" "in order"
contains "  Prowlarr's among them"            "$out" "DRY-RUN: prowlarr-bootstrap.sh"
contains "  and Lidarr's"                     "$out" "DRY-RUN: lidarr-bootstrap.py"

run_config beszel beszel,immich-server,openclaw
ok       "config enabling Immich and OpenClaw succeeds" "$rc" 0
ok       "  running their hooks in run-hooks.sh's order" "$(hooks_order "$out")" "in order"
contains "  Immich's among them"              "$out" "DRY-RUN: immich-server-bootstrap.py"
contains "  OpenClaw's, which lists the people it mints keys for" "$out" "DRY-RUN: openclaw-bootstrap.py"
contains "  and OpenClaw's photo one"         "$out" "DRY-RUN: openclaw-morning-photos-bootstrap.py"

# One run both starting and stopping: the dependent is re-rendered once the new
# service runs, and drops the old one before it stops.
run_config maigret,openclaw openclaw,piper
ok       "config swapping maigret for piper succeeds" "$rc" 0
contains "  stopping maigret"                  "$out" "docker compose stop maigret"
ok "  after OpenClaw is restarted onto its new tools" \
    "$(printf '%s\n' "$out" | grep -nE 'openclaw-bootstrap\.py|docker compose stop' \
        | head -n1 | grep -c 'openclaw-bootstrap')" 1
ok "  which it renders once piper runs" \
    "$(printf '%s\n' "$out" | grep -nE 'docker compose up -d|openclaw-pre-start\.py' \
        | head -n1 | grep -c 'docker compose up')" 1

# --- the hooks run with the privileges they were written for -----------------
#
# `make config` and `make enable` were the only callers running these hooks
# unprivileged: authelia-pre-start.sh died on "Permission denied" in the
# root-owned secrets directory - after .env had already been rewritten, so the
# service counted as enabled and the next run found nothing left to do.
#
# Runs for real (no DRY_RUN) against stub hooks and a stub `sudo`, replacing
# files in the throwaway tree - so it stays last.

# On stderr, where sudo's own prompt goes: stdout is what keep-going reports on.
cat >"$WORK/bin/sudo" <<'STUB'
#!/bin/sh
echo "ELEVATED: $*" >&2
exec "$@"
STUB
chmod +x "$WORK/bin/sudo"

# Every hook run-hooks.sh declares becomes a stub announcing itself, in the
# language its extension claims.
for name in $declared_hooks; do
    case "$name" in
        *.py) printf '#!/usr/bin/env python3\nprint("HOOK %s")\n' "$name" ;;
        *) printf '#!/bin/sh\necho "HOOK %s"\n' "$name" ;;
    esac >"$WORK/scripts/$name"
done

# Authelia's, exiting with the status the test asks for.
authelia_hook_exiting() {
    cat >"$WORK/scripts/authelia-pre-start.sh" <<STUB
#!/bin/sh
echo "authelia hook ran as uid \$(id -u) with PROJECT_DIR=\$PROJECT_DIR"
echo "authelia hook saw SELECTED_SERVICES=\${SELECTED_SERVICES-unset}"
exit $1
STUB
    chmod +x "$WORK/scripts/authelia-pre-start.sh"
}

written_line() {
    sed -n 's/^COMPOSE_PROFILES=//p' "$ENV_FILE"
}

run_live() {
    printf 'COMPOSE_PROFILES=%s\n' "$1" >"$ENV_FILE"
    shift
    out="$(sh "$WORK/scripts/services.sh" "$@" 2>&1)" && rc=0 || rc=$?
}

authelia_hook_exiting 1
run_live beszel enable kavita
ok       "a failing pre-start hook fails the enable" "$rc" 1
contains "  the hook is given the project paths"    "$out" "PROJECT_DIR=$WORK"
contains "  and the services the selection runs, as stack-up.sh gives them" \
    " $(printf '%s\n' "$out" | sed -n 's/^authelia hook saw SELECTED_SERVICES=//p')" " kavita "
ok       "  and COMPOSE_PROFILES is put back"       "$(written_line)" "beszel"

if [ "$(id -u)" = 0 ]; then
    lacks    "  no sudo when already root"          "$out" "ELEVATED:"
else
    contains "  the hook is elevated"               "$out" "ELEVATED: env PROJECT_DIR=$WORK"
fi

# A selection compose refuses would fail the next boot's `up` as well, so even a
# disable puts the old one back rather than stopping anything.
run_live kavita,refused disable kavita
ok       "a selection compose refuses fails the disable" "$rc" 1
contains "  saying so"                              "$out" "docker compose refuses COMPOSE_PROFILES=refused"
ok       "  with COMPOSE_PROFILES put back"         "$(written_line)" "kavita,refused"

authelia_hook_exiting 0
run_live beszel enable kavita
ok       "a completed enable keeps its .env write"  "$rc" 0
contains "  starting the service"                   "$out" "up -d kavita"
contains "  and leaving it enabled"                 ",$(written_line)," ",kavita,"

# No line to rewrite: nothing may start on a selection the next boot would not find.
: >"$ENV_FILE"
out="$(sh "$WORK/scripts/services.sh" enable kavita 2>&1)" && rc=0 || rc=$?
ok       "a missing COMPOSE_PROFILES line fails the enable" "$rc" 1
contains "  naming the fix"                         "$out" "COMPOSE_PROFILES is missing from $ENV_FILE; add its line"
lacks    "  before anything starts"                 "$out" "up -d"

# --- a failed post-start hook is the last thing the run says -----------------
#
# Post-start hooks are tolerated, so a bootstrap that died half-way used to be
# one warning line in the middle of the output, under a closing "✅ enabled".

kavita_bootstrap_exiting() {
    cat >"$WORK/scripts/kavita-oidc-bootstrap.sh" <<STUB
#!/bin/sh
echo "kavita bootstrap ran"
exit $1
STUB
    chmod +x "$WORK/scripts/kavita-oidc-bootstrap.sh"
}

kavita_bootstrap_exiting 1
run_live beszel enable kavita
ok       "a failing post-start hook fails the enable"  "$rc" 1
contains "  once it has run"                           "$out" "kavita bootstrap ran"
contains "  the hooks after it still running"          "$out" "HOOK kavita-library-bootstrap.sh"
contains "  naming it in the last lines"               "$(printf '%s\n' "$out" | tail -n 2)" \
    "kavita enabled, but these steps failed: kavita-oidc-bootstrap.sh"
lacks    "  without the success tick"                  "$out" "✅ kavita enabled"
contains "  and the service stays enabled"             ",$(written_line)," ",kavita,"

kavita_bootstrap_exiting 0
run_live beszel enable kavita
ok       "a post-start hook that succeeds keeps the enable green" "$rc" 0
contains "  with its tick"                             "$out" "✅ kavita enabled"
lacks    "  and no failure line"                       "$out" "steps failed"

# A dependent that cannot be recreated fails the run without keeping the
# disabled service up. Its hook is told the new selection, while that service
# still runs.
printf '#!/bin/sh\necho "n8n hook saw [$SELECTED_SERVICES]"\n' >"$WORK/scripts/n8n-pre-start.sh"
UP_FAILS=n8n
export UP_FAILS
run_live agentgateway,n8n disable agentgateway
unset UP_FAILS
ok       "a dependent that cannot be recreated fails the disable" "$rc" 1
saw="$(printf '%s\n' "$out" | grep 'n8n hook saw' || true)"
contains "  its hook told what stays enabled"         "$saw" " n8n "
lacks    "  and not what is disabled"                 "$saw" "agentgateway"
contains "  which still stops"                        "$out" "Stopping and removing agentgateway"
contains "  naming what failed"                       "$out" "but these steps failed: docker compose up -d n8n"

# --- run-hooks.sh --only, the runner under all three -------------------------
#
# It runs the entries gated on the words given, still subject to
# COMPOSE_PROFILES. keep-going names the failed ones on stdout, which carries
# nothing else: the hooks write to stderr.

# run_only <compose-profiles> <phase> <mode> <words>: stdout in $out, stderr in
# $err.
run_only() {
    out="$(COMPOSE_PROFILES="$1" sh "$WORK/scripts/run-hooks.sh" "$2" "$3" --only "$4" \
        2>"$WORK/err")" && rc=0 || rc=$?
    err="$(cat "$WORK/err")"
}

run_only kavita post-start keep-going kavita
ok       "--only runs what the gate names"          "$rc" 0
contains "  the service's own bootstraps"           "$err" "HOOK kavita-library-bootstrap.sh"
lacks    "  and no ungated one"                     "$err" "HOOK pihole-bootstrap.sh"
lacks    "  nor a shared one it was not asked for"  "$err" "HOOK homepage-widgets-bootstrap.sh"
ok       "  leaving stdout empty"                   "$out" ""

run_only kavita post-start keep-going @change
contains "an @ word selects the shared hooks"       "$err" "HOOK homepage-widgets-bootstrap.sh"
lacks    "  still gated on their own service"       "$err" "HOOK grafana-bootstrap.sh"
lacks    "  and only those it names"                "$err" "HOOK postgres-bootstrap.sh"

finish
