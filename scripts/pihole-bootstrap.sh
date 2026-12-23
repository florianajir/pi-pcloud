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
pihole_curl() {
    printf 'sid: %s\n' "$SESSION" | docker exec -i "$PIHOLE_CONTAINER" curl -sS $CURL_TIMEOUTS -H @- "$@"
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
        | docker exec -i "$PIHOLE_CONTAINER" curl -sS $CURL_TIMEOUTS \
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
# --retry: Pi-hole answers 500 while it reopens its database, which every POST
# and gravity update makes it do.
# Usage: present_entries <endpoint> <jq filter>
present_entries() {
    local json=""
    json="$(pihole_curl -f --retry 5 --retry-delay 1 "$PIHOLE_API/$1")" || die "could not read Pi-hole's $1"
    printf '%s' "$json" | jq -r "$2"
}

# Usage: add_entry <endpoint> <entry> <body>
add_entry() {
    local http_code=""
    http_code=$(pihole_curl \
        -o /dev/null \
        -w "%{http_code}" \
        -X POST \
        -H "Content-Type: application/json" \
        -d "$3" \
        "$PIHOLE_API/$1")
    case "$http_code" in
        2*) log "Added: $2" ;;
        *)
            log_warn "Pi-hole refused (HTTP $http_code): $2"
            return 1
            ;;
    esac
}

# Which of BLOCK_LISTS gravity has not processed yet. One it could not download
# counts as processed: a dead list would otherwise rebuild gravity on every start.
unprocessed_lists() {
    local entries=""
    entries="$(present_entries 'lists?type=block' '.lists[] | select(.enabled and (.status // 0) == 0) | .address')"
    printf '%s\n' "$entries" | grep -xF "$BLOCK_LISTS" || true
}

# The API answers 200 as soon as `pihole -g` starts, however it ends: only the
# lists tell whether it got through them.
update_gravity() {
    log "Updating gravity (downloading block lists, this may take a while)..."
    local unprocessed="" tries=10
    # `pihole -g` sets no limit on a download that stalls.
    pihole_curl -f -o /dev/null --max-time 600 -X POST "$PIHOLE_API/action/gravity" || die "Pi-hole did not update gravity"
    # The API reads the old database until Pi-hole notices the new one. Assigned
    # outside a condition, where a failed read would pass for an empty answer.
    while :; do
        unprocessed="$(unprocessed_lists)"
        [ -n "$unprocessed" ] || break
        tries=$((tries - 1))
        [ "$tries" -gt 0 ] || die "gravity did not process: $unprocessed"
        sleep 1
    done
    log "Gravity updated"
}

main() {
    log_debug "=== Pi-hole Bootstrap ==="

    wait_for_container "$PIHOLE_CONTAINER" "$MAX_RETRIES" "$RETRY_INTERVAL"
    wait_for_health "$PIHOLE_CONTAINER" "$MAX_RETRIES" "$RETRY_INTERVAL"

    local password
    password="$(get_env_value PASSWORD)"
    [ -n "$password" ] || die "PASSWORD is empty in .env; refusing to try the default Pi-hole password"

    SESSION=$(get_session "$password")
    if [ -z "$SESSION" ]; then
        die "Could not authenticate with Pi-hole API (check PASSWORD in .env)"
    fi
    log_debug "Authenticated with Pi-hole API"
    # Pi-hole caps concurrent API sessions, and an unclosed one holds its seat
    # until it times out: a few restarts in a row would lock the API out.
    trap 'pihole_curl -o /dev/null -X DELETE "$PIHOLE_API/auth" || true' EXIT

    local refused=0 present="" unprocessed=""
    # The API takes the type of a list in the query only, not in the body.
    present="$(present_entries 'lists?type=block' '.lists[].address')"
    for url in $BLOCK_LISTS; do
        printf '%s\n' "$present" | grep -qxF "$url" && continue
        add_entry 'lists?type=block' "$url" \
            "$(jq -nc --arg a "$url" '{address: $a, comment: "firebog", enabled: true}')" ||
            refused=$((refused + 1))
    done

    # Exact, not regex: an allow is a hole in the filter, so it stays as narrow
    # as the domain that was actually breaking.
    present="$(present_entries 'domains/allow/exact' '.domains[].domain')"
    for domain in $ALLOW_LISTS; do
        printf '%s\n' "$present" | grep -qxF "$domain" && continue
        add_entry 'domains/allow/exact' "$domain" \
            "$(jq -nc --arg d "$domain" '{domain: $d, comment: "click-redirect allow", enabled: true, groups: [0]}')" ||
            refused=$((refused + 1))
    done

    unprocessed="$(unprocessed_lists)"
    if [ -n "$unprocessed" ]; then
        update_gravity
    else
        log_debug "Gravity already holds every block list, skipping its update"
    fi

    [ "$refused" -eq 0 ] || die "Pi-hole refused $refused block list(s) or allowed domain(s)"

    log_debug "Pi-hole block lists configured"
}

main "$@"
