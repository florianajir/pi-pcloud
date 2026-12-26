#!/bin/sh
# Tests for scripts/stack-up.sh, the start sequence shared by the systemd unit
# and `make update`, and for scripts/run-hooks.sh, which declares the hooks that
# sequence runs. CI runs the same two phases against the stack it starts, so the
# list has to have exactly one home.
#
# Everything runs against a throwaway copy of the scripts with stub hooks and a
# stub `docker` on PATH, so no container, no systemd and no host change.
# Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
SCRIPT="$REPO_DIR/scripts/stack-up.sh"
HOOKS="$REPO_DIR/scripts/run-hooks.sh"
UNIT="$REPO_DIR/config/systemd/system/pi-pcloud.service"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

# The entries run-hooks.sh declares, in order: "script.sh", "service:script.sh",
# or "service,service:script.sh" for a hook whose service is started by more
# than one profile. The extension is part of the entry: lib.sh's run_script
# reads it to pick sh or python3, so a hook that changed language while keeping
# its old suffix here would be handed to the wrong interpreter.
hook_entries() {
    grep -oE '^[a-z0-9,@-]*:?[a-z0-9-]+\.(sh|py)$' "$HOOKS"
}

# One stub per declared hook, announcing itself so the run is a transcript. Each
# is written in the language its extension claims, or the dispatch under test is
# never exercised.
write_stubs() {
    hook_entries | sed 's/.*://' | sort -u | while read -r name; do
        case "$name" in
            *.py) printf '#!/usr/bin/env python3\nprint("HOOK %s")\n' "$name" ;;
            *) printf '#!/bin/sh\necho "HOOK %s"\n' "$name" ;;
        esac >"$WORK/scripts/$name"
    done
}

# --- the sequence is complete -----------------------------------------------
#
# The drift this file exists to catch: a hook script sitting in scripts/ that
# nothing in the sequence runs. By filename convention, so a service added
# later is covered without touching this test.

declared="$(hook_entries | sed 's/.*://' | sort -u)"
for path in "$REPO_DIR"/scripts/*-pre-start.sh "$REPO_DIR"/scripts/*-pre-start.py \
             "$REPO_DIR"/scripts/*-bootstrap.sh "$REPO_DIR"/scripts/*-bootstrap.py; do
    name="$(basename "$path")"

    # A .py that runs somewhere other than the host is declared through its
    # sibling wrapper instead: uptime-kuma's goes into a throwaway container and
    # kapowarr's into Kapowarr itself (gluetun's namespace), so the entry in
    # run-hooks.sh is the .sh that performs that hand-off. Same-stem only, so a
    # .py with no wrapper at all is still caught.
    case "$name" in
        *.py) wrapper="${name%.py}.sh" ;;
        *) wrapper="" ;;
    esac

    if printf '%s\n' "$declared" | grep -qxF -e "$name" ${wrapper:+-e "$wrapper"}; then
        passed
    else
        failed "$name is in scripts/ but run-hooks.sh never runs it"
    fi
done

# --- a generated file is handed back to the project owner --------------------
#
# The systemd unit runs these as root, so a file a hook generates lands
# root:root 0600. The next non-root `make update` then dies inside the blocking
# pre-start phase reading its own secret, and a non-root `docker compose up`
# cannot read an env_file it just wrote - `required: false` covers a missing
# file, not an unreadable one. Three hooks shipped without the handback before
# this was checked, so it is checked rather than remembered.
#
# The host-path writers are the signal: safe_chmod to 06xx, and
# write_file_atomic, whose mkstemp file is 0600. A bootstrap that writes inside
# a container (shelfmark's, through `docker exec`) chowns to the service's own
# uid instead and must not appear here; hand_to_gateway does the same for
# OpenClaw's uid.
for path in "$REPO_DIR"/scripts/*-pre-start.sh "$REPO_DIR"/scripts/*-pre-start.py \
             "$REPO_DIR"/scripts/*bootstrap.sh "$REPO_DIR"/scripts/*bootstrap.py; do
    grep -qE 'write_file_atomic|safe_chmod[ (](0o)?6[0-7][0-7]' "$path" || continue
    check "$(basename "$path") writes a 0600 file and never calls fix_ownership" \
        grep -qE 'fix_ownership|hand_to_gateway' "$path"
done

# --- a file is not replaced because it could not be read ----------------------
#
# lib.sh's read_env_value_from_file answers "" for a value it cannot read, so a
# hook that carries its secrets over from the file it renders would mint them
# again. The signal is one variable both read and written.
for path in "$REPO_DIR"/scripts/*.sh; do
    [ "$(basename "$path")" != lib.sh ] || continue
    for file in $(grep -oE 'read_env_value_from_file "\$\{?[A-Za-z0-9_]+' "$path" | grep -oE '[A-Za-z0-9_]+$' | sort -u); do
        grep -qE "write_(file_atomic|secret_file) \"\\$\{?$file\}?\"" "$path" || continue
        check "$(basename "$path") carries values over from \$$file without refuse_unreadable" \
            grep -qE "refuse_unreadable \"\\$\{?$file\}?\"" "$path"
    done
done

# The agentgateway LLM key is stored bare - 64 hex characters, no prefix - and
# all three sides that present or compare it add `sk-` themselves. compose.yaml
# shipped without it while the hook and the bootstrap had it, so the `strict`
# apiKey policy 401'd every /v1 call and the model picker stayed empty on a
# fresh install. Nothing fails loudly there: the gateway is healthy, Open WebUI
# is healthy, the chat is simply modelless - and OPENAI_API_KEY is
# PersistentConfig, so the wrong value outlives the fix to the environment.
#
# Matched literally, one assertion per side, because that is the point: a
# refactor that moves any of the three should stop here and be re-checked
# against the other two rather than pass on a pattern that still fits.
contains "compose/compose-ai.yaml prefixes the key it hands Open WebUI" \
    "$(grep -o 'OPENAI_API_KEY=[^;]*' "$REPO_DIR/compose/compose-ai.yaml")" \
    'OPENAI_API_KEY=sk-$(cat /run/secrets/agentgateway_llm_key)'
contains "the hook prefixes the key it writes for the gateway" \
    "$(grep -o 'llm_api_key="[^"]*"[^"]*"' "$REPO_DIR/scripts/agentgateway-pre-start.sh")" \
    'llm_api_key="sk-'
contains "the bootstrap prefixes the key it stores in the database" \
    "$(grep -o "printf 'sk-%s'" "$REPO_DIR/scripts/open-webui-bootstrap.sh")" \
    "sk-%s"

# And exactly one home for it: a list left behind in stack-up.sh would be the
# one the boot path used while CI kept running the other.
ok "stack-up.sh declares no hook list of its own" \
    "$(grep -cE '^[a-z0-9,@-]*:?[a-z0-9-]+\.(sh|py)$' "$SCRIPT" || true)" 0

# What Nextcloud lists before the ACL stays impossible to move or delete there,
# and nobody can sign in to it before its OIDC hook.
ok "Nextcloud's ACLs are set after the start, before anyone signs in" \
    "$(sed -n '/^POST_START_HOOKS=/,$s/^nextcloud:\(nextcloud-[a-z]*\)-bootstrap\.sh$/\1/p' "$HOOKS" | paste -sd, -)" \
    "nextcloud-acl,nextcloud-oidc"

# The unit must go through the script, or boot and update drift apart again.
contains "the unit starts the stack through stack-up.sh" \
    "$(grep '^ExecStart=' "$UNIT")" "scripts/stack-up.sh"

# --- a sandbox that runs the real script ------------------------------------

mkdir -p "$WORK/scripts" "$WORK/bin"
cp "$SCRIPT" "$HOOKS" "$REPO_DIR/scripts/lib.sh" "$REPO_DIR/scripts/run-if-enabled.sh" \
    "$REPO_DIR/scripts/services.sh" "$REPO_DIR/scripts/lldap-people.sh" "$WORK/scripts/"

write_stubs

# Announces every call, and fails the next `up` once when the control file
# exists — enough to exercise the fallback without looping.
#
# `docker ps` is answered with one healthy container, or the control file's
# list, and no announcement: await_healthy polls it, an unparseable
# "DOCKER ps ..." line reads as a container that is not running, and the script
# would then wait out its whole health budget on every single run of this file.
# Its arguments are kept, for the filter assertion below. services.sh asks for
# the service names alone, which another control file lists.
#
# Nor is `compose config`, which gives the selection: every word of "DOCKER
# compose config --services" would be a service name.
cat >"$WORK/bin/docker" <<STUB
#!/bin/sh
case "\$*" in
    "ps "*.State*)
        printf '%s\n' "\$*" >"$WORK/ps-args"
        cat "$WORK/unhealthy" 2>/dev/null || echo "traefik running Up 5 minutes (healthy)"
        exit 0
        ;;
    "ps "*)
        cat "$WORK/containers" 2>/dev/null || echo traefik
        exit 0
        ;;
    "compose config "*)
        [ ! -f "$WORK/fail-config" ] || exit 1
        printf 'traefik\nkavita\nagentgateway\nopenclaw\n'
        case "\$*" in *--profiles) echo forgejo ;; esac
        exit 0
        ;;
    "inspect "*" pi-lldap")
        echo "\${LLDAP_HEALTH-healthy}"
        exit 0
        ;;
    "compose stop "* | "compose rm "*)
        echo "\$*" >>"$WORK/removed"
        [ ! -f "$WORK/fail-stop" ] || exit 1
        ;;
esac
echo "DOCKER \$*"
if [ "\$1" = compose ] && [ "\$2" = up ] && [ -f "$WORK/fail-up" ]; then
    cat "$WORK/fail-up"
    rm -f "$WORK/fail-up"
    exit 1
fi
exit 0
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

# run_rc <compose-profiles-line> [args...] : write the .env line ("none" for no
# COMPOSE_PROFILES at all), run the script once — the stub's failure mode is
# one-shot, so a second run would not see it — and leave the output in $out and
# the status in $rc.
run_rc() {
    if [ "$1" = none ]; then
        : >"$WORK/.env"
    else
        printf 'COMPOSE_PROFILES=%s\n' "$1" >"$WORK/.env"
    fi
    shift
    out="$(sh "$WORK/scripts/stack-up.sh" "$@" 2>&1)" && rc=0 || rc=$?
}

# Same, for the cases that only care about the output.
run() {
    run_rc "$@"
    printf '%s\n' "$out"
}

# --- no arguments -----------------------------------------------------------
#
# Refused rather than ignored, so a caller passing an option is told instead of
# silently getting a different start than the unit's.

run_rc all --remove-orphans
ok       "an argument is refused"             "$rc" 1
contains "and named"                          "$out" "takes no arguments"

# --- gating -----------------------------------------------------------------

out="$(run qbittorrent)"
contains "an ungated hook always runs"        "$out" "HOOK authelia-pre-start.sh"
contains "the selected service's hook runs"   "$out" "HOOK qbittorrent-pre-start.sh"
contains "and so does its bootstrap"          "$out" "HOOK qbittorrent-bootstrap.sh"
lacks    "an unselected service is skipped"   "$out" "HOOK prowlarr-pre-start.sh"

# A .py hook is run by python3, not handed to sh: run-hooks.sh invoked every
# entry as `/bin/sh <script>`, which turns a Python bootstrap into a parse error
# on line 1, reported as the hook "failing" with no hint why.
out="$(run beszel-agent)"
contains "a python hook runs under python3"   "$out" "HOOK beszel-agent-bootstrap.py"

# agentgateway carries open-webui's profile as well as its own, so a hook gated
# on its own name alone was skipped on exactly the boots that start it.
out="$(run open-webui)"
contains "a hook gated on two profiles runs on either" "$out" "HOOK agentgateway-pre-start.sh"
lacks    "and still gates an unrelated service"        "$out" "HOOK kavita-oidc-bootstrap.sh"

# No COMPOSE_PROFILES line is core-only too, as in docker compose.
out="$(run none)"
contains "core hooks run with no line"        "$out" "HOOK ntfy-pre-start.sh"
lacks    "no line selects no optional service" "$out" "HOOK prowlarr-pre-start.sh"

# A verbatim .env read hands back the quotes; unstripped, the selection matches
# nothing.
out="$(run '"qbittorrent"')"
contains "a quoted value is unquoted"         "$out" "HOOK qbittorrent-pre-start.sh"
lacks    "and still gates the others"         "$out" "HOOK prowlarr-pre-start.sh"

# Defined but empty is core-only — what docker compose itself does with it.
out="$(run "")"
contains "core hooks still run when empty"    "$out" "HOOK ntfy-pre-start.sh"
lacks    "empty selects no optional service"  "$out" "HOOK kavita-oidc-bootstrap.sh"

# --- ordering and the compose call ------------------------------------------

# --remove-orphans is the script's own, so both callers get the same start.
out="$(run all)"
contains "compose is asked to start the stack" "$out" "DOCKER compose up -d --remove-orphans"

# Configuration is rendered before anything starts, bootstraps only after.
order="$(printf '%s\n' "$out" | grep -nE 'HOOK authelia-pre-start|DOCKER compose up|HOOK homepage-widgets')"
ok "pre-start, then up, then bootstrap" \
    "$(printf '%s\n' "$order" | sed 's/^[0-9]*://' | cut -d' ' -f1-2 | tr '\n' '|')" \
    "HOOK authelia-pre-start.sh|DOCKER compose|HOOK homepage-widgets-bootstrap.sh|"

# --- the health report ------------------------------------------------------
#
# It only observes. `compose up --wait` would have been the short way to write
# it, and it exits non-zero on a slow healthcheck - under systemd a failed
# ExecStart is followed by ExecStop, `docker compose down`, so one flaky service
# would take the whole stack down at boot. These two assertions are the reason
# it is a poll and a warning instead.

printf 'kavita running Up 3 seconds (health: starting)\ntraefik running Up 3 minutes (healthy)\n' >"$WORK/unhealthy"
HEALTH_TIMEOUT=2 HEALTH_INTERVAL=1 run_rc all
ok       "an unhealthy container does not fail the start" "$rc" 0
contains "and it is named"                                "$out" "still not healthy"
# The warning line on its own, not the whole transcript: every hook stub
# announces itself, so "kavita" is in $out through HOOK kavita-oidc-bootstrap.sh
# whether or not await_healthy ever named it.
warned="$(printf '%s\n' "$out" | grep 'still not healthy' || true)"
contains "by service"                                     "$warned" "kavita"
lacks    "a healthy one is not"                           "$warned" "traefik"
contains "the bootstraps still run"                       "$out" "HOOK homepage-widgets-bootstrap.sh"
rm -f "$WORK/unhealthy"

# A service the current profiles do not select is not a service that is down,
# although its container stays until the end of the start.
printf 'kapowarr exited Exited (0) 3 months ago\n' >"$WORK/unhealthy"
HEALTH_TIMEOUT=2 HEALTH_INTERVAL=1 run_rc all
lacks    "a disabled service's stopped container is not reported" "$out" "still not healthy"
rm -f "$WORK/unhealthy"

# A container with no healthcheck counts as ready once it is running - the rule
# `compose up --wait` applies too, and 5 of the 46 services declare none.
printf 'agentgateway running Up 3 minutes\n' >"$WORK/unhealthy"
HEALTH_TIMEOUT=2 HEALTH_INTERVAL=1 run_rc all
lacks    "a running container with no healthcheck is ready" "$out" "still not healthy"
rm -f "$WORK/unhealthy"

# `-a` lists containers that started and died, and `exited` is where they stay -
# Docker takes a crashing container through `restarting`, so one reported as
# exited has been stopped by hand or given up on. Polling it cannot change the
# answer, and doing so would add the whole HEALTH_TIMEOUT to every boot and every
# `make update` for as long as a single service is down. The budget here is ten
# minutes: the elapsed figure in the warning is what proves none of it was spent.
# kavita, not kapowarr: this is the *enabled* service that died, which must be
# named. The stub's selection list is what separates the two cases.
printf 'kavita exited Exited (1) 2 minutes ago\n' >"$WORK/unhealthy"
HEALTH_TIMEOUT=600 HEALTH_INTERVAL=30 run_rc all
warned="$(printf '%s\n' "$out" | grep 'still not healthy' || true)"
contains "a container that died is named"                  "$warned" "kavita"
contains "and is not waited on"                            "$warned" "after 0s"
rm -f "$WORK/unhealthy"

# Right after `up`, a project listing no container at all is a daemon or a label
# filter gone wrong, and an empty list would otherwise read as a healthy stack.
: >"$WORK/unhealthy"
HEALTH_TIMEOUT=2 HEALTH_INTERVAL=1 run_rc all
warned="$(printf '%s\n' "$out" | grep 'still not healthy' || true)"
contains "a project with no container is reported"         "$warned" "docker-ps-unavailable"
rm -f "$WORK/unhealthy"
# An assignment prefixing a *function* call outlives the call, so the budget
# would otherwise stay at two seconds for every test written after this one.
unset HEALTH_TIMEOUT HEALTH_INTERVAL

# The poll is `docker ps`, which needs compose's labels to see only this project
# and to leave `compose run` containers out, as `compose ps` does.
ps_args="$(cat "$WORK/ps-args")"
contains "the poll is filtered on the project directory"   "$ps_args" "label=com.docker.compose.project.working_dir=$WORK"
contains "and leaves one-off containers out"               "$ps_args" "label=com.docker.compose.oneoff=False"

# Each render of the selection loads the whole project, so the hooks reuse the
# one stack-up.sh made.
printf '#!/bin/sh\necho "SELECTED=[$SELECTED_SERVICES]"\n' >"$WORK/scripts/homepage-widgets-bootstrap.sh"
out="$(run all)"
contains "the hooks are handed the selection"              "$out" "SELECTED=[traefik kavita agentgateway openclaw ]"
printf '#!/bin/sh\necho "HOOK homepage-widgets-bootstrap.sh"\n' >"$WORK/scripts/homepage-widgets-bootstrap.sh"

# --- a service taken out of COMPOSE_PROFILES by hand -------------------------
#
# Compose keeps its container, so the start removes it. tests/services-test.sh
# covers what is removed and what is not; here, when, and that no failure of it
# reaches systemd, which would answer with `docker compose down`.

printf '#!/bin/sh\nexec "$@"\n' >"$WORK/bin/sudo"
chmod +x "$WORK/bin/sudo"
printf 'print("sync", file=open("%s/removed", "a"))\n' "$WORK" >"$WORK/scripts/openclaw-sync.py"
printf 'traefik\nkavita\nforgejo\n' >"$WORK/containers"

run_rc kavita,agentgateway,openclaw
ok       "a start with a deselected service succeeds" "$rc" 0
ok       "  removes its container alone, the assistant's memory synced first" \
    "$(paste -sd, "$WORK/removed")" "sync,compose stop forgejo,compose rm -f forgejo"
ok       "  naming it, once the bootstraps are done" \
    "$(printf '%s\n' "$out" | grep -oE 'HOOK homepage-widgets|Removing [a-z]+|Stack is up' | paste -sd, -)" \
    "HOOK homepage-widgets,Removing forgejo,Stack is up"

rm -f "$WORK/removed"
: >"$WORK/fail-stop"
run_rc kavita,agentgateway,openclaw
ok       "a removal that fails does not fail the start" "$rc" 0
contains "  it warns instead"             "$out" "could not remove what COMPOSE_PROFILES no longer selects"
rm -f "$WORK/removed" "$WORK/fail-stop"

: >"$WORK/fail-config"
run_rc kavita,agentgateway,openclaw
ok       "nor does a selection compose cannot list" "$rc" 0
check    "  which removes nothing"        test ! -e "$WORK/removed"
rm -f "$WORK/fail-config" "$WORK/containers"

# --- failure semantics ------------------------------------------------------
#
# The `-` prefix the unit used to carry, now expressed by the two lists: a
# pre-start failure must stop the start, a bootstrap failure must not.

printf '#!/bin/sh\nexit 1\n' >"$WORK/scripts/ntfy-pre-start.sh"
run_rc all
ok       "a failed pre-start hook fails the start" "$rc" 1
lacks    "and nothing is started"                  "$out" "DOCKER compose up"
printf '#!/bin/sh\necho "HOOK ntfy-pre-start.sh"\n' >"$WORK/scripts/ntfy-pre-start.sh"

printf '#!/bin/sh\nexit 1\n' >"$WORK/scripts/pihole-bootstrap.sh"
run_rc all
ok       "a failed bootstrap does not fail the start" "$rc" 0
contains "it warns instead"                           "$out" "pihole-bootstrap.sh failed"
contains "and the later bootstraps still run"         "$out" "HOOK homepage-widgets-bootstrap.sh"

# --- a hook that went missing -----------------------------------------------
#
# Same rule as a failure: fatal before the start, a warning after it — and for
# a disabled service, nothing at all, as the unit's gate did.

rm -f "$WORK/scripts/kavita-oidc-bootstrap.sh"
run_rc all
ok       "a missing bootstrap does not fail the start"    "$rc" 0
contains "it is named"                                    "$out" "kavita-oidc-bootstrap.sh is missing"

rm -f "$WORK/scripts/prowlarr-pre-start.sh"
run_rc qbittorrent
ok       "a disabled service's missing hook is ignored"   "$rc" 0
lacks    "and is not reported as missing"                 "$out" "prowlarr-pre-start.sh is missing"
contains "the start goes ahead"                           "$out" "DOCKER compose up"
printf '#!/bin/sh\necho "HOOK prowlarr-pre-start.sh"\n' >"$WORK/scripts/prowlarr-pre-start.sh"

rm -f "$WORK/scripts/backrest-pre-start.sh"
run_rc all
ok       "a missing pre-start hook fails the start"       "$rc" 1
lacks    "and nothing is started either"                  "$out" "DOCKER compose up"
printf '#!/bin/sh\necho "HOOK backrest-pre-start.sh"\n' >"$WORK/scripts/backrest-pre-start.sh"

# --- a network or volume definition that moved ------------------------------
#
# compose cannot apply that in place, so it has to be allowed one down — or an
# update aborts with the images already pulled.

printf 'network pi-web_default was found but has incorrect label\n' >"$WORK/fail-up"
out="$(run all)"
contains "the failure is diagnosed"      "$out" "needs the stack down"
contains "compose is allowed a down"     "$out" "DOCKER compose down --remove-orphans"
ok "and the up is retried after it" \
    "$(printf '%s\n' "$out" | grep -c 'DOCKER compose up -d --remove-orphans')" 2

# Any other failure is a real one and must not be papered over with a restart.
printf 'error: pull access denied for ghcr.io/nope\n' >"$WORK/fail-up"
run_rc all
ok       "an unrelated failure stops the start" "$rc" 1
lacks    "without taking the stack down"        "$out" "DOCKER compose down"

# --- what a caller other than the boot path may ask for ---------------------
#
# CI runs the same two phases, with the bootstraps held to the same standard as
# the pre-starts: there, a bootstrap that cannot finish is the thing under test.

# The cases above left two stubs broken on purpose; put every one of them back,
# so what follows tests run-hooks.sh and not the wreckage of an earlier case.
write_stubs

# run_hooks <compose-profiles> <phase> [mode] : as run_rc, for run-hooks.sh.
run_hooks() {
    printf 'COMPOSE_PROFILES=%s\n' "$1" >"$WORK/.env"
    shift
    out="$(sh "$WORK/scripts/run-hooks.sh" "$@" 2>&1)" && rc=0 || rc=$?
}

run_hooks all pre-start
ok       "the pre-start phase runs on its own"   "$rc" 0
contains "and runs the pre-start hooks"          "$out" "HOOK authelia-pre-start.sh"
lacks    "and only those"                        "$out" "HOOK postgres-bootstrap.sh"

run_hooks all post-start
ok       "the post-start phase runs on its own"  "$rc" 0
contains "and runs the bootstraps"               "$out" "HOOK postgres-bootstrap.sh"
lacks    "and only those"                        "$out" "HOOK authelia-pre-start.sh"

run_hooks all sideways
ok       "an unknown phase is refused"           "$rc" 1
contains "and named"                             "$out" "pre-start|post-start"

run_hooks all post-start sideways
ok       "an unknown mode is refused"            "$rc" 1
contains "and named"                             "$out" "blocking or tolerant"

# The mode the caller asks for wins: the same failing bootstrap that must not
# stop a boot has to fail a CI run.
printf '#!/bin/sh\nexit 1\n' >"$WORK/scripts/pihole-bootstrap.sh"
run_hooks all post-start
ok       "a failed bootstrap is tolerated by default" "$rc" 0
run_hooks all post-start blocking
ok       "and fatal when the caller asks for blocking" "$rc" 1
contains "and named"                                   "$out" "pihole-bootstrap.sh failed"
printf '#!/bin/sh\necho "HOOK pihole-bootstrap.sh"\n' >"$WORK/scripts/pihole-bootstrap.sh"

# A start with nothing to report prints nothing per hook: the hooks a profile
# leaves out and the time each one took are debug, and LOG_LEVEL brings them back.
run_hooks qbittorrent pre-start
lacks    "a disabled hook's skip is debug"       "$out" "prowlarr-pre-start.sh skipped"
lacks    "and so is a hook's duration"           "$out" "qbittorrent-pre-start.sh took"
LOG_LEVEL=debug run_hooks qbittorrent pre-start
contains "LOG_LEVEL=debug shows the skip"        "$out" "prowlarr-pre-start.sh skipped (prowlarr disabled)"
contains "  and the duration"                    "$out" "qbittorrent-pre-start.sh took"

# --- make people ------------------------------------------------------------

# people [LLDAP's health] : the output in $out, the hooks that ran in $hooks.
people() {
    printf 'COMPOSE_PROFILES=all\n' >"$WORK/.env"
    out="$(LLDAP_HEALTH="${1-healthy}" sh "$WORK/scripts/lldap-people.sh" 2>&1)" && rc=0 || rc=$?
    hooks="$(printf '%s\n' "$out" | sed -n 's/^HOOK //p')"
}

people
ok       "make people runs the hooks marked @people, in their order" \
    "$hooks" "$(hook_entries | sed -n 's/.*@people.*://p')"
contains "  the one that closes the VPN among them" "$hooks" "headscale-policy-bootstrap.py"
ok       "  and succeeds"                        "$rc" 0
contains "  saying so"                           "$out" "LLDAP's groups are applied"

printf 'raise SystemExit(1)\n' >"$WORK/scripts/headscale-policy-bootstrap.py"
people
ok       "make people fails with a hook"         "$rc" 1
contains "  and names it"                        "$out" "in part only, see the errors above: headscale-policy-bootstrap.py failed"
contains "  after the ones that follow it"       "$hooks" "openclaw-bootstrap.py"
write_stubs

people unhealthy
ok       "without LLDAP, it stops before any hook waits for it" "$rc:$hooks" "1:"
contains "  and says why"                        "$out" "LLDAP is not running, or not healthy yet"

# --- the roles a later enable needs are read from one list -------------------
#
# postgres-bootstrap.sh creates the role and database of a service that joined
# the stack after the cluster was initialised, and pg-major-upgrade.sh dumps
# every one of them. Both take that list out of config/postgres/init-databases.sh
# through one lib.sh helper rather than keeping a second copy. A rename on either
# side leaves that parse empty - a pass that silently creates nothing, and a
# service that cannot authenticate with no hint why.
services_from_lib="$({
    sed -n '/^postgres_backed_services()/,/^}$/p' "$REPO_DIR/scripts/lib.sh"
    echo postgres_backed_services
} | PROJECT_DIR="$REPO_DIR" sh)"
ok "lib.sh reads the services init-databases.sh declares" \
    "$services_from_lib" \
    "$(sed -n 's/^SERVICES="\([^"]*\)".*/\1/p' "$REPO_DIR/config/postgres/init-databases.sh")"
ok "  and that list is not empty" \
    "$([ -n "$services_from_lib" ] && echo yes || echo no)" yes

# The same file lists the roles with a password of their own, read through one
# lib.sh helper. An empty parse would leave the vault's role on PASSWORD while
# its service and backrest read a file the role never got.
own_from_lib="$({
    sed -n '/^postgres_own_password_roles()/,/^}$/p' "$REPO_DIR/scripts/lib.sh"
    echo postgres_own_password_roles
} | PROJECT_DIR="$REPO_DIR" sh)"
ok "lib.sh reads the roles init-databases.sh gives a password of their own" \
    "$own_from_lib" \
    "$(sed -n 's/^OWN_PASSWORD_SERVICES="\([^"]*\)".*/\1/p' "$REPO_DIR/config/postgres/init-databases.sh")"
contains "  vaultwarden among them" "$own_from_lib" "vaultwarden"

# --- a log level is a function, not a word in the message --------------------
#
# `log "WARNING: ..."` logs at info: LOG_LEVEL=warn hides it, it is not coloured,
# and the journal records it as info. Only the scripts that run where neither
# lib.sh nor pilib.py exists (inside a container) keep markers of their own.
spelled="$(grep -lE '(^|[^_a-z.])log ["'"'"'](WARNING|ERROR):|[^_a-z.]log\(f?["'"'"'](WARNING|ERROR):' \
    "$REPO_DIR"/scripts/*.sh "$REPO_DIR"/scripts/*.py |
    while read -r file; do
        if grep -qE 'lib\.sh"|pilib' "$file"; then basename "$file"; fi
    done)" || true
ok "no script spells its log level in the message" "$spelled" ""

# --- no script redefines a lib.sh function ------------------------------------
#
# A function a script defines after sourcing lib.sh replaces lib.sh's own for
# every lib.sh helper that calls it, with whatever arguments it happens to take.
lib_functions="$(sed -n 's/^\([a-z_][a-z0-9_]*\)() *{.*/\1/p' "$REPO_DIR/scripts/lib.sh")"
shadowed="$(for file in "$REPO_DIR"/scripts/*.sh; do
    [ "${file##*/}" != lib.sh ] && grep -q 'lib\.sh"' "$file" || continue
    sed -n 's/^[[:space:]]*\([a-z_][a-z0-9_]*\)() *{.*/\1/p' "$file" | while read -r name; do
        if printf '%s\n' "$lib_functions" | grep -qx "$name"; then printf '%s:%s ' "${file##*/}" "$name"; fi
    done
done)" || true
ok "no script redefines a lib.sh function" "$shadowed" ""

# --- curl's command line shows no header but a harmless one -------------------
#
# docker_curl, lib.sh's and pilib.py's, keeps every header out of curl's
# arguments, which any local `ps` can read (tests/docker-curl-test.py). Any other
# curl takes one from a file or stdin (`-H @<file>`, `--config -`), unless it is
# listed here because it never holds a credential.
HARMLESS_HEADERS='Content-Type|Priority|Referer|Tags|Title|X-Forwarded-[A-Za-z]+'

# Prints each command of the script on stdin that shows another header; one
# continued over several lines is read as one.
exposed_headers() {
    awk -v harmless="(-H|--header)[ =]+[^ \$@A-Za-z]*(@|($HARMLESS_HEADERS):)" '
        line == "" && /^ *#/ { next }
        { line = line $0 }
        sub(/\\$/, " ", line) { next }
        {
            gsub(/docker_curl[a-z_]*/, "", line)
            gsub(harmless, "", line)
            if (line ~ /curl.*(-H|--header)[ =]+[^ |]/) print line
            line = ""
        }'
}

# Usage: exposes <script text> - yes when exposed_headers finds a header in it
exposes() {
    if [ -n "$(printf '%s\n' "$1" | exposed_headers)" ]; then echo yes; else echo no; fi
}

ok "a key on curl's command line is found" "$(exposes 'docker exec x curl -sS \
    -H "X-Api-Key: $KEY" "$url"')" yes
ok "  whatever the variable holding it" "$(exposes 'curl --header "$header" "$url"')" yes
ok "  or beside a docker_curl" "$(exposes 'docker_curl "$a" | docker exec -i x curl -H "sid: $s" "$b"')" yes
ok "  but not one docker_curl keeps off it" "$(exposes 'docker_curl -H "X-Api-Key: $KEY" "$url"')" no
ok "  nor one read from a file" "$(exposes 'curl -H @/run/header -H "Title: $title" "$url"')" no

exposing="$(for file in "$REPO_DIR"/scripts/*.sh "$REPO_DIR"/scripts/*.py; do
    exposed_headers <"$file" | sed "s|^|${file##*/}: |"
    # In Python, curl's own argument list; pilib.py's is what docker_curl builds.
    if [ "${file##*/}" != pilib.py ] && grep -q '"curl"' "$file"; then
        grep -HE '"(-H|--header)"' "$file" || true
    fi
done)"
ok "no script shows one" "$exposing" ""

finish
