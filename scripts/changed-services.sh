#!/bin/sh
# Which services a range of commits obliges `make update` to recreate.
#
# `docker compose up -d` compares a container's image and its spec, never the
# *contents* of the files bind-mounted into it. So a pull that rewrites
# config/authelia/configuration.yml leaves the running Authelia reading the old
# one, and something has to say so, without taking the whole stack down for one
# changed file.
#
# Two sources, and no metadata of its own: the naming convention says who owns
# a path (config/<service>/, scripts/<service>-*), and the compose render says
# who else reads it (an env_file, a bind mount, a shared network namespace).
# tests/compose-invariants.py fails the build when a file stops following the
# convention. Silence would be the dangerous outcome - a config nothing
# recreates is a config nothing reads - so every unrecognised path answers ALL.
#
# Usage: changed-services.sh <rev-a> <rev-b>
#
# Prints, one per line:
#   ALL          a change no single service owns; recreate everything
#   <service>    recreate exactly this one (already filtered to enabled ones)
# and nothing at all when no running container has to be told about the change.
#
# Host-only, never mounted into a container, so sourcing lib.sh is fine here.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

[ "$#" -eq 2 ] || die "usage: $(basename "$0") <rev-a> <rev-b>"

rev_a="$1"
rev_b="$2"

# --- deliberate exceptions, each with the reason it is not a bug -------------

# config/ subdirectories `make install-system` copies to /etc rather than
# mounting into a container: the sysctl and journald drop-ins and the shell
# completions.
# install-system runs before this and applies both, so there is no container to
# recreate for either.
#
HOST_CONFIG_DIRS='completion journald sysctl.d'

# config/ subdirectories that answer ALL on purpose. install-system copies the
# units too, but all it does there is `daemon-reload` - it never restarts the
# unit - so a changed ExecStartPre or Environment= is loaded and then not
# applied to the instance already running, and would sit unused until the next
# reboot. Only a restart applies it. Spelled out rather than left to the
# fallback, so the answer reads as the decision it is, and so the invariant can
# tell it from a directory nobody has classified yet. It over-restarts for a
# nextcloud-cron.service edit; being one reboot late on how the stack itself
# starts is the worse trade.
ALWAYS_ALL_CONFIG_DIRS='systemd'

# The machinery every hook is built on. A change to one of these can alter any
# rendered config, and the path alone cannot say which - so all of them. lib.sh
# and pilib.py are the shared libraries, run-hooks.sh owns the hook list and its
# order, run-if-enabled.sh gates them, stack-up.sh is the sequence itself.
SHARED_START_PATH='lib.sh pilib.py run-hooks.sh run-if-enabled.sh stack-up.sh'

# Host-side tooling: operator commands, CI helpers, and install-system.sh with
# its two steps. None is mounted into a container, none renders a file a
# container reads, so their contents changing obliges no recreate at all.
#
# rotate-password.sh and rotate-secret.sh do rewrite secrets containers read -
# but only when *run*, and they restart what they touch themselves. Editing
# their code changes nothing about a stack nobody has re-run them on.
# wan-allowlist-sync.sh, openclaw-sync.py and update-check.py are the same
# shape, on a timer.
#
# authelia-ntfy-watch.sh carries a service's name but is not its config: it runs
# on the host as pi-pcloud-authelia-ntfy.service, which `make update` restarts
# itself two lines before calling this. Without the entry, the prefix rule reads
# it as Authelia's and recreates the identity provider for a host watcher.
# uptime-kuma-watchdog.sh is the same case, run fresh by its timer each time,
# and so is headscale-nodes.sh: the operator's command for headscale's CLI, run
# on demand, which the prefix rule would otherwise read as headscale's config.
#
# changed-services.sh is this file. By the time it answers, the pull that
# rewrote it has already happened and the new version is the one running.
#
# bind-sources.py runs before every start, but only creates directories and
# hands them to their owner, which a running container sees without a recreate.
#
# This list exists so those changes stop costing a full restart: without it they
# fall to the ALL fallback below, which is correct but wasteful, and they are
# common. Keeping it honest is tests/compose-invariants.py's job - it fails the
# build on any scripts/ file that is neither owned by a service nor named here.
HOST_ONLY='api-keys.sh authelia-ntfy-watch.sh changed-services.sh check-env.sh
check-secrets.sh configure-kernel-params.sh configure-swap.sh doctor.sh
headscale-nodes.sh image-staleness.py install-system.sh lint.sh pg-major-upgrade.sh pi-pcloud
preflight.sh pull-images.sh ram-usage.sh recovery-kit.sh rotate-password.sh
rotate-secret.sh sarif-merge.py services.sh services-picker.py uninstall.sh
update.sh wan-allowlist-sync.sh openclaw-sync.py uptime-kuma-watchdog.sh
bind-sources.py update-check.py'

# config/ files a container reads only while it initialises for the first time,
# spelled as the path under config/. config/postgres/init-databases.sh is
# mounted into /docker-entrypoint-initdb.d/, which the Postgres entrypoint runs
# over an empty data directory and never again - so on any existing install a
# recreate applies exactly nothing, while `--no-deps` leaves the dozen services
# holding connections to that database unrestarted through the bounce. And it is
# a common pull: AGENTS.md asks for a role in this file with every new
# Postgres-backed service.
#
# A path, not a directory: a real runtime config arriving in config/postgres/
# later must still recreate postgres, so only the one file is exempt.
FIRST_INIT_CONFIG='postgres/init-databases.sh'

# config/<dir> trees owned by a service not named after the directory, spelled
# <dir>:<service>[,<service>]: immich-server-pre-start.sh renders config/immich
# into the file Immich reads. Kept in the same greppable shape as the lists
# above so tests/compose-invariants.py can read every exception from one place.
CONFIG_DIR_ALIASES='immich:immich-server'

# Containers a recreate has to drag along that the render cannot show, spelled
# <service>:<also>[,<also>]. The ones it can show are read off it below.
#
#   - agentgateway-pre-start.sh mints keys that n8n's and openclaw's own
#     pre-start hooks copy into their env_files: neither reads config/agentgateway.
#   - a client that does not reconnect. Authelia, Immich and Nextcloud rebuild
#     their Redis connection when the server comes back; aiometadata's does
#     not, and /health/live never touches the cache - so recreating redis alone
#     leaves it healthy with no cache and no sign-in sessions, which is SSO
#     down with nothing pointing at the pull.
ALSO_RECREATE='agentgateway:n8n,openclaw
redis:aiometadata'

# --- helpers ----------------------------------------------------------------

# in_words <needle> <space-separated list>: 0 when the list holds it exactly.
# Word splitting the list is the parse, as in run-hooks.sh; no entry holds
# whitespace, and a service name could not.
in_words() {
    # shellcheck disable=SC2086 # deliberate word splitting of the list
    for _word in $2; do
        [ "$_word" = "$1" ] && return 0
    done
    return 1
}

# The service a config/ directory belongs to, or the empty string for one no
# service reads. May name several.
#
# `if`, not `in_words ... && printf`: an AND-list is exempt from set -e, but the
# status it leaves is the one the `owners=$(...)` assignment below inherits, and
# a failed assignment is not exempt. Written the short way, this aborted the
# whole script on the first config/ directory naming no service - the case that
# has to reach the ALL answer.
config_dir_readers() {
    alias_readers "$1" "$CONFIG_DIR_ALIASES" && return 0
    if in_words "$1" "$KNOWN"; then printf '%s' "$1"; fi
}

# The services an alias entry names for <name>; fails when no entry does.
# Usage: alias_readers <name> <aliases>
alias_readers() {
    for _alias in $2; do
        case "$_alias" in
            "$1":*)
                printf '%s' "${_alias#*:}" | tr ',' ' '
                return 0
                ;;
        esac
    done
    return 1
}

# The service a script belongs to, by longest name prefixing it, so
# beszel-agent-bootstrap.py stays beszel-agent's and is not also read as beszel's.
script_owner() {
    _base="$1"
    _owner=""
    for _svc in $KNOWN; do
        case "$_base" in
            "$_svc"-*) [ "${#_svc}" -gt "${#_owner}" ] && _owner="$_svc" ;;
        esac
    done
    printf '%s' "$_owner"
}

# The services the render shows reading <path> or anything under it, through
# an env_file or a bind mount, or joining the network namespace service:<name>.
# A file bound on its own pins the inode it had when the container was created,
# and git replaces a changed file with a new one, so only a recreate shows the
# reader the pulled version.
readers_of() {
    printf '%s\n' "$READS" | awk -v path="$1" '
        $2 == path || index($2, path "/") == 1 { printf " %s", $1 }'
}

# A service plus every container that keeps reading what it wrote when it is
# recreated alone: the readers of its config/ tree (env_file values are frozen
# at creation, so even a restart keeps the old ones), those in its network
# namespace (resolved to a container id at creation), and its ALSO_RECREATE
# entry. Applied to the owner rather than to the path, so a coupling holds
# however the change arrived - through the config tree or through the hook
# that renders into it, whose output is gitignored.
with_coupled() {
    printf '%s' "$1"
    readers_of "config/$1"
    readers_of "service:$1"
    printf ' %s' "$(alias_readers "$1" "$ALSO_RECREATE" || true)"
}

# --- resolve ----------------------------------------------------------------

# No path in this repository contains whitespace, and git quotes one that did,
# which would then match no rule and answer ALL - the safe direction.
changed="$(git -C "$PROJECT_DIR" diff --name-only "$rev_a" "$rev_b" -- config/ scripts/)"

# Before the renders below, each of which loads the whole project: a pull that
# touches neither tree needs none.
[ -n "$changed" ] || exit 0

# Ownership is resolved against every declared service, enablement against the
# selected ones. Two lists, because config/kavita belongs to kavita whether or
# not kavita is running: with one list, disabling a service would silently turn
# its config changes into ALL.
#
# One render of every service, which jq reduces to names and paths before
# anything keeps it: `service <name>`, `<reader> <path>` for a config/ or
# scripts/ file it reads, `<reader> service:<target>` for a network namespace
# it joins. --no-env-resolution, or compose inlines each env_file's values and
# drops its path.
# stderr dropped: compose warns once per unset variable, and `make update` calls
# this before check-env has necessarily been satisfied. An actual failure still
# surfaces, as the empty list the guard below refuses.
# shellcheck disable=SC2016 # a jq program, not a shell expansion
RENDER="$(COMPOSE_PROFILES=all compose config --format json --no-env-resolution 2>/dev/null |
    jq -r --arg root "$PROJECT_DIR/" '
        .services // {} | to_entries[] | .key as $name | .value as $service
        | "service \($name)",
          ([($service.env_file // [])[] | if type == "object" then .path else . end]
           + [($service.volumes // [])[] | select(type == "object" and .type == "bind") | .source]
           | .[] | strings | select(startswith($root)) | .[($root | length):]
           | select(startswith("config/") or startswith("scripts/"))
           | "\($name) \(.)"),
          ($service.network_mode // "" | select(startswith("service:")) | "\($name) \(.)")
    ' 2>/dev/null)" || RENDER=""
KNOWN="$(printf '%s\n' "$RENDER" | sed -n 's/^service //p' | tr '\n' ' ')"
READS="$(printf '%s\n' "$RENDER" | grep -v '^service ' || true)"
ENABLED="$(selected_services | tr '\n' ' ')"

[ -n "$KNOWN" ] || die "docker compose config listed no service"
# A render whose paths are spelled some other way reads as "nobody shares
# anything", the one wrong answer; recreating everything is the safe one.
if ! printf '%s\n' "$READS" | grep -q ' config/'; then
    log_warn "the compose render shows no service reading config/; recreating the whole stack"
    echo ALL
    exit 0
fi

all_owners=""
all_readers=""
for path in $changed; do
    owners=""
    readers=""

    case "$path" in
        config/*/*)
            _rel="${path#config/}"
            in_words "$_rel" "$FIRST_INIT_CONFIG" && continue
            _dir="${_rel%%/*}"
            in_words "$_dir" "$HOST_CONFIG_DIRS" && continue
            in_words "$_dir" "$ALWAYS_ALL_CONFIG_DIRS" && { echo ALL; exit 0; }
            owners="$(config_dir_readers "$_dir")"
            readers="$(readers_of "config/$_dir")"
            ;;
        scripts/*)
            _base="${path#scripts/}"
            case "$_base" in */*) ;; # a subdirectory of scripts/ owns nothing by name
            *)
                in_words "$_base" "$HOST_ONLY" && continue
                in_words "$_base" "$SHARED_START_PATH" && { echo ALL; exit 0; }
                owners="$(script_owner "$_base")"
                readers="$(readers_of "scripts/$_base")"
                ;;
            esac
            ;;
    esac

    # A loose file straight under config/, an unknown directory, a script whose
    # prefix names no service and that none binds: all of them reach a running
    # container in a way this cannot trace, and guessing "nothing" is the one
    # wrong answer.
    if [ -z "$owners$readers" ]; then
        echo ALL
        exit 0
    fi
    all_owners="$all_owners $owners"
    all_readers="$all_readers $readers"
done

# Each owner's couplings once, however many of its files changed.
# shellcheck disable=SC2086 # deliberate word splitting, one name per word
for _owner in $(printf '%s\n' $all_owners | sort -u); do
    all_readers="$all_readers $(with_coupled "$_owner")"
done
targets=""
for _target in $all_readers; do
    in_words "$_target" "$ENABLED" || continue
    targets="$targets $_target"
done

# Sorted and deduplicated: a service with both a config tree and a pre-start
# script appears twice, and `up --force-recreate a a` is an error.
[ -n "$targets" ] || exit 0
# shellcheck disable=SC2086 # deliberate word splitting, one name per line
printf '%s\n' $targets | sort -u
