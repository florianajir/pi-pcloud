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
# HOSTS tells a stack name, and a pin to HOST_LAN_IP from a literal address, by
# these: a documentation address no compose file spells out.
export HOST_NAME=pi.lan HOST_LAN_IP=192.0.2.30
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
    _hits="$(printf '%s\n' "$out" | grep "^$2 " || true)"
    if [ -z "$_hits" ]; then
        passed
    else
        failed "$1"
        printf '%s\n' "$_hits" | sed "s/^$2 /  /"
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
# everyone; the routing smoke test sees it only for the services a boot starts.
none "every authelia@docker router's host has an access_control rule" AUTHELIA

# A rule that gates a host no router sends through forward-auth reads as
# protection that is not there.
none "every gating access_control rule serves an authelia@docker router" AUTHRULE

# An account in no group opens nothing. Whether each group opens what it should
# is tests/authelia-contract.py's to say. The hosts any account opens are listed
# in OPEN_TO_ANY_ACCOUNT, with the reason.
none "every rule, policy and client of Authelia names a group that exists" ACCESS

# A link to a renamed host, or to a service that does not run, would be the first
# thing someone new taps.
none "the hub links only to hosts Traefik routes, while their service is selected" HUB

# OpenClaw believes Remote-User from one address only: a renumbered Traefik
# would be refused as an untrusted proxy on every Control UI request.
none "OpenClaw's trusted proxy is Traefik's openclaw_web address" OPENCLAW

# A network's gateway answers for Traefik only through the 443 published on the
# host. CI publishes none, so it would need an address production does not use.
none "every stack name in extra_hosts is pinned to Traefik on a shared network" HOSTS

# Docker's resolver may answer with the WAN address, and sign-in then needs an
# internet connection and a router that hairpins.
none "every OIDC client reaches Authelia's name through Traefik's alias" ISSUER

# Traefik loads a container's labels only once it is healthy, which is also when
# Compose starts the OIDC clients.
none "Authelia's route does not wait for Authelia's health" PORTAL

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

# Dependabot once bumped Immich's server alone, and auto-merge landed it.
none "images released together carry the same tag" SIBLING

# scripts/bind-sources.py creates every bind source compose may create, as a
# directory owned by the user its writers declare: a rendered file has to opt
# out, and writers have to agree.
none "every bind source bind-sources.py creates has one owner and is a directory" BIND

# A directory no plan takes shows only on the day of a restore.
none "every data directory and volume is backed up, or listed with the reason it is not" BACKUP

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

# A disabled service has no container left to carry labels, so its greyed tile
# repeats them in config/homepage/services.yaml.
none "every optional service with a tile has its disabled one, in the layout's groups" TILE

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

# A service that sets its own security_opt replaces the shared default's list.
none "only the services listed in GAINS_PRIVILEGES run without no-new-privileges" PRIVILEGES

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
    _got="$(printf '%s' "$3" | python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR" \
        | grep -c "^$2 " || true)"
    check "$1 (the checker reported nothing)" [ "$_got" -gt 0 ]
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

catches "a service that lost no-new-privileges" PRIVILEGES '{"services": {
  "lax": {"image": "x:1", "security_opt": ["seccomp=unconfined"]}}}'

catches "a GAINS_PRIVILEGES entry that runs with no-new-privileges" PRIVILEGES '{"services": {
  "pihole": {"image": "x:1", "security_opt": ["no-new-privileges:true"]}}}'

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

ok "a Postgres-backed service whose container pg-major-upgrade.sh would not stop is reported" "$(
    printf '{"services": {"paperless": {"image": "x:1", "container_name": "pi-docs",
      "depends_on": {"postgres": {"condition": "service_healthy"}}}}}' |
        python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR" | grep '^POSTGRES .*pg-major-upgrade.sh' || true
)" "POSTGRES no service of role paperless is named pi-paperless, which pg-major-upgrade.sh stops"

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

catches "Immich's server bumped without its machine learning" SIBLING '{"services": {
  "immich-server": {"image": "ghcr.io/immich-app/immich-server:v2.0.1"},
  "immich-machine-learning": {"image": "ghcr.io/immich-app/immich-machine-learning:v2.0.0"}
}}'

catches "a bare port that also binds [::]" PORT '{"services": {"exposed": {"image": "x:1",
  "ports": [{"mode": "ingress", "target": 443, "published": "443", "protocol": "tcp"}]}}}'

catches "IPv6 on a network gluetun sits on" NETWORK '{"services": {"x": {"image": "x:1"}},
  "networks": {"frontend": {"enable_ipv6": true, "ipam": {"config": [{"subnet": "fd00:30:11::/64"}]}}}}'

hosts_out="$(printf '%s' '{"services": {
  "traefik": {"image": "x:1", "networks": {
    "frontend": {"ipv4_address": "172.30.11.250"}, "backup": null,
    "ingress6": {"ipv4_address": "172.30.15.250", "ipv6_address": "fd00:30:15::250"}}},
  "right": {"image": "x:1", "networks": {"frontend": null},
    "extra_hosts": ["nextcloud.pi.lan=172.30.11.250", "ntfy.pi.lan=192.0.2.30", "example.org=203.0.113.9"]},
  "gateway": {"image": "x:1", "networks": {"frontend": null}, "extra_hosts": ["nextcloud.pi.lan=172.30.11.1"]},
  "elsewhere": {"image": "x:1", "networks": {"backup": null}, "extra_hosts": ["nextcloud.pi.lan=172.30.11.250"]},
  "on-host": {"image": "x:1", "network_mode": "host",
    "extra_hosts": ["nextcloud.pi.lan=fd00:30:15::250", "nextcloud.pi.lan=172.30.11.1"]}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR" | grep '^HOSTS ' || true)"
ok "a stack name pinned to a gateway, or to Traefik on a network the service is not on, is reported" "$hosts_out" \
    "HOSTS elsewhere pins nextcloud.pi.lan to 172.30.11.250, which is not Traefik's address on a network it joins: give Traefik a static one there
HOSTS gateway pins nextcloud.pi.lan to 172.30.11.1, which is not Traefik's address on a network it joins: 172.30.11.250
HOSTS on-host pins nextcloud.pi.lan to 172.30.11.1, which is not Traefik's address on a network it joins: 172.30.11.250 or 172.30.15.250 or fd00:30:15::250"

issuer_out="$(printf '%s' '{"services": {
  "traefik": {"image": "x:1", "networks": {"frontend": {"aliases": ["auth.pi.lan"]}, "dockhand": null}},
  "grafana": {"image": "x:1", "networks": {"frontend": null}},
  "immich-server": {"image": "x:1", "networks": {"immich": null, "frontend": null}},
  "dockhand": {"image": "x:1", "networks": {"dockhand": null}}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR" \
    | grep -E '^ISSUER (grafana|immich|immich-server|dockhand|kavita) ' || true)"
ok "an OIDC client off the alias's networks, or that no service answers to, is reported" "$issuer_out" \
    "ISSUER dockhand joins no network where Traefik has the alias auth.pi.lan, so Docker's resolver may answer with the WAN address: add the alias to one they share
ISSUER kavita is a client of Authelia but no service: name its service in OIDC_CLIENT_SERVICE"

catches "Authelia's route declared on its own container" PORTAL '{"services": {"authelia": {"image": "x:1",
  "labels": {"traefik.enable": "true", "traefik.http.routers.authelia.rule": "Host(`auth.pi.lan`)"}}}}'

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

uncovered="$(printf '%s' '{"services": {
  "backrest": {"image": "x:1", "volumes": [
    {"type": "bind", "source": "/srv/pi-data/kept", "target": "/userdata/kept", "read_only": true},
    {"type": "bind", "source": "/srv/pi-data/elsewhere", "target": "/data"},
    {"type": "volume", "source": "kept_data", "target": "/userdata/kept-data"},
    {"type": "volume", "source": "lost_data", "target": "/cache"}]},
  "x": {"image": "x:1", "volumes": [
    {"type": "bind", "source": "/srv/pi-data/kept/sub", "target": "/kept"},
    {"type": "bind", "source": "/srv/pi-data/elsewhere", "target": "/elsewhere"},
    {"type": "bind", "source": "/srv/pi-data/tokens", "target": "/tokens", "read_only": true},
    {"type": "bind", "source": "/srv/pi-data/download/books", "target": "/books"},
    {"type": "bind", "source": "/srv/outside", "target": "/outside"},
    {"type": "volume", "source": "kept_data", "target": "/kept-data"},
    {"type": "volume", "source": "lost_data", "target": "/lost"}]}}}' \
    | DATA_LOCATION=/srv/pi-data python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR" | grep '^BACKUP ' || true)"
ok "data Backrest does not take under /userdata is reported, a listed directory's aside" \
    "$(printf '%s\n' "$uncovered" | sed -n 's/^BACKUP nothing backs up \([^,]*\),.*/\1/p' | tr '\n' ' ')" \
    "elsewhere lost_data tokens "
contains "an exception nothing mounts any more is reported" "$uncovered" "NOT_BACKED_UP lists comics,"
contains "a saved volume the restore guide does not fill is reported" "$uncovered" \
    "docs/BACKUP.md does not fill kept-data:kept_data"
contains "a volume the restore guide fills from nothing is reported" "$uncovered" \
    "docs/BACKUP.md fills beszel:beszel_data"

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

# The categories below read the repository, not the render, so each takes a
# copy of what they read, with one thing broken in it. Every category stops on
# a tree without these four files.
# Usage: base_tree <dir>
base_tree() {
    mkdir -p "$1/compose" "$1/config/postgres" "$1/scripts"
    cp "$REPO_DIR/compose.yaml" "$1/compose.yaml"
    cp "$REPO_DIR/config/postgres/init-databases.sh" "$1/config/postgres/"
    cp "$REPO_DIR/scripts/run-hooks.sh" "$REPO_DIR/scripts/rotate-secret.sh" "$1/scripts/"
}

# Usage: fixture_tree -> a copy holding the compose files as well
fixture_tree() {
    _tree="$(mktemp -d)"
    base_tree "$_tree"
    cp "$REPO_DIR"/compose/*.yaml "$_tree/compose/"
    printf '%s\n' "$_tree"
}

# The checker's findings on a tree, for a render whose one service breaks
# nothing: whatever it reports comes from the tree.
# Usage: tree_findings <tree>
tree_findings() {
    printf '%s' '{"services": {"a": {"image": "x:1", "mem_limit": "64m"}}}' \
        | python3 "$TESTS_DIR/compose-invariants.py" "$1"
}

# Passes when a finding on the tree matches the pattern, then removes the tree.
# Usage: reports <description> <tree> <grep pattern>
reports() {
    _hits="$(tree_findings "$2" | grep -c -e "$3" || true)"
    rm -rf "$2"
    check "$1 (the checker reported nothing)" [ "$_hits" -gt 0 ]
}

# A tree whose Authelia template went through a sed expression.
# Usage: authelia_tree <expression>
authelia_tree() {
    _tree="$(fixture_tree)"
    mkdir -p "$_tree/config/authelia"
    sed "$1" "$REPO_DIR/config/authelia/configuration.yml.template" >"$_tree/config/authelia/configuration.yml.template"
    printf '%s\n' "$_tree"
}

reports "a rule that names no group" \
    "$(authelia_tree "/^      subject:/{N;/household/d}")" '^ACCESS the rule for .*homepage.* names no group'
reports "a rule written in another order" \
    "$(authelia_tree "/^    - domain: 'headscale/i\\    - policy: one_factor\n      domain: 'grafana.__HOST_NAME__'")" \
    '^ACCESS the rule for grafana names no group'
reports "a second rule of a policy, for a network" \
    "$(authelia_tree "/^      immich:/i\\          - networks: ['172.30.0.0/16']\n            policy: 'one_factor'")" \
    '^ACCESS the household policy names no group'
reports "a policy that names no group" \
    "$(authelia_tree "/^      household:/,/subject/{/subject/d}")" '^ACCESS the household policy names no group'
reports "a policy that lets in who its rules leave out" \
    "$(authelia_tree "/^      immich:/,/rules/s/'deny'/'one_factor'/")" '^ACCESS the immich policy does not deny by default'
reports "a client open to any account" \
    "$(authelia_tree "/client_id: kavita/,/consent_mode/s/policy: kavita/policy: one_factor/")" '^ACCESS the kavita client uses one_factor'
reports "a service that bypasses Authelia" \
    "$(authelia_tree "s/^    - domain: 'auth\\./    - domain: 'grafana./")" '^ACCESS grafana bypasses Authelia'
reports "the hub's exception taken by another host" \
    "$(authelia_tree "s/^    - domain: 'hub\\./    - domain: 'chat./")" '^ACCESS the rule for chat names no group'
reports "an exception no rule uses any more" \
    "$(authelia_tree "s/^    - domain: 'hub\\./    - domain: 'chat./")" '^ACCESS OPEN_TO_ANY_ACCOUNT lists hub'
reports "a misspelt group" "$(authelia_tree "s/'group:household'/'group:houshold'/")" '^ACCESS houshold is neither'
reports "a group the VPN leaves out" \
    "$(authelia_tree "s/, 'group:app-immich', /, /")" '^ACCESS app-immich cannot join the VPN'

# What the checker says of Kavita and Audiobookshelf, over a template that went
# through a sed expression, with these middlewares on both.
# Usage: without_vpn <expression> <middlewares>
without_vpn() {
    _tree="$(authelia_tree "$1")"
    printf '{"services": {
      "kavita": {"image": "x:1", "labels": {"traefik.http.routers.a.rule": "Host(`kavita.pi.lan`)", "traefik.http.routers.a.middlewares": "%s"}},
      "audiobooks": {"image": "x:1", "labels": {"traefik.http.routers.b.rule": "Host(`audiobooks.pi.lan`)", "traefik.http.routers.b.middlewares": "%s"}}}}' "$2" "$2" \
        | python3 "$TESTS_DIR/compose-invariants.py" "$_tree" \
        | grep -E '^ACCESS .*(kavita|audiobooks)' | sed 's/, \(without \)*which.*//' || true
    rm -rf "$_tree"
}

ok "a service its group opens without the VPN bypasses Authelia from inside alone" \
    "$(without_vpn "" "authelia@docker")" ""
ok "one that bypasses it from anywhere is reported" \
    "$(without_vpn "/^      networks:/,/'inside'/d" "authelia@docker")" \
    "ACCESS audiobooks, kavita bypasses Authelia"
ok "so is one whose router still wants the LAN, or no longer asks Authelia" \
    "$(without_vpn "" "lan@docker,authelia@docker"; without_vpn "" "frame-deny@docker")" \
    "ACCESS audiobooks, kavita bypasses Authelia
ACCESS kavita bypasses Authelia
ACCESS app-audiobooks cannot join the VPN
ACCESS app-kavita cannot join the VPN
ACCESS audiobooks, kavita bypasses Authelia
ACCESS kavita bypasses Authelia
ACCESS app-audiobooks cannot join the VPN
ACCESS app-kavita cannot join the VPN"
ok "one whose paths bypass it from anywhere is reported once they are not named, or not expected there" \
    "$(without_vpn "/^      resources:/{N;/obo/d}" "authelia@docker"
    without_vpn "/^    - domain: 'kavita/{N;/resources/s/kavita/audiobooks/}" "authelia@docker")" \
    "ACCESS kavita bypasses Authelia
ACCESS OPEN_PATHS lists kavita, none of whose paths bypasses Authelia
ACCESS audiobooks bypasses Authelia
ACCESS OPEN_PATHS lists kavita, none of whose paths bypasses Authelia"

hub_tree="$(authelia_tree "")"
mkdir -p "$hub_tree/config/hub"
printf '%s' '[{"host": "photos", "profiles": ["photos"]}, {"host": "chat", "profiles": ["chat"]},
  {"host": "music", "profiles": ["music"], "without_vpn": true}, {"host": "gone", "profiles": ["gone"]},
  {"host": "kavita", "profiles": ["kavita"]}]' >"$hub_tree/config/hub/services.json"
hub_out="$(printf '%s' '{"services": {
  "hub": {"image": "x:1", "labels": {"pi-pcloud.reconfigure-on": "photos kavita disk"}},
  "kavita": {"image": "x:1", "profiles": ["kavita", "all"], "labels": {"traefik.http.routers.d.rule": "Host(`kavita.pi.lan`)", "traefik.http.routers.d.middlewares": "authelia@docker"}},
  "photos": {"image": "x:1", "profiles": ["photos", "all"], "labels": {"traefik.http.routers.a.rule": "Host(`photos.pi.lan`)"}},
  "chat": {"image": "x:1", "profiles": ["chat", "assistant", "all"], "labels": {"traefik.http.routers.b.rule": "Host(`chat.pi.lan`)"}},
  "player": {"image": "x:1", "profiles": ["music", "all"], "labels": {"traefik.http.routers.c.rule": "Host(`music.pi.lan`)"}}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$hub_tree" | grep '^HUB ' || true)"
rm -rf "$hub_tree"
ok "a hub entry without a router, with another profile or wrong about the VPN, a stale label and an unlisted app- group are reported" "$hub_out" \
    "HUB services.json shows chat for chat, which are not the profiles of chat
HUB services.json must not mark music without_vpn
HUB services.json links to gone.<HOST_NAME>, which no router serves
HUB services.json must mark kavita without_vpn
HUB the pi-pcloud.reconfigure-on label must read: kavita photos player
HUB services.json does not list what Authelia opens to app-audiobooks
HUB services.json does not list what Authelia opens to app-immich
HUB services.json does not list what Authelia opens to app-nextcloud"

redis_out="$(printf '%s' '{"services": {"cache-user": {"image": "x:1", "volumes": [
  {"type": "bind", "source": "/srv/redis/redis-password", "target": "/run/x"}]}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$REPO_DIR")"
ok "a service handed the Redis password without depending on redis is reported" \
    "$(printf '%s\n' "$redis_out" | grep -c '^GATE cache-user binds the Redis password without depending on redis')" 1

# An @ word run-hooks.sh does not define is a hook make enable, disable and
# config never run, so a tree with one misspelt must be reported.
marked="$(fixture_tree)"
sed 's/^@change\(.*:homepage-widgets-bootstrap\.sh\)$/@chnage\1/' \
    "$REPO_DIR/scripts/run-hooks.sh" >"$marked/scripts/run-hooks.sh"
ok "a hook gate with an unknown @ word is reported" \
    "$(tree_findings "$marked" \
        | grep -c '^GATE homepage-widgets-bootstrap.sh gates on @chnage, which is not one of ' || true)" 1
rm -rf "$marked"

# A hook that reads a rotated credential without its mark keeps the old one, and
# one that reads LLDAP's people is left out of `make people`.
unmarked="$(fixture_tree)"
cp "$REPO_DIR/scripts/shelfmark-pre-start.sh" "$REPO_DIR/scripts/uptime-kuma-bootstrap.py" \
    "$REPO_DIR/scripts/headscale-policy-bootstrap.py" "$REPO_DIR/scripts/paperless-bootstrap.py" "$unmarked/scripts/"
sed -i 's/,@ntfy\([,:]\)/\1/; s/^@people://; s/,@people:/:/' "$unmarked/scripts/run-hooks.sh"
unmarked_out="$(tree_findings "$unmarked" | grep '^GATE .* must carry ' || true)"
rm -rf "$unmarked"
ok "a hook without the mark of what it reads is reported, a wrapped .py included" \
    "$unmarked_out" "GATE shelfmark-pre-start.sh reads what @ntfy is for: its run-hooks.sh gate must carry it
GATE headscale-policy-bootstrap.py reads what @people is for: its run-hooks.sh gate must carry it
GATE uptime-kuma-bootstrap.sh reads what @ntfy is for: its run-hooks.sh gate must carry it
GATE paperless-bootstrap.py reads what @people is for: its run-hooks.sh gate must carry it"

# A hook that asks whether another service is enabled, in either language, keeps
# its last answer unless its service's label names that one. One that asks its
# container alone gets the wrong answer on a disable; no profile starts Postgres.
unlabelled="$(fixture_tree)"
cp "$REPO_DIR/scripts/shelfmark-pre-start.sh" "$REPO_DIR/scripts/digarr-bootstrap.py" "$unlabelled/scripts/"
printf '%s\n' 'IMMICH = "pi-immich"' 'pilib.container_is_running(IMMICH)' >"$unlabelled/scripts/openclaw-bootstrap.py"
printf '%s\n' 'container_is_running "pi-immich"' 'container_is_running pi-postgres' \
    >"$unlabelled/scripts/trilium-bootstrap.sh"
unlabelled_out="$(printf '%s' '{"services": {
  "digarr": {"image": "x:1"}, "prowlarr": {"image": "x:1"}, "openclaw": {"image": "x:1"}, "trilium": {"image": "x:1"},
  "immich-server": {"image": "x:1", "container_name": "pi-immich", "profiles": ["immich-server"]},
  "postgres": {"image": "x:1", "container_name": "pi-postgres"},
  "shelfmark": {"image": "x:1", "labels": {"pi-pcloud.reconfigure-on": "prowlarr typo"}}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$unlabelled" | grep '^GATE .*\(reconfigure-on\|container runs\)' || true)"
rm -rf "$unlabelled"
ok "a hook asking about a service its label does not name, or its container alone, is reported, as is a label naming none" \
    "$unlabelled_out" "GATE shelfmark's pi-pcloud.reconfigure-on names typo, which is not a service
GATE shelfmark-pre-start.sh asks whether qbittorrent is enabled: shelfmark's pi-pcloud.reconfigure-on label must name it
GATE digarr-bootstrap.py asks whether agentgateway is enabled: digarr's pi-pcloud.reconfigure-on label must name it
GATE digarr-bootstrap.py asks whether lidarr is enabled: digarr's pi-pcloud.reconfigure-on label must name it
GATE trilium-bootstrap.sh asks whether immich-server's container runs without asking whether immich-server is enabled
GATE openclaw-bootstrap.py asks whether immich-server's container runs without asking whether immich-server is enabled"

# TILE compares three files, so it takes a tree with a small dashboard: groups in
# another order than the layout's, a tile that differs from the labels, one that
# is missing, and a service whose group the layout does not have.
dashboard="$(fixture_tree)"
mkdir -p "$dashboard/config/homepage"
cat >"$dashboard/config/homepage/settings.yaml" <<'EOF'
title: x
layout:
  Apps:
    header: false
    Files:
      columns: 2
    Books:
  Bookmarks:
    tab: Bookmarks
EOF
cat >"$dashboard/config/homepage/services.yaml" <<'EOF'
- Apps:
    - Books: []
    - Files:
        - Cloud (disabled): {icon: c.png, description: "Old", server: my-docker, container: pi-cloud}
EOF
tile_out="$(printf '%s' '{"services": {
  "homepage": {"image": "x:1", "labels": {"homepage.group": "Files", "homepage.name": "Core"}},
  "cloud": {"image": "x:1", "container_name": "pi-cloud", "profiles": ["cloud"], "labels": {
    "homepage.group": "Files", "homepage.name": "Cloud", "homepage.icon": "c.png", "homepage.description": "New"}},
  "lost": {"image": "x:1", "container_name": "pi-lost", "profiles": ["lost"], "labels": {
    "homepage.group": "Nowhere", "homepage.name": "Lost", "homepage.icon": "l.png", "homepage.description": "x"}},
  "reader": {"image": "x:1", "container_name": "pi-reader", "profiles": ["reader"], "labels": {
    "homepage.group": "Books", "homepage.name": "Reader", "homepage.icon": "r.png", "homepage.description": "A, b"}}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$dashboard" | grep '^TILE ' || true)"
rm -rf "$dashboard"
ok "a disabled tile or group that differs from the labels or the layout is reported, with the line to write" \
    "$tile_out" "TILE settings.yaml's layout has no group Nowhere
TILE services.yaml: -     - Books: []
TILE services.yaml: -         - Cloud (disabled): {icon: c.png, description: \"Old\", server: my-docker, container: pi-cloud}
TILE services.yaml: +         - Cloud (disabled): {icon: c.png, description: \"New\", server: my-docker, container: pi-cloud}
TILE services.yaml: +     - Books:
TILE services.yaml: +         - Reader (disabled): {icon: r.png, description: \"A, b\", server: my-docker, container: pi-reader}"

# PIN reads scripts/, so it takes a tree holding one hook with a copied pin and
# a usage comment naming the same image, which must not count.
pinned="$(fixture_tree)"
printf '%s\n' '# e.g. somewhere/thing:0.9' 'IMAGE="${IMAGE:-somewhere/thing:1.0}"' >"$pinned/scripts/thing-pre-start.sh"
pin_out="$(printf '%s' '{"services": {"thing": {"image": "somewhere/thing:1.2@sha256:00"}}}' \
    | python3 "$TESTS_DIR/compose-invariants.py" "$pinned" | grep '^PIN ' || true)"
rm -rf "$pinned"
ok "a hook that copies a compose pin is reported, its comments are not" \
    "$pin_out" "PIN scripts/thing-pre-start.sh:2 pins somewhere/thing:1.0 a second time, where no image bump reaches it: read compose's pin with lib.sh compose_service_image"

# LAYOUT: one anchor edited in one domain file, which is exactly the drift the
# duplicated preamble invites.
drifted="$(fixture_tree)"
sed -i 's/^x-cpu-prio-batch: &cpu-prio-batch .*$/x-cpu-prio-batch: \&cpu-prio-batch 999/' \
    "$drifted/compose/compose-media.yaml"
reports "a preamble copy that drifted from compose.yaml" "$drifted" '^LAYOUT '

# Same, for a profile list that leaves out the catch-all.
outside="$(fixture_tree)"
sed -i 's/profiles: \["kapowarr", "all"\]/profiles: ["kapowarr"]/' "$outside/compose/compose-media.yaml"
reports 'a profiles list without "all"' "$outside" '^LAYOUT .*without "all"'

# RECREATE: the real tree with one unowned file added, because the check's
# whole job is to notice a *new* path that follows no convention - and a `none`
# assertion above passing could equally mean the checker never looked.
unowned="$(fixture_tree)"
mkdir -p "$unowned/config/notaservice"
cp "$REPO_DIR/scripts/changed-services.sh" "$unowned/scripts/"
touch "$unowned/config/notaservice/settings.yaml"
# A checkout, because the convention half of RECREATE reads `git ls-files`:
# outside one, tracked_files() returns None and the check returns before it has
# looked at a single path. The fixture would still "pass" - on the unrelated
# ALSO_RECREATE complaints a render without its services produces - which is
# exactly the wrong reason, so the count below is narrowed to the added file.
git -C "$unowned" init -q >/dev/null 2>&1
git -C "$unowned" add -A >/dev/null 2>&1
reports "a config tree no service reads" "$unowned" '^RECREATE .*notaservice'

# DEPENDABOT reads the repository too, so it takes the same treatment: a tree
# holding one image pin, broken once per way the fetcher can be blinded.
# The control tree every DEPENDABOT fixture starts from: a repository the
# checker passes on, so the one defect each fixture introduces is the only
# thing it can be reporting. Building it short - omitting the Dockerfiles, say -
# makes the reverse check fire on every tree and every fixture vacuous.
dependabot_tree() {
    base_tree "$1"
    mkdir -p "$1/.github"
    for _f in "$REPO_DIR"/config/*/Dockerfile; do
        _d="$1/config/$(basename "$(dirname "$_f")")"
        mkdir -p "$_d" && cp "$_f" "$_d/"
    done
}

# Asserts on the message, not on a count of the category. A fixture that merely
# counts `^DEPENDABOT ` lines stops testing anything the moment a new sub-check
# reports unconditionally - which is exactly how the three fixtures below were
# silently neutered when the Dockerfile half was added.
dependabot_says() {
    _hits="$(tree_findings "$2" | grep -cF -e "DEPENDABOT $3" || true)"
    rm -rf "$2"
    check "$1 (no finding said: $3)" [ "$_hits" -gt 0 ]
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
control_hits="$(tree_findings "$control" | grep -c '^DEPENDABOT ' || true)"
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
# GitHub checks this only on the default branch, after the merge.
blind "a declared registry without username" compose/compose-core.yaml 'username: ""' \
    "registry forgejo has no username"
blind "a declared registry without password" compose/compose-core.yaml 'password: ""' \
    "registry forgejo has no password"

# The same check over other spellings of the entries: $2 is a sed script.
registry_login() {
    _t="$(mktemp -d)"
    dependabot_tree "$_t"
    cp "$REPO_DIR"/compose/*.yaml "$_t/compose/"
    sed -E "$2" "$REPO_DIR/.github/dependabot.yml" > "$_t/.github/dependabot.yml"
    _hits="$(tree_findings "$_t" | grep -c '^DEPENDABOT registry forgejo has no username or password' || true)"
    rm -rf "$_t"
    ok "$1" "$_hits" "$3"
}
registry_login "a login key left without a value is null, not an empty string" \
    's/^( +(username|password):) ""$/\1/' 1
registry_login "a login read from a Dependabot secret is accepted" \
    's/^( +(username|password):) ""$/\1 ${{ secrets.LOGIN }}/' 0
registry_login "an unindented comment does not end the registries" 's/^( +url: .*)$/\1\n# note/' 0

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
    | python3 "$TESTS_DIR/ci-profiles.py" all assistant others 2>"$ci_errors")" || true

if [ -n "$ci_profiles" ]; then
    passed
else
    failed "the profile list CI starts could not be computed"
    sed 's/^/  /' "$ci_errors"
    sed 's/^/  /' "$render_errors"
fi

# profile_lines [line] : the whole stack's profiles, or one group's (2, 3).
profile_lines() { printf '%s\n' "$ci_profiles" | sed -n "${1:-1}s/^COMPOSE_PROFILES=//p" | tr ',' '\n'; }

ok "the computed list asks for the optional services" \
    "$(profile_lines | grep -cx 'nextcloud')" 1
ok "and for the gateway that used to ride in on open-webui's profile" \
    "$(profile_lines | grep -cx 'agentgateway')" 1
ok "and for none compose.test.yaml excludes" \
    "$(profile_lines | grep -cxE 'gluetun|qbittorrent|llama-cpp|parakeet|piper')" 0
ok "and never for the catch-all, which would re-enable them" \
    "$(profile_lines | grep -cx 'all')" 0

# A pull request boots the last two instead of the first. What neither carries
# merges without ever having started.
ok "the two groups of a pull request add up to the whole stack" \
    "$({ profile_lines 2; profile_lines 3; } | sort -u)" "$(profile_lines 1 | sort)"
ok "and only Prometheus, which checks the services beside it, is in both" \
    "$({ profile_lines 2; profile_lines 3; } | sort | uniq -d)" prometheus

ok "and what only its hook makes ready is named, for CI to wait for later" \
    "$(printf '%s\n' "$ci_profiles" | sed -n 's/^AFTER_HOOKS=//p' | tr ' ' '\n' | grep -cx 'beszel-agent')" 1

# --- and it must refuse a selection that is not sound -----------------------
#
# Same reasoning as the catches() block above: a computation that quietly
# returned a short list, or stopped noticing a collision, reads exactly like a
# clean stack. So hand it renderings that are wrong on purpose.

refuses() {
    contains "$1" "$(printf '%s' "$3" | python3 "$TESTS_DIR/ci-profiles.py" all 2>&1 >/dev/null || true)" "$2"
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

refuses "a group naming a service CI does not start" \
    "openclaw is in a group but CI does not start it" \
    "$(python3 -c 'import json; print(json.dumps({"services": {f"s{n}": {"profiles": [f"s{n}"]} for n in range(20)}}))')"

refuses "a service reachable only through the catch-all" \
    "cannot ask for it on its own" '{"services": {"vague": {"image": "x:1", "profiles": ["all"]}}}'

printf '%s\n' "$out" | grep '^CHECKED ' | sed 's/^CHECKED/compose-test.sh: checked/'
finish
