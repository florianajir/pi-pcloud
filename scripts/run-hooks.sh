#!/bin/sh
# The hook sequence around `docker compose up`, and the only place it is
# declared. scripts/stack-up.sh runs both phases on boot and on `make update`,
# and CI runs the same two against the stack it starts — so neither can keep a
# list of its own and let it rot.
#
# Declared twice, CI's copy had already drifted: it started Prowlarr with no
# config.xml (the first-run wizard, not the External auth a real install gets),
# and ntfy and Uptime Kuma with no ntfy.env at all.
#
# Usage: run-hooks.sh <pre-start|post-start> [blocking|tolerant|keep-going]
#                     [--only "<word> ..."] [--dry-run]
#
# The mode defaults to what the boot path needs, and a caller may override it:
#   pre-start   blocking - nothing should start against a half-written config
#   post-start  tolerant - these need their service answering, and a slow one
#               must not fail the boot; all are idempotent, so the next start
#               picks up whatever was missed
# CI asks for post-start blocking, because there a bootstrap that cannot finish
# is the thing under test rather than a delay to absorb. keep-going runs on past
# a failure like tolerant, then exits 1 and prints the failed hooks on stdout,
# for scripts/services.sh to end its report on; hooks write to stderr.
#
# --only runs just the entries whose gate holds one of the words given, still in
# this file's order and still gated: services.sh passes the services
# `make enable`, `make disable` and `make config` start or reconfigure,
# rotate-secret.sh the mark of the credential it rotated. --dry-run,
# which services.sh passes under its own DRY_RUN=1, names each hook that would
# run instead of running it; an option rather than the variable, so a runner
# that lost it refuses the call instead of running the hooks.
#
# An entry is "script.sh", or "service:script.sh" to gate it on that optional
# service being selected in COMPOSE_PROFILES. It may name several, comma-
# separated, for a service more than one profile starts - agentgateway runs
# whenever open-webui does, so its hook has to too.
#
# A gate word starting with "@" names no service: it marks a hook for --only to
# run. A full start runs the marked hooks like the others.
#   @enable    before an enabled service starts: its OIDC client secret, its
#              Postgres role
#   @change    after any service is enabled or disabled: its widget key, its
#              monitor
#   @tailnet   once headscale-nodes.sh has enrolled the Pi again, as a new node
#   @people    after a change to LLDAP's accounts or groups (make people), and
#              every morning: the hook reads them or the assistant's people, sets
#              something up for each account of its service, which exists from a
#              first sign-in, or hands on a key one of these hooks minted
#   @<target>  once rotate-secret.sh has rotated that target: the hook copies
#              the credential where a consumer reads it
#
# The extension is load-bearing: lib.sh's run_script picks python3 for a .py
# and sh for everything else, so a hook that changes language changes its
# entry here and nothing else.
#
# Host-only, never mounted into a container, so sourcing lib.sh is fine here.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

phase="${1:-}"
case "$phase" in
    pre-start) mode=blocking ;;
    post-start) mode=tolerant ;;
    *) die "usage: $(basename "$0") <pre-start|post-start> [blocking|tolerant|keep-going] [--only \"<word> ...\"] [--dry-run]" ;;
esac
shift

case "${1:-}" in
    "" | --*) ;;
    blocking | tolerant | keep-going)
        mode="$1"
        shift
        ;;
    *) die "mode must be keep-going, blocking or tolerant (got: $1)" ;;
esac

only=""
dry_run=no
while [ "$#" -gt 0 ]; do
    case "$1" in
        --only)
            [ -n "${2:-}" ] || die "--only takes the words to run the hooks of"
            only="$2"
            shift 2
            ;;
        --dry-run)
            dry_run=yes
            shift
            ;;
        *) die "unexpected argument: $1" ;;
    esac
done

# --- The sequence ---

# bind-sources.py first: the hooks after it write into the directories it
# creates.
# redis-pre-start.sh before authelia-pre-start.sh: the latter restarts Authelia
# when configuration.yml changes, and that config carries the Redis password.
# homepage-pre-start.sh and immich-server-pre-start.sh after it too: each
# reads the OIDC client secret that one generates. postgres-pre-start.sh before
# lldap-pre-start.sh and vaultwarden-pre-start.sh, which build their connection strings from the role
# passwords the former writes, and before paperless-pre-start.py, which copies
# one.
# No comments inside the list - it is word-split, so a '#' there is an entry,
# not a comment.
PRE_START_HOOKS='
@enable:bind-sources.py
redis-pre-start.sh
@enable:authelia-pre-start.sh
homepage-pre-start.sh
immich-server:immich-server-pre-start.sh
headscale-pre-start.sh
postgres-pre-start.sh
@postgres-roles:lldap-pre-start.sh
backrest-pre-start.sh
ntfy-pre-start.sh
vaultwarden,@postgres-roles:vaultwarden-pre-start.sh
freshrss:freshrss-pre-start.sh
searxng,open-webui,openclaw:searxng-pre-start.sh
trilium:trilium-pre-start.sh
tuwunel,openclaw:tuwunel-pre-start.sh
element,tuwunel,openclaw:element-pre-start.sh
livekit,tuwunel,openclaw:livekit-pre-start.sh
qbittorrent:qbittorrent-pre-start.sh
prowlarr:prowlarr-pre-start.sh
shelfmark,@ntfy,@qbittorrent:shelfmark-pre-start.sh
lidarr:lidarr-pre-start.sh
digarr:digarr-pre-start.sh
paperless,@postgres-roles,@redis-auth:paperless-pre-start.py
llama-cpp:llama-cpp-pre-start.sh
agentgateway,open-webui,openclaw:agentgateway-pre-start.sh
openclaw:openclaw-pre-start.py
aiostreams:aiostreams-pre-start.sh
aiometadata,@redis-auth:aiometadata-pre-start.sh
n8n,n8n-runners:n8n-pre-start.sh
'

# lldap-bootstrap.py before headscale-policy-bootstrap.py and
# openclaw-bootstrap.py, which read the members of the group it fills, and before
# nextcloud-groups-bootstrap.py, which copies that group to Nextcloud for
# openclaw-bootstrap.py to share a calendar with its members.
# headscale-init.sh before headscale-policy-bootstrap.py too: it creates an
# account the policy names.
# nextcloud-acl-bootstrap.sh before nextcloud-oidc-bootstrap.sh, which lets the
# first person in: what Nextcloud lists before the ACL stays impossible to move
# or delete there until its folder changes.
# lidarr-bootstrap.py after prowlarr-bootstrap.sh and qbittorrent-bootstrap.sh:
# it registers Lidarr in the one and the other in Lidarr.
# shelfmark-settings-bootstrap.sh after audiobookshelf-bootstrap.sh, whose key
# creates the account Shelfmark reads Audiobookshelf with.
# immich-server-bootstrap.py after openclaw-bootstrap.py, which caches the
# people it mints keys for, and before openclaw-morning-photos-bootstrap.py,
# which gives whoever has a key their morning job. paperless-bootstrap.py after
# openclaw-bootstrap.py too, for the same people list. yuvomi-bootstrap.py after
# those whose service it connects: openclaw-bootstrap.py creates the Family
# calendar and tasks. grafana-bootstrap.sh last: it restarts Grafana for the keys
# the hooks before it wrote.
# postgres-bootstrap.sh is @enable although it runs after the start here: a
# service enabled later finds Postgres already up, and its container could only
# crash-loop until the hook has created its role.
POST_START_HOOKS='
@enable:postgres-bootstrap.sh
@people:lldap-bootstrap.py
headscale-init.sh
@people:headscale-policy-bootstrap.py
@tailnet:tailscale-post-start.sh
beszel,beszel-agent,@people,@ntfy,@s3-keys:beszel-agent-bootstrap.py
dockhand,@ntfy:dockhand-oidc-bootstrap.py
nextcloud:nextcloud-acl-bootstrap.sh
nextcloud:nextcloud-oidc-bootstrap.sh
nextcloud,@people:nextcloud-groups-bootstrap.py
forgejo:forgejo-oidc-bootstrap.sh
pihole-bootstrap.sh
qbittorrent,@ntfy:qbittorrent-bootstrap.sh
prowlarr,@ntfy,@qbittorrent:prowlarr-bootstrap.sh
kapowarr,@qbittorrent:kapowarr-bootstrap.sh
lidarr,@qbittorrent:lidarr-bootstrap.py
uptime-kuma,@change,@ntfy:uptime-kuma-bootstrap.sh
kavita:kavita-oidc-bootstrap.sh
kavita:kavita-library-bootstrap.sh
audiobookshelf:audiobookshelf-bootstrap.sh
shelfmark:shelfmark-settings-bootstrap.sh
navidrome:navidrome-bootstrap.py
trackhop,@people:trackhop-bootstrap.py
digarr,@people:digarr-bootstrap.py
open-webui:open-webui-bootstrap.sh
trilium:trilium-bootstrap.sh
openclaw,@people:openclaw-bootstrap.py
immich-server,@people:immich-server-bootstrap.py
openclaw,@people:openclaw-morning-photos-bootstrap.py
paperless,@people:paperless-bootstrap.py
yuvomi,@people:yuvomi-bootstrap.py
changedetection,@ntfy:changedetection-bootstrap.sh
freshrss:freshrss-bootstrap.sh
n8n,n8n-runners:n8n-bootstrap.py
@change,@tailnet,@backrest-auth,@qbittorrent:homepage-widgets-bootstrap.sh
grafana,@change,@tailnet,@people:grafana-bootstrap.sh
'

# --- Running them ---

failed=""

# Reads $mode — the `-` prefix the systemd unit's Exec* lines used to carry,
# now carried by which phase a hook is in and what the caller asked for.
# Usage: hook_problem <script> <what went wrong>
hook_problem() {
    [ "$mode" != blocking ] || die "$1 $2"
    log_warn "$1 $2 (continuing)"
    failed="$failed $1"
}

case "$phase" in
    pre-start) list="$PRE_START_HOOKS" ;;
    post-start) list="$POST_START_HOOKS" ;;
esac

# Word splitting on the list is the parse; no entry contains whitespace.
# shellcheck disable=SC2086
for entry in $list; do
    gate=""
    script="$entry"
    case "$entry" in
        *:*)
            gate="${entry%%:*}"
            script="${entry#*:}"
            ;;
    esac
    # gated_on: the services the gate names, comma-separated as
    # run-if-enabled.sh takes them; picked: whether --only names one of its words.
    gated_on=""
    picked=no
    IFS=,
    for word in $gate; do
        case " $only " in
            *" $word "*) picked=yes ;;
        esac
        case "$word" in
            @*) ;;
            *) gated_on="${gated_on:+$gated_on,}$word" ;;
        esac
    done
    unset IFS
    [ -z "$only" ] || [ "$picked" = yes ] || continue

    # Gate before the script is looked at: the unit's `run-if-enabled.sh <svc>
    # <cmd>` returned 0 for a disabled service without ever reaching it.
    if [ -n "$gated_on" ] && ! service_enabled "$gated_on"; then
        log_debug "$script skipped ($gated_on disabled)"
        continue
    fi

    if [ ! -f "$SCRIPT_DIR/$script" ]; then
        hook_problem "$script" "is missing"
        continue
    fi

    if [ "$dry_run" = yes ]; then
        echo "DRY-RUN: $script" >&2
        continue
    fi

    started="$(date +%s)"
    run_script "$script" >&2 || hook_problem "$script" failed
    log_debug "$script took $(($(date +%s) - started))s"
done

if [ "$mode" = keep-going ] && [ -n "$failed" ]; then
    echo "${failed# }"
    exit 1
fi
