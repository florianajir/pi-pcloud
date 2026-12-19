#!/bin/sh
# Invariants compose.yaml must hold, checked against the config docker compose
# actually renders - anchors, merge keys, !reset and profiles all resolved, so
# these test what runs rather than what the file looks like.
#
# `docker compose config` never contacts the daemon, so this touches nothing.
# Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

PROFILES="all"

if ! command -v docker >/dev/null 2>&1; then
    printf 'compose-test.sh: docker is required to render compose.yaml\n' >&2
    exit 1
fi

# Piped straight into the checker, never through a shell variable: the render
# inlines the contents of every env_file, so it is a secret until the checker
# has reduced it to the fields the invariants need. Only compose's stderr is
# captured, so a failure can say why without the config being anywhere near it.
render_errors="$(mktemp)"
trap 'rm -f "$render_errors"' EXIT

# --env-file /dev/null so .env is never read: the render is then the same on
# any machine, and one less place a password can come from. That leaves
# ${DATA_LOCATION:-./data} to resolve, and a relative bind source makes
# compose 2.38 (what ubuntu-latest ships) fail, so it gets an absolute value.
# It is never created - `config` resolves paths, it does not touch them. The
# checker gets it too, for BIND to tell what lies under DATA_LOCATION.
#
# --no-interpolate would have kept even more out, but the same compose reads
# the `:-` of a literal ${DATA_LOCATION:-./data} as a volume separator and
# rejects the file: "invalid spec ... too many colons".
data_location=/nonexistent/compose-test
out="$(DATA_LOCATION="$data_location" COMPOSE_PROFILES="$PROFILES" \
    docker compose --env-file /dev/null -f "$REPO_DIR/compose.yaml" \
    config --format json 2>"$render_errors" \
    | DATA_LOCATION="$data_location" python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR")" || {
    printf 'compose-test.sh: could not render compose.yaml\n' >&2
    docker compose version >&2 || true
    sed 's/^/  /' "$render_errors" >&2
    exit 1
}

# Each category is a class of drift, so a failure names every instance rather
# than only the first.
none() {
    _label="$1"
    _prefix="$2"
    _hits="$(printf '%s\n' "$out" | grep "^$_prefix " || true)"
    if [ -z "$_hits" ]; then
        pass=$((pass + 1))
    else
        fail=$((fail + 1))
        printf 'FAIL %s\n' "$_label"
        printf '%s\n' "$_hits" | sed "s/^$_prefix /  /"
    fi
}

# The failure this file exists to catch: authelia once waited on lldap, which
# declared no healthcheck, so it never started and took the services behind it
# with it. Compose reports nothing - the dependency simply never resolves.
none "every service_healthy target declares a healthcheck" HEALTH

# A moving tag makes a rebuild non-reproducible and a rollback impossible.
none "every image is pinned by tag or digest" IMAGE

# A router reachable from the LAN with no middlewares has neither the ip
# allowlist nor forward auth on it.
none "every publicly routed router carries middlewares" ROUTER

# A router with no tls label does not fall over: it inherits the websecure
# entrypoint's certresolver and orders a certificate of its own, one per
# service, instead of being served from the wildcard the stack already holds.
none "every publicly routed router carries a tls label" TLS

# authelia@docker on a host the template names no rule for is a bare 403 for
# everyone, which the routing smoke test misses on a host several routers share.
none "every authelia@docker router's host has an access_control rule" AUTHELIA

# A rule that gates a host no router sends through forward-auth reads as
# protection that is not there.
none "every gating access_control rule serves an authelia@docker router" AUTHRULE

# OpenClaw believes Remote-User from one address only: a renumbered Traefik
# would be refused as an untrusted proxy on every Control UI request.
none "OpenClaw's trusted proxy is Traefik's openclaw_web address" OPENCLAW

# A config tree or a script the naming convention does not cover is answered by
# changed-services.sh with ALL - a full-stack down/up on every `make update`
# that touches it. Correct, and exactly the cost the targeted recreate exists to
# avoid, so the gap is caught here rather than paid on the host forever.
none "every config tree and script resolves to the services reading it" RECREATE

# A hook or timer whose gate leaves out a profile that also starts its container
# is skipped, not failed, on those hosts: the Matrix backup never ran where only
# openclaw brought tuwunel up, nor n8n's hooks where n8n-runners did.
none "every hook and systemd unit gate names each profile that starts its service" GATE

# A hook that pins a compose image a second time keeps that tag forever:
# Dependabot bumps compose files only.
none "no script pins a compose service's image a second time" PIN

# scripts/bind-sources.py creates every bind source compose may create, as a
# directory owned by the user its writers declare: a rendered file has to opt
# out, and writers have to agree.
none "every bind source bind-sources.py creates has one owner and is a directory" BIND

# Adding a Postgres-backed service means adding its role, or it silently uses
# none and the password rotation misses it, and a writable Backrest bind for
# its dumps, or its nightly dump fails.
none "every Postgres-backed service owns a role and a dump directory" POSTGRES

# Homepage opens every HOMEPAGE_FILE_* on each render, so one that no run
# creates throws ENOENT out of the dashboard page itself - which is what an
# optional service that has never started used to leave behind.
none "every HOMEPAGE_FILE_ secret is guaranteed to exist" WIDGET

# Homepage builds a tile from every container with a homepage.* label and logs
# an error, on every page load, for each one missing a name or a group. A
# service without a tile takes its picker text from pi-pcloud.description.
none "every container Homepage discovers is one it can render" DASHBOARD

# The failure that lasted longest: five `deploy: resources: reservations: cpus:`
# tiers across 40 services, all of which compose drops outside swarm. It read as
# policy for months while every container sat at the default cpu.weight.
none "every resource key is one the kernel actually reads" RESOURCE

# The IPv6 allowlist bypass this stack shipped once: a bare "443:443" also binds
# [::], and without an IPv6 address behind it docker-proxy rewrites every client
# source into ALLOW_IP_RANGES.
none "every published port names a host address" PORT

# The socket is root on the host. A service that only reads containers and
# events goes through socket-proxy; the rest are named with their reason.
none "only the services listed in DOCKER_SOCKET mount the Docker socket" SOCKET

# An IPv6 subnet on a shared network reaches gluetun, and the two containers
# sharing its namespace would then leave the VPN tunnel.
none "only the two single-member networks enable IPv6" NETWORK

# A rendering that half-breaks still returns something, and every check above
# would pass having inspected four services.
none "the rendered stack is the expected size" FLOOR

# The x- tier anchors are copied into every compose/*.yaml because YAML anchors
# are file-scoped and `include:` parses each file on its own. Nothing in the
# render can show a copy that drifted - both spellings produce the same
# container - so this one reads the files instead.
none "every compose/*.yaml is included, its anchors match compose.yaml, and every profiles list names all" LAYOUT

# Dependabot is what keeps every upstream image pin current, and the way it
# stops is silent: it matches basenames against one regex and reads one
# directory without descending, so a domain file renamed back to core.yaml, or
# a .github/dependabot.yml that stops naming /compose, ends every image-bump PR
# with no error raised anywhere.
none "every image pin and Dockerfile sits where Dependabot will look for it" DEPENDABOT

# --- the checker must actually catch each of them ---------------------------
#
# Five green assertions above prove nothing on their own: a checker that looks
# at the wrong key, or a rule that stops matching after a compose schema
# change, reports the same silence as a clean stack. So feed it a rendering
# that is broken on purpose, one category at a time.

catches() {
    _label="$1"
    _prefix="$2"
    _json="$3"
    _got="$(printf '%s' "$_json" | python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR" \
        | grep -c "^$_prefix " || true)"
    if [ "$_got" -gt 0 ]; then
        pass=$((pass + 1))
    else
        fail=$((fail + 1))
        printf 'FAIL %s (the checker reported nothing)\n' "$_label"
    fi
}

catches "a service_healthy wait on a service with no healthcheck" HEALTH '{"services":{
  "waiter": {"image": "x:1", "depends_on": {"target": {"condition": "service_healthy"}}},
  "target": {"image": "x:1"}
}}'

catches "a service_healthy wait on a healthcheck that only sets timers" HEALTH '{"services":{
  "waiter": {"image": "x:1", "depends_on": {"target": {"condition": "service_healthy"}}},
  "target": {"image": "x:1", "healthcheck": {"start_period": "5m0s"}}
}}'

catches "a start_period shorter than the shared start window" HEALTH '{"services":{
  "slow": {"image": "x:1", "healthcheck": {"test": ["CMD", "true"], "start_period": "45s"}}
}}'

catches "a service_healthy wait on a service this profile drops" HEALTH '{"services":{
  "waiter": {"image": "x:1", "depends_on": {"absent": {"condition": "service_healthy"}}}
}}'

# Every DOCKER_SOCKET entry is rendered, so only the mount can be what reports.
catches "a Docker socket mount outside DOCKER_SOCKET" SOCKET '{"services": {
  "socket-proxy": {"image": "x:1"}, "dockhand": {"image": "x:1"}, "headplane": {"image": "x:1"},
  "beszel-agent": {"image": "x:1"}, "system-tools": {"image": "x:1"},
  "nosy": {"image": "x:1", "volumes": [{"type": "bind", "source": "/var/run/docker.sock", "target": "/var/run/docker.sock"}]}}}'

catches "a bind of a directory above the Docker socket" SOCKET '{"services": {
  "socket-proxy": {"image": "x:1"}, "dockhand": {"image": "x:1"}, "headplane": {"image": "x:1"},
  "beszel-agent": {"image": "x:1"}, "system-tools": {"image": "x:1"},
  "nosy": {"image": "x:1", "volumes": [{"type": "bind", "source": "/", "target": "/hostfs"}]}}}'

catches "a moving tag" IMAGE '{"services": {"drifting": {"image": "somewhere/thing:latest"}}}'

catches "an image with no tag at all" IMAGE '{"services": {"untagged": {"image": "somewhere/thing"}}}'

catches "a linuxserver build suffix Dependabot never bumps, digest or not" IMAGE '{"services": {"stuck": {
  "image": "lscr.io/linuxserver/thing:1.2.3-ls45@sha256:0000000000000000000000000000000000000000000000000000000000000000"}}}'

catches "a locally built image Dockhand would look up" IMAGE '{"services": {"homemade": {
  "image": "pi-homemade:local", "build": {"context": "config/homemade"}}}}'

catches "a public router with no middlewares" ROUTER '{"services": {"exposed": {"image": "x:1", "labels": {
  "traefik.http.routers.exposed.rule": "Host(`x`)",
  "traefik.http.routers.exposed.entrypoints": "websecure"
}}}}'

catches "a public router with no tls label" TLS '{"services": {"exposed": {"image": "x:1", "labels": {
  "traefik.http.routers.exposed.rule": "Host(`x`)",
  "traefik.http.routers.exposed.entrypoints": "websecure",
  "traefik.http.routers.exposed.middlewares": "lan@docker"
}}}}'

catches "a Postgres-backed service with no role" POSTGRES '{"services":{
  "newthing": {"image": "x:1", "depends_on": {"postgres": {"condition": "service_started"}}}
}}'

# dump_findings <role> <ro|none>: the dump-directory findings for a backrest
# that binds every database's directory writable, except <role>'s.
dump_findings() {
    for _role in $(sed -n 's/^SERVICES="\([^"]*\)".*/\1/p' "$REPO_DIR/config/postgres/init-databases.sh"); do
        case "$_role:$2" in
            "$1:none") continue ;;
            "$1:ro") _ro=true ;;
            *) _ro=false ;;
        esac
        printf '{"type": "bind", "source": "/x", "target": "/userdata/%s/backups", "read_only": %s}\n' "$_role" "$_ro"
    done | jq -sc '{services: {backrest: {image: "x:1", volumes: .}}}' |
        python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR" | grep '^POSTGRES .*db-backup.sh' || true
}
ok "a writable bind at every database's dump directory passes" "$(dump_findings - -)" ""
ok "a database whose dump directory nothing binds is reported" "$(dump_findings paperless none)" \
    "POSTGRES backrest binds nothing at /userdata/paperless/backups, where db-backup.sh dumps paperless"
ok "one bound read-only is reported" "$(dump_findings forgejo ro)" \
    "POSTGRES backrest binds /userdata/forgejo/backups, where db-backup.sh dumps forgejo, read-only"

catches "a homepage.* label on a service with no tile" DASHBOARD '{"services": {"sidecar": {
  "image": "x:1", "labels": {"homepage.description": "a worker with no dashboard entry"}
}}}'

catches "a bare port that also binds [::]" PORT '{"services": {"exposed": {"image": "x:1",
  "ports": [{"mode": "ingress", "target": 443, "published": "443", "protocol": "tcp"}]}}}'

catches "IPv6 on a network gluetun sits on" NETWORK '{"services": {"x": {"image": "x:1"}},
  "networks": {"frontend": {"enable_ipv6": true, "ipam": {"config": [{"subnet": "fd00:30:11::/64"}]}}}}'

catches "a rendering that came back nearly empty" FLOOR '{"services": {"lonely": {"image": "x:1"}}}'

catches "a deploy: block compose drops outside swarm" RESOURCE '{"services": {"decorative": {
  "image": "x:1", "mem_limit": 1000000,
  "deploy": {"resources": {"reservations": {"cpus": "0.20"}}}
}}}'

catches "a service with no memory ceiling" RESOURCE '{"services": {"boundless": {"image": "x:1"}}}'

catches "a reservation as large as the limit it sits under" RESOURCE '{"services": {"pointless": {
  "image": "x:1", "mem_limit": "512m", "mem_reservation": "512m"
}}}'

catches "two users writing one directory" BIND '{"services": {
  "a": {"image": "x:1", "user": "1000:1000", "volumes": [{"type": "bind", "source": "/srv/shared", "target": "/a"}]},
  "b": {"image": "x:1", "environment": {"PUID": "33", "PGID": "33"},
        "volumes": [{"type": "bind", "source": "/srv/shared/inbox", "target": "/b"}]}}}'

catches "a user: that is not uid:gid" BIND '{"services": {"x": {"image": "x:1", "user": "node",
  "volumes": [{"type": "bind", "source": "/srv/x", "target": "/x"}]}}}'

catches "a PUID without its PGID" BIND '{"services": {"x": {"image": "x:1", "environment": {"PUID": "1000"},
  "volumes": [{"type": "bind", "source": "/srv/x", "target": "/x"}]}}}'

catches "an untracked config file compose may create as a directory" BIND "{\"services\": {\"x\": {
  \"image\": \"x:1\", \"volumes\": [{\"type\": \"bind\", \"source\": \"$REPO_DIR/config/x/rendered.conf\",
  \"target\": \"/x\", \"read_only\": true}]}}}"

catches "an untracked file under the project, by its extension" BIND "{\"services\": {\"x\": {
  \"image\": \"x:1\", \"volumes\": [{\"type\": \"bind\", \"source\": \"$REPO_DIR/data/x/client.txt\",
  \"target\": \"/x\", \"read_only\": true}]}}}"

data_out="$(printf '%s' '{"services": {"x": {"image": "x:1", "volumes": [
  {"type": "bind", "source": "/srv/pi-data/x/token", "target": "/run/secrets/token", "read_only": true}]}}}' \
    | DATA_LOCATION=/srv/pi-data python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR")"
ok "an untracked file under DATA_LOCATION, by its /run/secrets/ target, is reported" \
    "$(printf '%s\n' "$data_out" | grep -c '^BIND x binds /srv/pi-data/x/token')" 1

catches "a memswap_limit that silently disables swap" RESOURCE '{"services": {"swapless": {
  "image": "x:1", "mem_limit": "512m", "memswap_limit": "512m"
}}}'

# GATE reads the real units and run-hooks.sh, so the render names a third
# profile starting tuwunel and n8n. Each count is narrowed to one source's
# message: every other gate names profiles unknown here.
gate_out="$(printf '%s' '{"services": {
  "tuwunel": {"image": "x:1", "profiles": ["tuwunel", "openclaw", "matrix", "all"]},
  "n8n": {"image": "x:1", "profiles": ["n8n", "n8n-runners", "n8n-extra", "all"]}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR")"
ok "a unit gate that leaves out a profile starting its service is reported" \
    "$(printf '%s\n' "$gate_out" | grep -c '^GATE tuwunel-backup.service gates on .*, but matrix starts tuwunel too')" 1
ok "a hook gate that leaves out a profile starting its service is reported" \
    "$(printf '%s\n' "$gate_out" | grep -c '^GATE n8n-pre-start.sh gates on .*, but n8n-extra starts n8n too')" 1
typo_out="$(printf '%s' '{"services": {"a": {"image": "x:1", "profiles": ["a", "all"]}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR")"
ok "a unit gate naming no profile at all is reported" \
    "$(printf '%s\n' "$typo_out" | grep -c "^GATE nextcloud-cron.service gates on nextcloud, which no service's profiles name")" 1
ok "a hook gate naming no profile at all is reported" \
    "$(printf '%s\n' "$typo_out" | grep -c "^GATE kavita-oidc-bootstrap.sh gates on kavita, which no service's profiles name")" 1

# An @ word run-hooks.sh does not define is a hook make enable, disable and
# config never run, so a tree with one misspelt must be reported.
marked="$(mktemp -d)"
mkdir -p "$marked/compose" "$marked/config/postgres" "$marked/scripts"
cp "$REPO_DIR/compose.yaml" "$marked/compose.yaml"
cp "$REPO_DIR"/compose/*.yaml "$marked/compose/"
cp "$REPO_DIR/config/postgres/init-databases.sh" "$marked/config/postgres/"
sed 's/^@change:homepage-widgets-bootstrap\.sh$/@chnage:homepage-widgets-bootstrap.sh/' \
    "$REPO_DIR/scripts/run-hooks.sh" >"$marked/scripts/run-hooks.sh"
ok "a hook gate with an unknown @ word is reported" \
    "$(printf '%s' '{"services": {"a": {"image": "x:1", "mem_limit": "64m"}}}' \
        | python3 "$TESTS_DIR/compose-invariants.py" "$marked" \
        | grep -c '^GATE homepage-widgets-bootstrap.sh gates on @chnage, which is not one of @change, @enable' || true)" 1
rm -rf "$marked"

# PIN reads scripts/, so it takes a tree holding one hook with a copied pin and
# a usage comment naming the same image, which must not count.
pinned="$(mktemp -d)"
mkdir -p "$pinned/compose" "$pinned/config/postgres" "$pinned/scripts"
cp "$REPO_DIR/compose.yaml" "$pinned/compose.yaml"
cp "$REPO_DIR"/compose/*.yaml "$pinned/compose/"
cp "$REPO_DIR/config/postgres/init-databases.sh" "$pinned/config/postgres/"
cp "$REPO_DIR/scripts/run-hooks.sh" "$pinned/scripts/"
printf '%s\n' '# e.g. somewhere/thing:0.9' 'IMAGE="${IMAGE:-somewhere/thing:1.0}"' >"$pinned/scripts/thing-pre-start.sh"
pin_out="$(printf '%s' '{"services": {"thing": {"image": "somewhere/thing:1.2@sha256:00"}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$pinned" | grep '^PIN ' || true)"
rm -rf "$pinned"
ok "a hook that copies a compose pin is reported, its comments are not" \
    "$pin_out" "PIN scripts/thing-pre-start.sh:2 pins somewhere/thing:1.0 a second time, where no image bump reaches it: read compose's pin with lib.sh compose_service_image"

# LAYOUT reads the repository, not the render, so it takes a broken copy of the
# repository rather than a broken JSON document: one anchor edited in one domain
# file, which is exactly the drift the duplicated preamble invites.
drifted="$(mktemp -d)"
mkdir -p "$drifted/compose" "$drifted/config/postgres" "$drifted/scripts"
cp "$REPO_DIR/compose.yaml" "$drifted/compose.yaml"
cp "$REPO_DIR"/compose/*.yaml "$drifted/compose/"
cp "$REPO_DIR/config/postgres/init-databases.sh" "$drifted/config/postgres/"
cp "$REPO_DIR/scripts/run-hooks.sh" "$drifted/scripts/"
sed -i 's/^x-cpu-prio-batch: &cpu-prio-batch .*$/x-cpu-prio-batch: \&cpu-prio-batch 999/' \
    "$drifted/compose/compose-media.yaml"
drift_hits="$(printf '%s' '{"services": {"a": {"image": "x:1", "mem_limit": "64m"}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$drifted" | grep -c '^LAYOUT ' || true)"
rm -rf "$drifted"
if [ "$drift_hits" -gt 0 ]; then
    pass=$((pass + 1))
else
    fail=$((fail + 1))
    printf 'FAIL a preamble copy that drifted from compose.yaml (the checker reported nothing)\n'
fi

# Same, for a profile list that leaves out the catch-all.
outside="$(mktemp -d)"
mkdir -p "$outside/compose" "$outside/config/postgres" "$outside/scripts"
cp "$REPO_DIR/compose.yaml" "$outside/compose.yaml"
cp "$REPO_DIR"/compose/*.yaml "$outside/compose/"
cp "$REPO_DIR/config/postgres/init-databases.sh" "$outside/config/postgres/"
cp "$REPO_DIR/scripts/run-hooks.sh" "$outside/scripts/"
sed -i 's/profiles: \["kapowarr", "all"\]/profiles: ["kapowarr"]/' "$outside/compose/compose-media.yaml"
outside_hits="$(printf '%s' '{"services": {"a": {"image": "x:1", "mem_limit": "64m"}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$outside" | grep -c '^LAYOUT .*without "all"' || true)"
rm -rf "$outside"
if [ "$outside_hits" -gt 0 ]; then
    pass=$((pass + 1))
else
    fail=$((fail + 1))
    printf 'FAIL a profiles list without "all" (the checker reported nothing)\n'
fi

# RECREATE reads the repository as well. The fixture is the real tree with one
# unowned file added, because the check's whole job is to notice a *new* path
# that follows no convention - and a `none` assertion above passing could
# equally mean the checker never looked.
unowned="$(mktemp -d)"
mkdir -p "$unowned/compose" "$unowned/scripts" "$unowned/config/postgres" "$unowned/config/notaservice"
# The compose files come along because LAYOUT reads them unconditionally; this
# fixture is about RECREATE, and it only greps for that category.
cp "$REPO_DIR/compose.yaml" "$unowned/compose.yaml"
cp "$REPO_DIR"/compose/*.yaml "$unowned/compose/"
cp "$REPO_DIR/scripts/changed-services.sh" "$unowned/scripts/"
cp "$REPO_DIR/config/postgres/init-databases.sh" "$unowned/config/postgres/"
cp "$REPO_DIR/scripts/run-hooks.sh" "$unowned/scripts/"
touch "$unowned/config/notaservice/settings.yaml"
# A checkout, because the convention half of RECREATE reads `git ls-files`:
# outside one, tracked_files() returns None and the check returns before it has
# looked at a single path. The fixture would still "pass" - on the unrelated
# CONFIG_DIR_ALIASES complaints a tree with no config/immich produces - which is
# exactly the wrong reason, so the count below is narrowed to the added file.
git -C "$unowned" init -q >/dev/null 2>&1
git -C "$unowned" add -A >/dev/null 2>&1
unowned_hits="$(printf '%s' '{"services": {"a": {"image": "x:1", "mem_limit": "64m"}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$unowned" | grep -c '^RECREATE .*notaservice' || true)"
rm -rf "$unowned"
if [ "$unowned_hits" -gt 0 ]; then
    pass=$((pass + 1))
else
    fail=$((fail + 1))
    printf 'FAIL a config tree no service reads (the checker reported nothing)\n'
fi

# DEPENDABOT reads the repository too, so it takes the same treatment: a tree
# holding one image pin, broken once per way the fetcher can be blinded.
# The control tree every DEPENDABOT fixture starts from: a repository the
# checker passes on, so the one defect each fixture introduces is the only
# thing it can be reporting. Building it short - omitting the Dockerfiles, say -
# makes the reverse check fire on every tree and every fixture vacuous.
dependabot_tree() {
    _tree="$1"
    mkdir -p "$_tree/compose" "$_tree/.github" "$_tree/config/postgres" "$_tree/scripts"
    # The other categories read these three and would stop on a tree without them.
    cp "$REPO_DIR/compose.yaml" "$_tree/compose.yaml"
    cp "$REPO_DIR/config/postgres/init-databases.sh" "$_tree/config/postgres/"
    cp "$REPO_DIR/scripts/run-hooks.sh" "$_tree/scripts/"
    for _f in "$REPO_DIR"/config/*/Dockerfile; do
        _d="$_tree/config/$(basename "$(dirname "$_f")")"
        mkdir -p "$_d" && cp "$_f" "$_d/"
    done
}

# Asserts on the message, not on a count of the category. A fixture that merely
# counts `^DEPENDABOT ` lines stops testing anything the moment a new sub-check
# reports unconditionally - which is exactly how the three fixtures below were
# silently neutered when the Dockerfile half was added.
dependabot_says() {
    _label="$1"
    _tree="$2"
    _expect="$3"
    _hits="$(printf '%s' '{"services": {"a": {"image": "x:1", "mem_limit": "64m"}}}' \
        | python3 "$TESTS_DIR/compose-invariants.py" "$_tree" \
        | grep -cF -e "DEPENDABOT $_expect" || true)"
    rm -rf "$_tree"
    if [ "$_hits" -gt 0 ]; then
        pass=$((pass + 1))
    else
        fail=$((fail + 1))
        printf 'FAIL %s (no finding said: %s)\n' "$_label" "$_expect"
    fi
}

blind() {
    _label="$1"
    _path="$2"   # where the one pin lands, relative to the repository root
    _drop="$3"
    _expect="$4"
    _image="${5:-foo:1}"
    _t="$(mktemp -d)"
    dependabot_tree "$_t"
    printf 'services:\n  x:\n    image: %s\n' "$_image" > "$_t/$_path"
    if [ -n "$_drop" ]; then
        grep -vF -e "$_drop" "$REPO_DIR/.github/dependabot.yml" > "$_t/.github/dependabot.yml"
    else
        cp "$REPO_DIR/.github/dependabot.yml" "$_t/.github/dependabot.yml"
    fi
    dependabot_says "$_label" "$_t" "$_expect"
}

# The same blind spot one ecosystem over: `docker` reads a directory the same
# way, and its five entries are hand-maintained against config/*/Dockerfile with
# nothing but this asserting they still agree.
blind_docker() {
    _label="$1"
    _new_dockerfile="$2"   # a directory that gains a Dockerfile, or empty
    _new_entry="$3"        # a directory added to the docker update, or empty
    _expect="$4"
    _t="$(mktemp -d)"
    dependabot_tree "$_t"
    cp "$REPO_DIR"/compose/*.yaml "$_t/compose/"
    if [ -n "$_new_entry" ]; then
        awk -v dir="$_new_entry" '{ print }
            /- "\/config\/backrest"/ { printf "      - \"%s\"\n", dir }' \
            "$REPO_DIR/.github/dependabot.yml" > "$_t/.github/dependabot.yml"
    else
        cp "$REPO_DIR/.github/dependabot.yml" "$_t/.github/dependabot.yml"
    fi
    if [ -n "$_new_dockerfile" ]; then
        mkdir -p "$_t/$_new_dockerfile"
        printf 'FROM alpine:3.22\n' > "$_t/$_new_dockerfile/Dockerfile"
    fi
    dependabot_says "$_label" "$_t" "$_expect"
}

# The control itself: the tree every fixture starts from must be clean, or the
# fixtures below prove nothing. This is the assertion the Dockerfile half broke.
control="$(mktemp -d)"
dependabot_tree "$control"
cp "$REPO_DIR"/compose/*.yaml "$control/compose/"
cp "$REPO_DIR/.github/dependabot.yml" "$control/.github/dependabot.yml"
control_hits="$(printf '%s' '{"services": {"a": {"image": "x:1", "mem_limit": "64m"}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$control" | grep -c '^DEPENDABOT ' || true)"
rm -rf "$control"
ok "the tree the DEPENDABOT fixtures start from is itself clean" "$control_hits" 0

blind_docker "a new Dockerfile no docker update names" config/newthing '' \
    "/config/newthing holds a Dockerfile but no docker update names"
blind_docker "a docker update naming a directory with no Dockerfile" '' /config/ghost \
    "a docker update names /config/ghost, which holds no Dockerfile"

blind "a domain file renamed to one Dependabot never fetches" compose/core.yaml '' \
    "compose/core.yaml pins images under a name Dependabot never fetches"
blind "a /compose that no docker-compose update names" compose/compose-core.yaml '- "/compose"' \
    "images are pinned under /compose but no docker-compose update names"
blind "a root compose file that starts pinning an image" compose.test.yaml '' \
    "images are pinned under / but no docker-compose update names"

# The update job runs behind a proxy that refuses every host off its allowlist
# unless dependabot.yml declares the registry and the update lists it; the job
# logs a 403 and the pin is never bumped. Both halves are needed.
blind "an image from a registry no registries: entry declares" compose/compose-core.yaml '' \
    "compose/compose-core.yaml pins registry.example.org/thing:1.0 from registry.example.org" \
    registry.example.org/thing:1.0
blind "a declared registry the docker-compose update does not list" compose/compose-core.yaml \
    '      - forgejo' \
    "compose/compose-core.yaml pins data.forgejo.org/forgejo/forgejo:1.0 from data.forgejo.org" \
    data.forgejo.org/forgejo/forgejo:1.0

# --- and it must never echo a value it was handed ---------------------------
#
# `docker compose config` inlines every env_file, so what the checker reads
# includes ntfy's passwords and API tokens and homepage's widget keys. The
# projection in compose-invariants.py drops all of it, and this is what keeps
# that true: hand the checker a canary in each of those places, on a service
# broken enough to be reported, and fail if the canary comes back out.
canary="c4n4ry-must-not-appear-b7f3"
leaked="$(printf '%s' '{"services": {"leaky": {
  "image": "somewhere/thing:latest",
  "environment": {"NTFY_PASSWORD": "CANARY"},
  "env_file": ["CANARY"],
  "labels": {"homepage.widget.key": "CANARY",
             "traefik.http.routers.leaky.rule": "Host(`CANARY`)",
             "traefik.http.routers.leaky.entrypoints": "websecure"}
}}}' | sed "s/CANARY/$canary/g" \
    | python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR" | grep -c "$canary" || true)"
ok "no value reaches a finding, only names" "$leaked" 0

# --- the service set CI starts is computed, not maintained -------------------
#
# The workflow used to carry that list by hand, and a hand-written list is how a
# newly added optional service ends up never started in CI with nothing to
# report it. Rendered with every profile enabled, ci-excluded included, so each
# service is present carrying the profiles both compose files gave it.

ci_errors="$(mktemp)"
trap 'rm -f "$render_errors" "$ci_errors"' EXIT

ci_profiles="$(DATA_LOCATION=/nonexistent/compose-test COMPOSE_PROFILES=all,ci-excluded \
    docker compose --env-file /dev/null -f "$REPO_DIR/compose.yaml" -f "$REPO_DIR/compose.test.yaml" \
    config --format json 2>"$render_errors" \
    | python3 "$TESTS_DIR/ci-profiles.py" 2>"$ci_errors")" || true

if [ -n "$ci_profiles" ]; then
    pass=$((pass + 1))
else
    fail=$((fail + 1))
    printf 'FAIL the profile list CI starts could not be computed\n'
    sed 's/^/  /' "$ci_errors"
    sed 's/^/  /' "$render_errors"
fi

profile_lines() { printf '%s' "$ci_profiles" | tr ',' '\n'; }

ok "the computed list asks for the optional services" \
    "$(profile_lines | grep -cx 'nextcloud')" 1
ok "and for the gateway that used to ride in on open-webui's profile" \
    "$(profile_lines | grep -cx 'agentgateway')" 1
ok "and for none compose.test.yaml excludes" \
    "$(profile_lines | grep -cxE 'gluetun|qbittorrent|llama-cpp|parakeet|piper|headplane')" 0
ok "and never for the catch-all, which would re-enable them" \
    "$(profile_lines | grep -cx 'all')" 0

# --- and it must refuse a selection that is not sound -----------------------
#
# Same reasoning as the catches() block above: a computation that quietly
# returned a short list, or stopped noticing a collision, reads exactly like a
# clean stack. So hand it renderings that are wrong on purpose.

refuses() {
    _label="$1"
    _needle="$2"
    _json="$3"
    _got="$(printf '%s' "$_json" | python3 "$TESTS_DIR/ci-profiles.py" 2>&1 >/dev/null || true)"
    case "$_got" in
        *"$_needle"*) pass=$((pass + 1)) ;;
        *)
            fail=$((fail + 1))
            printf 'FAIL %s\n  got  [%s]\n  want [*%s*]\n' "$_label" "$_got" "$_needle"
            ;;
    esac
}

# The failure this pays for: gluetun once listed `shelfmark` among its profiles,
# so asking for the book search also started the VPN container CI has no
# credentials for, and the run died six minutes later on an unhealthy container.
refuses "a ci-excluded service sharing a profile with a selected one" \
    "is ci-excluded but carries profile" '{"services": {
  "shelfmark": {"image": "x:1", "profiles": ["shelfmark", "all"]},
  "gluetun": {"image": "x:1", "profiles": ["gluetun", "shelfmark", "all", "ci-excluded"]}
}}'

refuses "a selection that came back nearly empty" \
    "expected at least" '{"services": {"lonely": {"image": "x:1", "profiles": ["lonely"]}}}'

refuses "a service reachable only through the catch-all" \
    "cannot ask for it on its own" '{"services": {"vague": {"image": "x:1", "profiles": ["all"]}}}'

printf '%s\n' "$out" | grep '^CHECKED ' | sed 's/^CHECKED/compose-test.sh: checked/'
finish
