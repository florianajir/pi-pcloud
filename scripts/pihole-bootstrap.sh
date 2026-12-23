#!/bin/sh
# Bootstrap Pi-hole: adds recommended block lists, allows the click-redirect
# domains they over-block, then updates gravity. Idempotent - lists and allows
# already present are skipped.

set -eu

. "$(dirname "$0")/lib.sh"

# The API bodies and responses below all go through host-side jq.
command -v jq >/dev/null 2>&1 || die "jq is required (apt install jq)"

MAX_RETRIES=60
RETRY_INTERVAL=5
PIHOLE_CONTAINER="${PIHOLE_CONTAINER:-pi-pihole}"
PIHOLE_API="http://localhost:8082/api"

# Firebog's "ticked" lists, the low-false-positive set — https://firebog.net
# Groups: Base | Suspicious | Advertising | Tracking & Telemetry | Malicious
BLOCK_LISTS="
https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts
https://raw.githubusercontent.com/PolishFiltersTeam/KADhosts/master/KADhosts.txt
https://raw.githubusercontent.com/FadeMind/hosts.extras/master/add.Spam/hosts
https://v.firebog.net/hosts/static/w3kbl.txt
https://adaway.org/hosts.txt
https://v.firebog.net/hosts/AdguardDNS.txt
https://v.firebog.net/hosts/Admiral.txt
https://raw.githubusercontent.com/anudeepND/blacklist/master/adservers.txt
https://v.firebog.net/hosts/Easylist.txt
https://raw.githubusercontent.com/FadeMind/hosts.extras/master/UncheckyAds/hosts
https://raw.githubusercontent.com/bigdargon/hostsVN/master/hosts
https://v.firebog.net/hosts/Easyprivacy.txt
https://v.firebog.net/hosts/Prigent-Ads.txt
https://raw.githubusercontent.com/FadeMind/hosts.extras/master/add.2o7Net/hosts
https://raw.githubusercontent.com/crazy-max/WindowsSpyBlocker/master/data/hosts/spy.txt
https://hostfiles.frogeye.fr/firstparty-trackers-hosts.txt
https://raw.githubusercontent.com/DandelionSprout/adfilt/master/Alternate%20versions%20Anti-Malware%20List/AntiMalwareHosts.txt
https://v.firebog.net/hosts/Prigent-Crypto.txt
https://raw.githubusercontent.com/FadeMind/hosts.extras/master/add.Risk/hosts
https://phishing.army/download/phishing_army_blocklist_extended.txt
https://raw.githubusercontent.com/Spam404/lists/master/main-blacklist.txt
https://urlhaus.abuse.ch/downloads/hostfile/
"

# Click-redirect and CNAME collateral: domains the block lists catch as ad
# infrastructure, but which sit in the middle of a user-initiated navigation.
# Blocking them turns a click into a dead page rather than removing an ad.
# Each one below was verified present in gravity, most in several lists at once
# (including StevenBlack), so dropping lists cannot fix them — only an allow can.
ALLOW_LISTS="
g.msn.com
www.googleadservices.com
googleadservices.com
clickserve.dartsearch.net
awin1.com
go.redirectingat.com
click.linksynergy.com
s.click.aliexpress.com
trk.klclick.com
analytics.google.com
dit.whatsapp.net
"

# Inside the container: it ships curl, and there is no network hop to reach.
# The session goes in on stdin: argv is in the host's process table.
# Usage: pihole_curl <sid> <curl args...>
pihole_curl() {
    local sid="$1"
    shift
    printf 'sid: %s\n' "$sid" | docker exec -i "$PIHOLE_CONTAINER" curl -sS -H @- "$@"
}

# The body is built with jq and piped in on stdin, so the password appears
# neither in process args nor in a file. A printf-built body produces invalid
# JSON for any password containing a double quote or a backslash; /api/auth
# then returns no sid, and the caller reports the password as wrong when it is
# not.
get_session() {
    local password="$1"
    local response=""
    response=$(PIHOLE_PASSWORD="$password" jq -nc '{password: $ENV.PIHOLE_PASSWORD}' \
        | docker exec -i "$PIHOLE_CONTAINER" curl -sS \
            -X POST \
            -H "Content-Type: application/json" \
            -d @- \
            "$PIHOLE_API/auth")
    # || true: jq exits non-zero on a non-JSON body (an HTML error page while
    # Pi-hole is still starting), and under set -eu that status would abort the
    # whole script at the caller's bare assignment — before the caller's die
    # with its actionable message ever runs. An empty sid is the error signal.
    printf '%s' "$response" | jq -r '.session.sid // empty' 2>/dev/null || true
}

# What Pi-hole already holds at <endpoint>, one entry per line, so only the
# missing ones are posted and a POST that fails is an error, not a duplicate.
# Usage: present_entries <sid> <endpoint> <jq filter>
present_entries() {
    local json=""
    json="$(pihole_curl "$1" -f "$PIHOLE_API/$2")" || return 1
    printf '%s' "$json" | jq -r "$3"
}

# Returns 0 if added, 1 on error.
add_list() {
    local sid="$1"
    local url="$2"
    local response http_code
    # type=block must be a query param, not in the JSON body
    response=$(pihole_curl "$sid" \
        -w "\n%{http_code}" \
        -X POST \
        -H "Content-Type: application/json" \
        -d "$(jq -nc --arg a "$url" '{address: $a, comment: "firebog", enabled: true}')" \
        "$PIHOLE_API/lists?type=block" 2>&1)
    http_code=$(printf '%s' "$response" | tail -1)

    case "$http_code" in
        2*) log "Added: $url"; return 0 ;;
        *)  log_warn "could not add block list (HTTP $http_code): $url"; return 1 ;;
    esac
}

# Exact, not regex: an allow is a hole in the filter, so it stays as narrow as the
# domain that was actually breaking. Returns 0 if newly added, 1 otherwise.
add_allow() {
    local sid="$1"
    local domain="$2"
    local http_code
    http_code=$(pihole_curl "$sid" \
        -o /dev/null \
        -w "%{http_code}" \
        -X POST \
        -H "Content-Type: application/json" \
        -d "$(jq -nc --arg d "$domain" '{domain: $d, comment: "click-redirect allow", enabled: true, groups: [0]}')" \
        "$PIHOLE_API/domains/allow/exact")
    case "$http_code" in
        2*) log "Allowed: $domain"; return 0 ;;
        *)  log_warn "could not allow (HTTP $http_code): $domain"; return 1 ;;
    esac
}

update_gravity() {
    local sid="$1"
    log "Updating gravity (downloading block lists, this may take a while)..."
    local http_code
    http_code=$(pihole_curl "$sid" \
        -o /dev/null \
        -w "%{http_code}" \
        -X POST \
        "$PIHOLE_API/action/gravity")
    if [ "${http_code#2}" != "$http_code" ]; then
        log "Gravity update triggered via API (runs in background)"
        return 0
    fi
    # Fallback for versions whose API action is unavailable.
    if docker exec "$PIHOLE_CONTAINER" pihole reloadlists >/dev/null 2>&1; then
        log "Lists reloaded via CLI"
        return 0
    fi
    log_warn "gravity update failed — run manually: docker exec $PIHOLE_CONTAINER pihole reloadlists"
}

main() {
    log_debug "=== Pi-hole Bootstrap ==="

    wait_for_container "$PIHOLE_CONTAINER" "$MAX_RETRIES" "$RETRY_INTERVAL"
    wait_for_health "$PIHOLE_CONTAINER" "$MAX_RETRIES" "$RETRY_INTERVAL"

    local password
    password="$(get_env_value PASSWORD)"
    [ -n "$password" ] || die "PASSWORD is empty in .env; refusing to try the default Pi-hole password"

    local sid
    sid=$(get_session "$password")
    if [ -z "$sid" ]; then
        die "Could not authenticate with Pi-hole API (check PASSWORD in .env)"
    fi
    log_debug "Authenticated with Pi-hole API"
    # Pi-hole caps concurrent API sessions, and an unclosed one holds its seat
    # until it times out: a few restarts in a row would lock the API out.
    SESSION="$sid"
    trap 'pihole_curl "$SESSION" -o /dev/null -X DELETE "$PIHOLE_API/auth" || true' EXIT

    local newly_added=0 present=""
    present="$(present_entries "$sid" 'lists?type=block' '.lists[].address')" ||
        die "could not read Pi-hole's block lists"
    for url in $BLOCK_LISTS; do
        [ -z "$url" ] && continue
        printf '%s\n' "$present" | grep -qxF "$url" && continue
        if add_list "$sid" "$url"; then
            newly_added=$((newly_added + 1))
        fi
    done

    # Allow entries take effect on the next list reload, not on a gravity
    # rebuild, so they never need to trigger one on their own.
    present="$(present_entries "$sid" 'domains/allow/exact' '.domains[].domain')" ||
        die "could not read Pi-hole's allowed domains"
    for domain in $ALLOW_LISTS; do
        [ -z "$domain" ] && continue
        printf '%s\n' "$present" | grep -qxF "$domain" && continue
        add_allow "$sid" "$domain" || true
    done

    if [ "$newly_added" -gt 0 ]; then
        log "$newly_added new list(s) added"
        update_gravity "$sid"
    else
        log_debug "All block lists already present, skipping gravity update"
    fi

    log_debug "Pi-hole block lists configured"
}

main "$@"
