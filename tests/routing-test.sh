#!/bin/sh
# Tests for the checkers behind tests/routing-smoke.sh: the projection that
# reads the routing table out of the compose files, the comparison against the
# one Traefik loaded, and the one that reads Immich's anonymous surface out of
# its OpenAPI document.
#
# routing-smoke.sh itself needs a running stack, so `make test` cannot run it —
# which would leave the checkers it depends on covered by nothing. A checker
# that looks at the wrong key, or a rule that stops matching after a compose
# schema change, reports the same silence as a clean stack. So everything here
# is fed a routing table that is broken on purpose, one class at a time, and
# nothing touches docker.
# Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

# project <outside-ip> <render-json> : the records, or nothing on refusal.
project() {
    printf '%s' "$2" | python3 "$TESTS_DIR/traefik-routers.py" "$1" 2>/dev/null || true
}

# refuses <label> <needle> <outside-ip> <render-json>
refuses() {
    contains "$1" "$(printf '%s' "$4" | python3 "$TESTS_DIR/traefik-routers.py" "$3" 2>&1 >/dev/null || true)" "$2"
}

# The parts of a render that are not about any one router: the two ip
# allowlists, the port the runtime API answers on, and the pair of pinned
# addresses that say who may ask it.
FIXED='"traefik": {"image": "x:1",
    "networks": {"frontend": {"ipv4_address": "172.30.11.250"}},
    "labels": {
      "traefik.http.middlewares.lan.ipallowlist.sourcerange": "192.168.1.0/24,172.30.0.0/16",
      "traefik.http.middlewares.internalapi-allow.ipallowlist.sourcerange": "172.30.11.240/32",
      "traefik.http.routers.internalapi.rule": "PathPrefix(`/api`)",
      "traefik.http.routers.internalapi.entrypoints": "traefik",
      "traefik.http.routers.internalapi.middlewares": "internalapi-allow@docker",
      "traefik.http.services.traefik.loadbalancer.server.port": "8080",
      "traefik.http.routers.portal.rule": "Host(`auth.test`)",
      "traefik.http.routers.portal.entrypoints": "websecure",
      "traefik.http.routers.portal.middlewares": "frame-deny@docker",
      "traefik.http.routers.portal.service": "sso",
      "traefik.http.services.sso.loadbalancer.server.url": "http://auth:9091",
      "traefik.http.middlewares.authelia.forwardauth.address": "http://auth:9091/api/authz/forward-auth"}},
  "reader": {"image": "x:1", "networks": {"frontend": {"ipv4_address": "172.30.11.240"}}}'

# render [extra-services-json] : a table broad enough to clear the floors in
# traefik-routers.py, so a case below fails on what it changed rather than on
# the size of what it handed over. r1 to r5 sit behind the forward auth.
render() {
    printf '{"services": {%s' "$FIXED"
    _i=1
    while [ "$_i" -le 20 ]; do
        _auth=""
        [ "$_i" -gt 5 ] || _auth=",authelia@docker"
        printf ',"svc%s": {"image": "x:1", "labels": {' "$_i"
        printf '"traefik.http.routers.r%s.rule": "Host(`h%s.test`)",' "$_i" "$_i"
        printf '"traefik.http.routers.r%s.entrypoints": "websecure",' "$_i"
        printf '"traefik.http.routers.r%s.middlewares": "frame-deny@docker,lan@docker%s"}}' "$_i" "$_auth"
        _i=$((_i + 1))
    done
    [ "$#" -eq 0 ] || printf ',%s' "$1"
    printf '}}'
}

# --- the projection reads what Traefik reads ---------------------------------

records="$(project 10.199.0.250 "$(render)")"

ok "every declared router is reported" \
    "$(printf '%s\n' "$records" | grep -c '^ROUTER ')" 22

# A router on an entrypoint the LAN cannot reach has nothing a probe could be,
# and needs no middleware for the same reason.
ok "a router on an internal entrypoint is not probed" \
    "$(printf '%s\n' "$records" | grep -c '^PROBE internalapi ')" 0
ok "but it is still declared, so the API check covers it" \
    "$(printf '%s\n' "$records" | grep -c '^ROUTER internalapi$')" 1

ok "a router behind an ip allowlist is marked lan" \
    "$(printf '%s\n' "$records" | grep -c '^PROBE r1 h1.test / lan$')" 1

ok "who reads the runtime API, and where, is derived from the allowlist" \
    "$(printf '%s\n' "$records" | grep '^APIPROBE ')" \
    "APIPROBE reader http://172.30.11.250:8080"

ok "a router behind the forward auth names the portal it must reach" \
    "$(printf '%s\n' "$records" | grep '^AUTHPROBE r1 ')" \
    "AUTHPROBE r1 h1.test / lan auth.test"
ok "and only those routers are auth-probed" \
    "$(printf '%s\n' "$records" | grep -c '^AUTHPROBE ')" 5

# A gated path on a shared host is exactly where a higher-priority router could
# answer first, so it is auth-probed even though the plain probe skips it.
records="$(project 10.199.0.250 "$(render '"admin": {"image": "x:1", "labels": {
  "traefik.http.routers.admin.rule": "Host(`h6.test`) && PathPrefix(`/admin`)",
  "traefik.http.routers.admin.entrypoints": "websecure",
  "traefik.http.routers.admin.middlewares": "authelia@docker"}}')")"
ok "a forward-auth router on a shared host is auth-probed on its path" \
    "$(printf '%s\n' "$records" | grep '^AUTHPROBE admin ')" \
    "AUTHPROBE admin h6.test /admin open auth.test"

# Authelia's template lets the LAN through to Kavita, so only a visitor from
# outside meets the portal; behind lan@docker nobody from outside would.
records="$(project 10.199.0.250 "$(render '"kavita": {"image": "x:1", "labels": {
  "traefik.http.routers.kavita.rule": "Host(`kavita.test`)",
  "traefik.http.routers.kavita.entrypoints": "websecure",
  "traefik.http.routers.kavita.middlewares": "authelia@docker"}},
  "audiobooks": {"image": "x:1", "labels": {
  "traefik.http.routers.audiobooks.rule": "Host(`audiobooks.test`)",
  "traefik.http.routers.audiobooks.entrypoints": "websecure",
  "traefik.http.routers.audiobooks.middlewares": "lan@docker,authelia@docker"}}')")"
ok "a host Authelia lets the LAN through to meets the portal from outside alone" \
    "$(printf '%s\n' "$records" | grep -E '^AUTHPROBE (kavita|audiobooks) ')" \
    "AUTHPROBE audiobooks audiobooks.test / lan auth.test
AUTHPROBE kavita kavita.test / outside auth.test"

# --- a router that names no entrypoint is served on all of them --------------
#
# Traefik reads an absent `entrypoints` as every entrypoint, and
# tests/compose-invariants.py classifies such a router as public. Read as
# internal here it would be left out of the probes entirely, and the two
# checkers would disagree about the same field.

records="$(project 10.199.0.250 "$(render '"everywhere": {"image": "x:1", "labels": {
  "traefik.http.routers.everywhere.rule": "Host(`everywhere.test`)",
  "traefik.http.routers.everywhere.middlewares": "lan@docker"}}')")"
ok "a router with no entrypoints is probed" \
    "$(printf '%s\n' "$records" | grep -c '^PROBE everywhere everywhere.test / lan$')" 1

# --- the API allowlist is a range, not a string ------------------------------
#
# It is a /32 today. Compared as text, widening it by one bit would refuse the
# whole file and fail the smoke test on a configuration that works.

# /29 rather than /28: the wider range would reach .250 and offer Traefik
# itself, which is true but noise for what this case is about.
records="$(project 10.199.0.250 \
    "$(render | sed 's|172.30.11.240/32|172.30.11.240/29|')")"
ok "a widened API allowlist still names the reader" \
    "$(printf '%s\n' "$records" | grep '^APIPROBE ')" \
    "APIPROBE reader http://172.30.11.250:8080"

# A range wide enough for two pinned containers names both, because not every
# image in the stack ships an HTTP client and the caller tries them in turn
# rather than giving up on whichever sorted first.
records="$(project 10.199.0.250 "$(render '"second-reader": {"image": "x:1",
  "networks": {"frontend": {"ipv4_address": "172.30.11.241"}}}' \
    | sed 's|172.30.11.240/32|172.30.11.240/29|')")"
ok "and every container it admits is offered" \
    "$(printf '%s\n' "$records" | grep -c '^APIPROBE ')" 2

# --- middlewares that are not an allowlist are not a gate --------------------

records="$(project 10.199.0.250 "$(render '"open": {"image": "x:1", "labels": {
  "traefik.http.routers.pub.rule": "Host(`pub.test`)",
  "traefik.http.routers.pub.entrypoints": "websecure",
  "traefik.http.routers.pub.middlewares": "frame-deny@docker,security-headers@docker"}}')")"
ok "a router with no ip allowlist is marked open" \
    "$(printf '%s\n' "$records" | grep -c '^PROBE pub pub.test / open$')" 1

# --- the path a probe asks for -----------------------------------------------

records="$(project 10.199.0.250 "$(render '"sub": {"image": "x:1", "labels": {
  "traefik.http.routers.sub.rule": "Host(`sub.test`) && PathPrefix(`/s/`) && !PathRegexp(`/configure$`)",
  "traefik.http.routers.sub.entrypoints": "websecure",
  "traefik.http.routers.sub.middlewares": "lan@docker"}}')")"
ok "a PathPrefix becomes the path probed" \
    "$(printf '%s\n' "$records" | grep -c '^PROBE sub sub.test /s/ lan$')" 1

# A negated matcher names a path the router deliberately does *not* serve, and
# aiming a probe at it would test whichever router is next in priority.
records="$(project 10.199.0.250 "$(render '"neg": {"image": "x:1", "labels": {
  "traefik.http.routers.neg.rule": "Host(`neg.test`) && !PathPrefix(`/nope`)",
  "traefik.http.routers.neg.entrypoints": "websecure",
  "traefik.http.routers.neg.middlewares": "lan@docker"}}')")"
ok "a negated matcher is not taken for the path" \
    "$(printf '%s\n' "$records" | grep -c '^PROBE neg neg.test / lan$')" 1

# --- a host two routers share is decided by priority, not by this file -------

records="$(project 10.199.0.250 "$(render '"second": {"image": "x:1", "labels": {
  "traefik.http.routers.alt.rule": "Host(`h1.test`) && PathPrefix(`/alt`)",
  "traefik.http.routers.alt.entrypoints": "websecure",
  "traefik.http.routers.alt.middlewares": "lan@docker"}}')")"
ok "neither router on a shared host is probed" \
    "$(printf '%s\n' "$records" | grep -cE '^PROBE (r1|alt) ')" 0
ok "and both are still declared" \
    "$(printf '%s\n' "$records" | grep -cE '^ROUTER (r1|alt)$')" 2
ok "and each still names its host, for a check that knows which one answers" \
    "$(printf '%s\n' "$records" | grep -cE '^HOST (r1|alt) h1.test$')" 2

# Except the one that names a single path: no shorter rule can answer it first.
records="$(project 10.199.0.250 "$(render '"one": {"image": "x:1", "labels": {
  "traefik.http.routers.one.rule": "Host(`h1.test`) && Path(`/inside`)",
  "traefik.http.routers.one.entrypoints": "websecure",
  "traefik.http.routers.one.middlewares": "lan@docker"}}')")"
ok "but a router for one path of a shared host is, on that path" \
    "$(printf '%s\n' "$records" | grep -E '^PROBE (r1|one) ')" "PROBE one h1.test /inside lan"

# --- what it must refuse -----------------------------------------------------
#
# Each of these would otherwise leave the outside half of routing-smoke.sh
# passing for a reason that has nothing to do with the allowlist working.

refuses "an outside address that is inside the allowlist" \
    "is inside the ip allowlist" 192.168.1.50 "$(render)"

refuses "an outside address inside the container range" \
    "is inside the ip allowlist" 172.30.99.9 "$(render)"

refuses "an allowlist range that is not CIDR" \
    "not valid CIDR" 10.199.0.250 \
    '{"services": {"traefik": {"image": "x:1", "labels": {
      "traefik.http.middlewares.lan.ipallowlist.sourcerange": "not-an-address",
      "traefik.http.routers.only.rule": "Host(`only.test`)",
      "traefik.http.routers.only.entrypoints": "websecure",
      "traefik.http.routers.only.middlewares": "lan@docker"}}}}'

refuses "a render that came back nearly empty" \
    "expected at least" 10.199.0.250 \
    '{"services": {"lonely": {"image": "x:1", "labels": {
      "traefik.http.routers.lonely.rule": "Host(`lonely.test`)",
      "traefik.http.routers.lonely.entrypoints": "websecure",
      "traefik.http.routers.lonely.middlewares": "lan@docker"}}}}'

refuses "a stack where no router carries an allowlist at all" \
    "nothing checks the LAN gate" 10.199.0.250 \
    "$(printf '{"services": {%s' "$FIXED" \
        | sed 's/,"traefik.http.middlewares.lan.ipallowlist.sourcerange": "192.168.1.0\/24,172.30.0.0\/16"//' \
        | sed 's/"traefik.http.middlewares.lan.ipallowlist.sourcerange": "192.168.1.0\/24,172.30.0.0\/16",//')}}"

# Probing nothing behind the forward auth would pass every check vacuously.
refuses "a render where no router sits behind the forward auth" \
    "sit behind a forward auth" 10.199.0.250 \
    "$(render | sed 's/,authelia@docker//g')"

refuses "a forward auth whose portal has no host" \
    "portal answers on" 10.199.0.250 \
    "$(render | sed 's/"traefik.http.routers.portal.rule": "Host(`auth.test`)",//')"

refuses "a forward auth that asks a server no router leads to" \
    "portal answers on" 10.199.0.250 \
    "$(render | sed 's|"http://auth:9091"|"http://elsewhere:9091"|')"

# Without the container pinned to the address its own allowlist admits, nothing
# can read the runtime API, and half the file would quietly not run.
refuses "a runtime API nobody is pinned to reach" \
    "could not work out who reads" 10.199.0.250 \
    "$(render | sed 's/"reader": {"image": "x:1", "networks": {"frontend": {"ipv4_address": "172.30.11.240"}}}/"reader": {"image": "x:1"}/')"

refuses "an outside address that is not an address" \
    "is not an ip address" not-an-address "$(render)"

# --- and it must never echo a range it was handed ----------------------------
#
# ALLOW_IP_RANGES is a home LAN's subnet and its WAN address, and the render it
# arrives in carries every env_file besides. Hand it a canary in each place and
# fail if the canary comes back out.
canary="c4n4ry-must-not-appear-4d1e"
leaked="$(printf '%s' '{"services": {"traefik": {"image": "x:1",
  "environment": {"PASSWORD": "CANARY"},
  "env_file": ["CANARY"],
  "labels": {
    "homepage.widget.key": "CANARY",
    "traefik.http.middlewares.lan.ipallowlist.sourcerange": "CANARY",
    "traefik.http.routers.only.rule": "Host(`only.test`)",
    "traefik.http.routers.only.entrypoints": "websecure",
    "traefik.http.routers.only.middlewares": "lan@docker"}}}}' \
    | sed "s/CANARY/$canary/g" \
    | python3 "$TESTS_DIR/traefik-routers.py" 10.199.0.250 2>&1 | grep -c "$canary" || true)"
ok "no allowlist range reaches the output" "$leaked" 0

# --- the comparison against Traefik's own table ------------------------------

declared="$(printf 'ROUTER kavita\nROUTER ntfy\n')"
records_file="$(mktemp)"
probes_file="$(mktemp)"
trap 'rm -f "$records_file" "$probes_file"' EXIT
printf '%s\n' "$declared" >"$records_file"

# api_says <api-json> : the checker's report, and its status in $rc.
api_says() {
    api_out="$(printf '%s' "$1" | python3 "$TESTS_DIR/traefik-api-check.py" "$records_file" 2>&1)" && rc=0 || rc=$?
}

api_says '[{"name": "kavita@docker", "status": "enabled"},
           {"name": "ntfy@docker", "status": "enabled"},
           {"name": "acme-http@internal", "status": "enabled"}]'
ok       "a table where everything loaded passes"  "$rc" 0
case "$api_out" in
    *"3 routers"*) ok "and says how many it saw" yes yes ;;
    *) ok "and says how many it saw" "$api_out" "should mention 3 routers" ;;
esac

# The failure this exists for: a middleware whose name does not exist takes its
# router out of the table, Traefik keeps serving, and every request for that
# host gets a 404 from then on.
api_says '[{"name": "kavita@docker", "status": "disabled",
            "error": ["middleware \"lan@docker\" does not exist"]},
           {"name": "ntfy@docker", "status": "enabled"}]'
ok       "a router that did not load fails"        "$rc" 1
case "$api_out" in
    *'lan@docker" does not exist'*) ok "and the reason Traefik gave is repeated" yes yes ;;
    *) ok "and the reason Traefik gave is repeated" "$api_out" "should carry Traefik's error" ;;
esac

api_says '[{"name": "kavita@docker", "status": "enabled"}]'
ok       "a declared router Traefik never loaded fails" "$rc" 1
case "$api_out" in
    *"ntfy is declared"*) ok "and it is named" yes yes ;;
    *) ok "and it is named" "$api_out" "should name ntfy" ;;
esac

api_says '[{"name": "kavita@docker"}, {"name": "ntfy@docker", "status": "enabled"}]'
ok "a router in no state at all fails" "$rc" 1

# --- Immich's anonymous surface, read out of its OpenAPI document ------------
#
# The share-link part of routing-smoke.sh trusts this projection to sort every
# operation, and one that sorts them all into a single class reports the same
# silence as an edge that is right.

ID=00000000-0000-4000-8000-000000000000

# spec [extra-paths-json] : a document broad enough to clear the floors in
# immich-share-surface.py, so a case fails on what it changed.
spec() {
    printf '{"paths": {'
    _i=1
    while [ "$_i" -le 50 ]; do
        printf '"/signed/%s": {"get": {"security": [{"bearer": []}]}},' "$_i"
        _i=$((_i + 1))
    done
    _i=1
    while [ "$_i" -le 10 ]; do
        printf '"/shared/%s/{id}": {"get": {"security": [{"bearer": []}], "parameters": [' "$_i"
        printf '{"name": "id", "in": "path"}, {"name": "key", "in": "query"}]}},'
        _i=$((_i + 1))
    done
    _i=1
    while [ "$_i" -le 5 ]; do
        printf '"/public/%s": {"get": {}},' "$_i"
        _i=$((_i + 1))
    done
    printf '"/auth/login": {"post": {}}, "/server/version": {"get": {"security": []}}'
    [ "$#" -eq 0 ] || printf ',%s' "$1"
    printf '}}'
}

# surface <spec-json> : the probes, or the findings on refusal; status in $rc.
surface() {
    surface_out="$(printf '%s' "$1" | python3 "$TESTS_DIR/immich-share-surface.py" probes 2>&1)" && rc=0 || rc=$?
}

# lines <text> <exact-line> : how many times the line occurs.
lines() {
    printf '%s\n' "$1" | grep -cxF "$2" || true
}

surface "$(spec)"
ok "a document that clears the floors is projected" "$rc" 0
ok "a share operation reaches Immich with a key" \
    "$(lines "$surface_out" "open /api/shared/1/$ID?key=routing-smoke")" 1
ok "or a slug, whichever the link carries" \
    "$(lines "$surface_out" "open /api/shared/1/$ID?slug=routing-smoke")" 1
ok "and is refused with neither, so /api is never blanket-open" \
    "$(lines "$surface_out" "refused /api/shared/1/$ID")" 1
ok "a public operation reaches Immich" \
    "$(lines "$surface_out" "open /api/public/1")" 1
ok "unless it signs in, and then not even with a key" \
    "$(lines "$surface_out" "refused /api/auth/login?key=routing-smoke")" 1
ok "an empty security list is public too, and the version stays LAN-only" \
    "$(lines "$surface_out" "refused /api/server/version")" 1
ok "a signed-in operation is refused" \
    "$(lines "$surface_out" "refused /api/signed/1")" 1

surface "$(spec '"/mixed": {"get": {}, "post": {"security": [{"bearer": []}]}}')"
ok "a path public for one method and signed-in for another is refused" "$rc" 1
contains "and named" "$surface_out" "/api/mixed must be both reachable and refused"

surface "$(spec '"/uploads": {"options": {}, "post": {"security": [{"bearer": []}], "parameters": [{"name": "key", "in": "query"}]}}')"
ok "a listed public path beside share operations is projected" "$rc" 0
ok "and gated on the share key like them" \
    "$(lines "$surface_out" "refused /api/uploads")" 1

# The floors exist for this: Immich moving the share key to a header leaves
# a document that parses, and every share operation would then be checked as
# a signed-in one — refused, and passing.
surface "$(spec | sed 's/"name": "key", "in": "query"/"name": "key", "in": "header"/g')"
ok "a document with no share operations left is refused" "$rc" 1
contains "and says which class ran dry" "$surface_out" "only 0 shared operations"

surface '{"paths": {'
ok "a document that is not JSON is refused" "$rc" 1
contains "and says so" "$surface_out" "is not JSON"
surface "$(spec)"
[ "$rc" = 1 ] || printf '%s\n' "$surface_out" >"$probes_file"

# answers : what an edge that is right would answer each probe.
answers() {
    awk '{ print $2, ($1 == "open" ? "401 application/json; charset=utf-8" : "403 text/plain; charset=utf-8") }' \
        "$probes_file"
}

# verdict <answers> : the checker's lines.
verdict() {
    printf '%s\n' "$1" | python3 "$TESTS_DIR/immich-share-surface.py" verdict "$probes_file"
}

out="$(verdict "$(answers)")"
lacks "an edge that is right fails nothing" "$out" "no "
contains "and counts what reached Immich" "$out" "ok immich: 25 anonymous requests reach Immich from outside"

out="$(verdict "$(answers | sed "s|^/api/public/1 .*|/api/public/1 403 text/plain; charset=utf-8|")")"
contains "a public operation lan@docker refused fails, which is the share page dying" \
    "$out" "no immich: /api/public/1 is anonymous in Immich but answered 403"

out="$(verdict "$(answers | sed "s|^/api/signed/1 .*|/api/signed/1 401 application/json|")")"
contains "a signed-in operation that reached Immich fails" \
    "$out" "no immich: /api/signed/1 reached Immich from outside"

out="$(verdict "$(answers | sed "s|^/api/signed/1 .*|/api/signed/1 429 text/plain|")")"
contains "a refusal that was not lan@docker's fails" "$out" "answered 429 text/plain from outside"

out="$(verdict "$(answers | sed '$d')")"
contains "a probe loop that stopped early fails" "$out" "no immich: "
lacks "rather than passing on what it did answer" "$out" "ok immich"

finish
