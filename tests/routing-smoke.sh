#!/bin/sh
# The reverse proxy, probed the way a client reaches it, against a live stack.
#
# `docker compose up --wait` proves every container answers its own healthcheck
# on its own port. None of that goes through Traefik, and Traefik is where this
# stack's access control lives: forty-odd routers, an ip allowlist and a forward
# auth, all declared as container labels and all resolved by name at runtime. A
# middleware whose name does not exist takes its router out of the routing table
# and every request for that host gets a 404 instead — which is also what a
# stopped backend gives, so the first half below asks Traefik itself rather than
# guessing from a status code.
#
# Six parts:
#   * every router Traefik loaded is enabled and carries no error, and every
#     router compose.yaml declares is one Traefik loaded
#   * each router answers a request from a LAN address, and refuses the same
#     request from outside the ip allowlist — so the gate is known to be doing
#     something rather than merely configured
#   * each router behind the forward auth sends a request without a session to
#     the portal, from outside alone where Authelia lets the LAN through
#   * Kavita's Kobo Sync paths, which skip the portal, reach Kavita from outside,
#     which refuses a key it does not know, and lead nowhere else
#   * TLS 1.2 accepts an AEAD suite and refuses CBC
#   * Immich's share links, whose public router admits a path at a time: every
#     operation the running image declares anonymous reaches it from outside,
#     and nothing else does
#
# Needs a running stack, so `make test` does not run it: CI runs it after
# `up --wait`, and `make smoke` runs it against whatever is up. For the outside
# half it creates a throwaway network outside the allowlist, attaches Traefik
# and the probe container to it for the duration, and removes it again. Nothing
# is restarted and no configuration is written.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"

# Where the LAN-side probes come from: a container sharing a network with
# Traefik, so its source address is one the allowlist admits, and one of the few
# images in the stack shipping curl — whose --connect-to keeps the Host header
# and the TLS SNI intact while aiming the connection at an address of our
# choosing. pihole is core, so it is there whatever COMPOSE_PROFILES says.
PROBER="${ROUTING_SMOKE_PROBER:-pihole}"
TIMEOUT="${ROUTING_SMOKE_TIMEOUT:-15}"

# Stands in for the internet. Not in any range compose.yaml's ALLOW_IP_RANGES
# default lists — and not taken on trust: traefik-routers.py refuses to emit its
# records if this address turns out to be inside the rendered allowlist, because
# then every "must be refused" below would pass for the wrong reason.
OUTSIDE_NET="${ROUTING_SMOKE_NET:-pi-pcloud-routing-smoke}"
OUTSIDE_SUBNET="${ROUTING_SMOKE_SUBNET:-10.199.0.0/24}"
OUTSIDE_IP="${ROUTING_SMOKE_IP:-10.199.0.250}"

WORK="$(mktemp -d)"
ATTACHED=""
NET_CREATED=""

cleanup() {
    for _cid in $ATTACHED; do
        docker network disconnect "$OUTSIDE_NET" "$_cid" >/dev/null 2>&1 || true
    done
    [ -z "$NET_CREATED" ] || docker network rm "$OUTSIDE_NET" >/dev/null 2>&1 || true
    rm -rf "$WORK"
}
trap cleanup EXIT
# A step timeout in CI, or a Ctrl-C on a local run, arrives as a signal. Without
# these the EXIT trap never runs, and the throwaway network stays attached to
# Traefik at an address the allowlist does not admit until somebody notices.
# Each handler exits, which is what runs cleanup — it is idempotent either way.
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# shellcheck source=tests/testlib.sh
. "$TESTS_DIR/testlib.sh"

# Every probe is printed, passed or not: a smoke run is read, not only counted.
probe_ok() {
    passed
    printf '  \033[32m✔\033[0m %s\n' "$1"
}

probe_failed() {
    failed
    printf '  \033[31m✘\033[0m %s\n' "$1"
}

die() {
    printf '%s: %s\n' "$(basename "$0")" "$1" >&2
    exit 1
}

compose() {
    (cd "$REPO_DIR" && docker compose "$@")
}

# A container that exists but is not running would make every probe read 000
# and the whole file report a routing fault instead of a stopped stack.
running() {
    _cid="$(compose ps -q "$1" 2>/dev/null)" || return 1
    [ -n "$_cid" ] || return 1
    [ "$(docker inspect -f '{{.State.Running}}' "$_cid" 2>/dev/null)" = true ]
}

command -v docker >/dev/null 2>&1 || die "docker is required"
running traefik || die "traefik is not running; start the stack first"
running "$PROBER" \
    || die "$PROBER is not running, and the probes come from it (ROUTING_SMOKE_PROBER overrides)"

# --- what the stack declares -------------------------------------------------
#
# Piped straight into the projection, never through a shell variable: the render
# inlines the contents of every env_file. Only compose's stderr is captured, so
# a failure can say why without the config being anywhere near it.
RECORDS="$WORK/records"
RENDER_ERRORS="$WORK/render-errors"
if ! (cd "$REPO_DIR" && docker compose config --format json) 2>"$RENDER_ERRORS" \
    | python3 "$TESTS_DIR/traefik-routers.py" "$OUTSIDE_IP" >"$RECORDS"; then
    printf '%s: could not read the routing table out of the compose files\n' "$(basename "$0")" >&2
    sed 's/^/  /' "$RENDER_ERRORS" >&2
    exit 1
fi

# --- half one: the routing table Traefik actually loaded ---------------------

# api@internal is reachable only from the addresses the allowlist on its own
# router admits, so the request has to come from a container pinned to one of
# them. wget rather than curl: today that container is Homepage's, whose image
# ships busybox. A widened allowlist admits more than one, and not all of them
# ship an HTTP client, so each candidate is tried in turn.
grep '^APIPROBE ' "$RECORDS" >/dev/null \
    || die "no APIPROBE record; traefik-routers.py should have refused rather than emitted none"

API_READ=""
API_TRIED=""
while read -r kind service url; do
    [ "$kind" = APIPROBE ] || continue
    API_TRIED="$API_TRIED $service"
    if compose exec -T "$service" wget -q -O - "$url/api/http/routers" \
        </dev/null >"$WORK/routers.json" 2>>"$WORK/api-errors"; then
        API_READ="$service"
        break
    fi
done <"$RECORDS"

if [ -z "$API_READ" ]; then
    printf '%s: could not read Traefik'"'"'s runtime API from any of:%s\n' "$(basename "$0")" "$API_TRIED" >&2
    sed 's/^/  /' "$WORK/api-errors" >&2
    exit 1
fi

check "Traefik's runtime API agrees with the routers compose declares" \
    python3 "$TESTS_DIR/traefik-api-check.py" "$RECORDS" <"$WORK/routers.json"

# --- half two: the ip allowlist, from both sides -----------------------------

# A run killed between the connect and the disconnect leaves the network behind,
# and every run after it would then die here. Clear it rather than telling the
# reader to: nothing else uses this name.
if docker network inspect "$OUTSIDE_NET" >/dev/null 2>&1; then
    printf '  clearing a %s left behind by an earlier run\n' "$OUTSIDE_NET"
    for _cid in $(docker network inspect -f '{{range .Containers}}{{.Name}} {{end}}' "$OUTSIDE_NET" 2>/dev/null); do
        docker network disconnect -f "$OUTSIDE_NET" "$_cid" >/dev/null 2>&1 || true
    done
    docker network rm "$OUTSIDE_NET" >/dev/null 2>&1 || true
fi

docker network create --subnet "$OUTSIDE_SUBNET" "$OUTSIDE_NET" >/dev/null \
    || die "could not create $OUTSIDE_NET on $OUTSIDE_SUBNET (ROUTING_SMOKE_SUBNET overrides)"
NET_CREATED=1

TRAEFIK_CID="$(compose ps -q traefik)"
PROBER_CID="$(compose ps -q "$PROBER")"
docker network connect --ip "$OUTSIDE_IP" "$OUTSIDE_NET" "$TRAEFIK_CID" >/dev/null
ATTACHED="$TRAEFIK_CID"
docker network connect "$OUTSIDE_NET" "$PROBER_CID" >/dev/null
ATTACHED="$ATTACHED $PROBER_CID"

# `docker exec` on the prober's id, not `compose exec`, which loads the whole
# project for every probe. And without -i: the loop below reads the record file
# on stdin, and an exec that attached it would eat the rest, probing one router
# and reporting a pass; the count after the loop catches that.
#
# probe <target> <host> <path> : the HTTP status, or 000 when nothing answered.
probe() {
    _code="$(docker exec "$PROBER_CID" curl -sS -k -o /dev/null \
        --max-time "$TIMEOUT" --connect-to "$2:443:$1:443" \
        -w '%{http_code}' "https://$2$3" 2>/dev/null | tr -d '\r\n')" || _code=""
    case "$_code" in
        [0-9][0-9][0-9]) printf '%s' "$_code" ;;
        *) printf '000' ;;
    esac
}

# Traefik's answer when no router matched is a 404 with this exact body. A
# backend's own 404 is a different thing entirely and not this test's business.
traefik_own_404() {
    docker exec "$PROBER_CID" curl -sS -k --max-time "$TIMEOUT" \
        --connect-to "$2:443:$1:443" "https://$2$3" 2>/dev/null \
        | head -c 64 | grep -q '404 page not found'
}

probed=0
while read -r kind router host path gate; do
    [ "$kind" = PROBE ] || continue
    probed=$((probed + 1))

    inside="$(probe traefik "$host" "$path")"
    outside="$(probe "$OUTSIDE_IP" "$host" "$path")"

    if [ "$inside" = 000 ]; then
        probe_failed "$router: nothing answered on $host from the LAN"
    elif [ "$inside" = 404 ] && traefik_own_404 traefik "$host" "$path"; then
        probe_failed "$router: no router matched $host from the LAN (rule or middleware name gone)"
    elif [ "$inside" = 403 ]; then
        probe_failed "$router: $host refused a LAN address (the allowlist does not admit the probe)"
    else
        case "$inside" in
            5*) probe_failed "$router: $host answered $inside from the LAN" ;;
            *) probe_ok "$router: $host answers $inside from the LAN" ;;
        esac
    fi

    if [ "$gate" = lan ]; then
        if [ "$outside" = 403 ]; then
            probe_ok "$router: $host refuses an address outside the allowlist"
        else
            probe_failed "$router: $host answered $outside from outside the allowlist, expected 403"
        fi
    elif [ "$outside" = 403 ]; then
        probe_failed "$router: $host is meant to be public but refused an outside address"
    else
        probe_ok "$router: $host answers $outside from outside, as a public route should"
    fi
done <"$RECORDS"

# Every record has to have been reached. A loop that stops early still reports
# only passes, which is the one failure this file could not otherwise see.
declared_probes="$(grep -c '^PROBE ' "$RECORDS" || true)"
if [ "$probed" = "$declared_probes" ]; then
    probe_ok "all $probed routers named in the records were probed"
else
    probe_failed "only $probed of $declared_probes routers were probed; the loop stopped early"
fi

# --- half three: the forward auth, without a session -------------------------
#
# A request without a session must be redirected to the portal: a 200 means a
# router without the forward auth took the path, a 403 that no rule admits anyone.
#
# auth_redirect <target> <host> <path> : "<status> <redirect url>".
auth_redirect() {
    docker exec "$PROBER_CID" curl -sS -k -g --path-as-is -o /dev/null --max-time "$TIMEOUT" \
        -H 'Accept: text/html' --connect-to "$2:443:$1:443" \
        -w '%{http_code} %{redirect_url}' "https://$2$3" 2>/dev/null || true
}

# expect_portal <router> <side> <answer> <portal>
expect_portal() {
    case "$3" in
        30[0-9]" https://$4/"*) probe_ok "$1: $2 without a session is sent to the portal" ;;
        *) probe_failed "$1: $2 without a session answered '${3:-nothing}', expected a redirect to https://$4/" ;;
    esac
}

auth_probed=0
while read -r kind router host path gate portal; do
    [ "$kind" = AUTHPROBE ] || continue
    auth_probed=$((auth_probed + 1))
    inside="$(auth_redirect traefik "$host" "$path")"
    if [ "$gate" = outside ]; then
        # A reader or an app signs in to the service itself from there.
        case "$inside" in
            *" https://$portal/"*) probe_failed "$router: $host$path sends the LAN to the portal, which no app can pass" ;;
            2*|3*) probe_ok "$router: $host$path from the LAN goes past the portal" ;;
            *) probe_failed "$router: $host$path from the LAN answered '${inside:-nothing}', expected the service" ;;
        esac
    else
        expect_portal "$router" "$host$path from the LAN" "$inside" "$portal"
    fi
    [ "$gate" = lan ] \
        || expect_portal "$router" "$host$path from outside" "$(auth_redirect "$OUTSIDE_IP" "$host" "$path")" "$portal"
done <"$RECORDS"

declared_auth="$(grep -c '^AUTHPROBE ' "$RECORDS" || true)"
if [ "$auth_probed" = "$declared_auth" ]; then
    probe_ok "all $auth_probed routers behind the forward auth were probed"
else
    probe_failed "only $auth_probed of $declared_auth forward-auth routers were probed; the loop stopped early"
fi

# --- Kavita's Kobo Sync, from outside ----------------------------------------
#
# The 401 is Kavita's, about the key: Authelia redirects a request that accepts
# HTML. A bump that moves these paths would answer with a page or a 404.
KOBO="$(awk '$1 == "AUTHPROBE" && $2 == "kavita" { print $3, $6; exit }' "$RECORDS")"
if [ -z "$KOBO" ]; then
    printf '  kavita is not in the render; its Kobo Sync paths are not probed\n'
else
    for path in /kobo/AAAAAAAA/v1/initialization /Kobo/AAAAAAAA/v1/library/sync; do
        answer="$(auth_redirect "$OUTSIDE_IP" "${KOBO% *}" "$path")"
        case "$answer" in
            401*) probe_ok "kavita: $path from outside reaches Kavita, which refuses its key" ;;
            *) probe_failed "kavita: $path from outside answered '${answer:-nothing}', expected Kavita's 401" ;;
        esac
    done
    for path in /kobo/ /kobo/AAAAAAAA/../../api/health /kobo/AAAAAAAA/%2e%2e/%2e%2e/api/health; do
        expect_portal kavita "$path from outside" "$(auth_redirect "$OUTSIDE_IP" "${KOBO% *}" "$path")" "${KOBO#* }"
    done
fi

# --- TLS 1.2 suites (config/traefik/tls.yaml) --------------------------------
#
# The CBC refusal must be the handshake's own (curl exit 35), and the AEAD
# handshake on the same host must succeed: a Traefik answering nothing passes
# neither.
TLS_HOST="$(awk '$1 == "PROBE" { print $3; exit }' "$RECORDS")"
tls12() {
    docker exec "$PROBER_CID" curl -sS -k -o /dev/null --http1.1 --max-time "$TIMEOUT" \
        --tls-max 1.2 --ciphers "$1" --connect-to "$TLS_HOST:443:traefik:443" \
        "https://$TLS_HOST/" 2>/dev/null
}
if tls12 ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256; then
    probe_ok "TLS 1.2 accepts an AEAD suite"
else
    probe_failed "TLS 1.2 refused an AEAD suite on $TLS_HOST"
fi
cbc_rc=0
tls12 ECDHE-ECDSA-AES128-SHA:ECDHE-RSA-AES128-SHA:ECDHE-ECDSA-AES256-SHA:ECDHE-RSA-AES256-SHA \
    || cbc_rc=$?
if [ "$cbc_rc" = 35 ]; then
    probe_ok "TLS 1.2 refuses the CBC suites"
else
    probe_failed "TLS 1.2 CBC handshake on $TLS_HOST ended with curl exit $cbc_rc, expected 35"
fi

# --- Immich's anonymous API, as the running image declares it ----------------
#
# Which requests the edge must pass or refuse is worked out from the image's own
# OpenAPI document by immich-share-surface.py; its header says how. One exec for
# every probe: there are a couple of hundred, all HEAD, from outside.
IMMICH_HOST="$(awk '$1 == "HOST" && $2 == "immich-public" { print $3; exit }' "$RECORDS")"
if [ -z "$IMMICH_HOST" ]; then
    printf '  immich-public is not in the render; its share-link surface is not probed\n'
elif ! docker exec "$PROBER_CID" curl -sS -k -f --max-time "$TIMEOUT" \
    --connect-to "$IMMICH_HOST:443:traefik:443" "https://$IMMICH_HOST/api/spec.json" \
    >"$WORK/immich-spec.json" 2>/dev/null; then
    probe_failed "immich: could not read /api/spec.json from the LAN"
elif ! python3 "$TESTS_DIR/immich-share-surface.py" probes \
    <"$WORK/immich-spec.json" >"$WORK/immich-probes" 2>"$WORK/immich-findings"; then
    probe_failed "immich: /api/spec.json does not say what the edge must do"
    sed 's/^/      /' "$WORK/immich-findings"
else
    # A short answer file is the verdict's to report, not set -e's.
    cut -d' ' -f2 "$WORK/immich-probes" \
        | docker exec -i "$PROBER_CID" sh -c '
            while read -r path; do
                answer="$(curl -s -k -g -I -o /dev/null --max-time "$1" \
                    --connect-to "$2:443:$3:443" \
                    -w "%{http_code} %{content_type}" "https://$2$path")" || true
                printf "%s %s\n" "$path" "${answer:-000}"
            done' sh "$TIMEOUT" "$IMMICH_HOST" "$OUTSIDE_IP" >"$WORK/immich-answers" || true
    python3 "$TESTS_DIR/immich-share-surface.py" verdict "$WORK/immich-probes" \
        <"$WORK/immich-answers" >"$WORK/immich-verdict"
    while read -r result message; do
        case "$result" in
            ok) probe_ok "$message" ;;
            *) probe_failed "$message" ;;
        esac
    done <"$WORK/immich-verdict"
fi
# The same document says whether the assistant's photo tool still has what it calls.
if [ -s "$WORK/immich-spec.json" ]; then
    python3 "$TESTS_DIR/immich-assistant-api.py" <"$WORK/immich-spec.json" >"$WORK/immich-assistant"
    while read -r result message; do
        case "$result" in
            ok) probe_ok "$message" ;;
            *) probe_failed "$message" ;;
        esac
    done <"$WORK/immich-assistant"
fi

finish
