#!/bin/sh
# Tests for the parts of scripts/lib.sh that own a file on disk.
#
# lib.sh had no test file of its own: its helpers were covered only through the
# hooks that call them, which is fine while each hook does its own writing and
# useless once the writing moves in here. ensure_env_secrets now owns every
# generated env file in the stack, so a bug in it is a bug in every service
# that has one at once.
#
# Everything runs against files under a throwaway directory. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

# PROJECT_DIR is the repository so fix_ownership reads a real owner off it; the
# files under test all live in $WORK. ENV_FILE is set because lib.sh derives it
# and nothing here should ever reach the real .env.
PROJECT_DIR="$REPO_DIR"
ENV_FILE="$WORK/.env"
SCRIPT_NAME=lib-test
export PROJECT_DIR ENV_FILE SCRIPT_NAME

# shellcheck source=scripts/lib.sh disable=SC1091
. "$REPO_DIR/scripts/lib.sh" >/dev/null 2>&1

value_of() {
    read_env_value_from_file "$1" "$2"
}

# --- it writes what was asked for -------------------------------------------

FILE="$WORK/one/service.env"
ensure_env_secrets "$FILE" ONE_TOKEN >/dev/null 2>&1

ok "the file is created"          "$([ -f "$FILE" ] && echo yes)" yes
ok "the key is present"           "$(value_of "$FILE" ONE_TOKEN | wc -c)" 65
ok "and is 32 bytes of hex"       "$(value_of "$FILE" ONE_TOKEN | tr -d '0-9a-f' | wc -c)" 1
ok "the mode is 600"              "$(stat -c %a "$FILE")" 600

# The header names the caller, not lib.sh: `grep -rl "Managed by"` over config/
# is how you find which hook owns a generated file, and it has to keep working
# now that the writing happens one level down.
ok "the header names the caller"  "$(head -1 "$FILE" | grep -c 'Managed by scripts/lib-test.sh')" 1

# --- it does not rotate what is already there -------------------------------
#
# The failure this guards: a hook that regenerates on every start hands every
# consumer a new secret every boot, and the ones that froze the old value at
# container creation keep presenting it. Silent, and only visible as auth
# failures somewhere else entirely.

BEFORE="$(value_of "$FILE" ONE_TOKEN)"
ensure_env_secrets "$FILE" ONE_TOKEN >/dev/null 2>&1
ok "a second run keeps the value" "$(value_of "$FILE" ONE_TOKEN)" "$BEFORE"

# --- several keys, and a partial file ---------------------------------------

PAIR="$WORK/two/service.env"
ensure_env_secrets "$PAIR" FIRST_KEY SECOND_KEY >/dev/null 2>&1
FIRST="$(value_of "$PAIR" FIRST_KEY)"
SECOND="$(value_of "$PAIR" SECOND_KEY)"

ok "both keys are written"        "$([ -n "$FIRST" ] && [ -n "$SECOND" ] && echo yes)" yes
ok "and differ from each other"   "$([ "$FIRST" != "$SECOND" ] && echo yes)" yes

# Per key, not all-or-nothing: a file that lost one key must regenerate that one
# and keep the other. Written all-or-nothing, restoring a truncated file would
# rotate a secret that was never lost.
grep -v '^SECOND_KEY=' "$PAIR" > "$PAIR.tmp" && mv "$PAIR.tmp" "$PAIR"
ensure_env_secrets "$PAIR" FIRST_KEY SECOND_KEY >/dev/null 2>&1
ok "the surviving key is kept"    "$(value_of "$PAIR" FIRST_KEY)" "$FIRST"
ok "the missing one is minted"    "$([ -n "$(value_of "$PAIR" SECOND_KEY)" ] && echo yes)" yes
ok "and is not the old value"     "$([ "$(value_of "$PAIR" SECOND_KEY)" != "$SECOND" ] && echo yes)" yes

# --- the directory a bind mount leaves behind -------------------------------
#
# Docker creates a directory when a bind mount's source does not exist, and
# recreates it on every start until something moves it aside. The env file then
# never exists, the service starts with no secret, and nothing says why.

STRAY="$WORK/three/service.env"
mkdir -p "$STRAY"
ensure_env_secrets "$STRAY" STRAY_TOKEN >/dev/null 2>&1
ok "a directory in the way is repaired" "$([ -f "$STRAY" ] && echo yes)" yes
ok "and the secret lands in it"         "$([ -n "$(value_of "$STRAY" STRAY_TOKEN)" ] && echo yes)" yes

# --- what it hands back to the project owner ---------------------------------
#
# Under systemd it runs as root, and a directory it creates under config/ must
# not stay root's. Recorded rather than observed: a non-root test cannot chown.

# Usage: handed_back <command> [args...] - the paths it gives fix_ownership, one per line.
handed_back() {
    (
        fix_ownership() { printf '%s\n' "$1" >> "$WORK/handed"; }
        rm -f "$WORK/handed"
        "$@" >/dev/null 2>&1
        cat "$WORK/handed"
    )
}

OWNED="$WORK/four/deeper/service.env"
ok "a new directory goes back with the file" "$(handed_back ensure_env_secrets "$OWNED" OWNED_TOKEN)" "$WORK/four
$OWNED"
ok "an existing one is left as it is"        "$(handed_back ensure_env_secrets "$OWNED" OWNED_TOKEN)" "$OWNED"

# --- refusals ---------------------------------------------------------------

rc=0
ensure_env_secrets "$WORK/none.env" >/dev/null 2>&1 || rc=$?
ok "no key names is an error"     "$rc" 1
ok "and writes nothing"           "$([ -f "$WORK/none.env" ] && echo yes || echo no)" no

# --- it owns the whole file -------------------------------------------------
#
# Documented, not incidental: the rewrite is what makes it safe to run on every
# start. A service whose env file also carries hand-edited settings keeps its
# own hook, and this is the assertion that says so out loud.

printf 'HAND_EDITED=keepme\n' >> "$FILE"
ensure_env_secrets "$FILE" ONE_TOKEN >/dev/null 2>&1
ok "an unlisted key is dropped"   "$(value_of "$FILE" HAND_EDITED)" ""
ok "the managed one survives"     "$(value_of "$FILE" ONE_TOKEN)" "$BEFORE"

# Dropped, but not lost. A secret cannot be regenerated from nothing, so the one
# case that says the caller's key list is wrong must not also be the case that
# destroys the evidence.
aside=""
for candidate in "$FILE".bak.*; do
    if [ -f "$candidate" ]; then
        aside="$candidate"
        break
    fi
done
ok "and a copy is kept"           "$([ -n "$aside" ] && echo yes)" yes
ok "holding the dropped value"    "$(value_of "$aside" HAND_EDITED)" keepme
ok "readable only by its owner"   "$(stat -c %a "$aside")" 600

# And the common case stays quiet: a file holding exactly what was asked for
# leaves no copies behind, or every start would litter config/.
rm -f "$FILE".bak.*
ensure_env_secrets "$FILE" ONE_TOKEN >/dev/null 2>&1
copies=0
for candidate in "$FILE".bak.*; do
    [ -f "$candidate" ] || continue
    copies=$((copies + 1))
done
ok "no copy when nothing is dropped" "$copies" 0

# --- derived entries ----------------------------------------------------------
#
# One secret, two readers that spell it differently (LiveKit and Tuwunel): the
# derived entries must carry the very value of their source, or the two sides
# sign and verify with different keys.

DERIVED="$WORK/five/service.env"
ensure_env_secrets "$DERIVED" API_SECRET 'SAME={API_SECRET}' 'PAIRS=svc: {API_SECRET}' KEY_NAME=svc >/dev/null 2>&1
SOURCE="$(value_of "$DERIVED" API_SECRET)"

ok "the source is minted"           "$(printf '%s' "$SOURCE" | wc -c)" 64
ok "KEY={SOURCE} copies its value"  "$(value_of "$DERIVED" SAME)" "$SOURCE"
ok "a template wraps it"            "$(value_of "$DERIVED" PAIRS)" "svc: $SOURCE"
ok "a plain value is written as is" "$(value_of "$DERIVED" KEY_NAME)" svc

# Rebuilt, never read back: a copy edited by hand cannot drift from its source.
sed 's/^SAME=.*/SAME=stale/' "$DERIVED" > "$DERIVED.tmp" && mv "$DERIVED.tmp" "$DERIVED"
ensure_env_secrets "$DERIVED" API_SECRET 'SAME={API_SECRET}' 'PAIRS=svc: {API_SECRET}' KEY_NAME=svc >/dev/null 2>&1
ok "a derived key follows its source" "$(value_of "$DERIVED" SAME)" "$SOURCE"
ok "and the source is kept"           "$(value_of "$DERIVED" API_SECRET)" "$SOURCE"
ok "derived keys count as claimed"    "$(find "$WORK/five" -name 'service.env.bak.*' | wc -l)" 0

# Split around the placeholder itself, not around the first brace of either kind.
BRACES="$WORK/five/braces.env"
ensure_env_secrets "$BRACES" API_SECRET 'ODD=a}b {API_SECRET} c' >/dev/null 2>&1
ok "a brace before the placeholder stays literal" \
    "$(value_of "$BRACES" ODD)" "a}b $(value_of "$BRACES" API_SECRET) c"

rc=0
ensure_env_secrets "$WORK/six.env" 'EARLY={LATE}' LATE >/dev/null 2>&1 || rc=$?
ok "a source listed after is an error" "$rc" 1
ok "and writes nothing"                "$([ -f "$WORK/six.env" ] && echo yes || echo no)" no

rc=0
ensure_env_secrets "$WORK/seven.env" REAL 'ODD={RE.L}' >/dev/null 2>&1 || rc=$?
ok "a source that is no key name is an error" "$rc" 1

# --- ensure_secret_file ---------------------------------------------------------
#
# Every hook-generated secret file goes through it, so a rewrite here would hand
# every consumer that froze the old value a secret it no longer matches.

SECRET="$WORK/secrets/one"
mkdir -p "$WORK/secrets"
ensure_secret_file "$SECRET" "a test secret" >/dev/null 2>&1

ok "a secret file is created"         "$(printf '%s' "$(cat "$SECRET")" | wc -c)" 64
ok "  as hex"                         "$(tr -d '0-9a-f\n' < "$SECRET" | wc -c)" 0
ok "  at 600 by default"              "$(stat -c %a "$SECRET")" 600

BEFORE="$(cat "$SECRET")"
ensure_secret_file "$SECRET" "a test secret" 600 printf other >/dev/null 2>&1
ok "an existing secret is never rewritten" "$(cat "$SECRET")" "$BEFORE"

ensure_secret_file "$SECRET" "a test secret" 644 >/dev/null 2>&1
ok "its mode is re-applied every run" "$(stat -c %a "$SECRET")" 644

: > "$SECRET"
ensure_secret_file "$SECRET" "a test secret" 600 printf '%s-%s' left right >/dev/null 2>&1
ok "an empty one is regenerated, by the given generator" "$(cat "$SECRET")" "left-right"

STRAY_SECRET="$WORK/secrets/mounted"
mkdir -p "$STRAY_SECRET"
ensure_secret_file "$STRAY_SECRET" "a test secret" >/dev/null 2>&1
ok "a bind-mount directory is repaired" "$([ -f "$STRAY_SECRET" ] && [ -s "$STRAY_SECRET" ] && echo yes)" yes

rc=0
ensure_secret_file "$WORK/secrets/failing" "a test secret" 600 false >/dev/null 2>&1 || rc=$?
ok "a failing generator is an error"  "$rc" 1
ok "  and leaves nothing behind"      "$(find "$WORK/secrets" -name 'failing*' | wc -l)" 0

# A kept file too: one a root-run start left behind is handed back on the next run.
OWNED="$WORK/secrets/owned"
ok "a new secret goes back to the project owner" "$(handed_back ensure_secret_file "$OWNED" "a test secret")" "$OWNED"
ok "  and so does a kept one"                    "$(handed_back ensure_secret_file "$OWNED" "a test secret")" "$OWNED"

# --- refuse_unreadable ---------------------------------------------------------
#
# What stands before every secret a hook generates once.

# Usage: refused <file> - the status, then whether an error named the file.
refused() {
    local rc=0 err=""
    err="$(refuse_unreadable "$1" 2>&1)" || rc=$?
    printf '%s %s' "$rc" "$(printf '%s' "$err" | grep -c "ERROR: $1 " || true)"
}

ok "a missing file is not refused"  "$(refused "$WORK/no-such-file")" "0 0"
ok "nor one that can be read"       "$(refused "$SECRET")" "0 0"
# Opens, passes [ -r ], and fails every read with EIO as a dying disk does.
ln -s /proc/self/mem "$WORK/failing-disk"
ok "one whose read fails is"        "$(refused "$WORK/failing-disk")" "1 1"
rc=0
ensure_env_secrets "$WORK/failing-disk" A_TOKEN >/dev/null 2>&1 || rc=$?
ok "ensure_env_secrets stops there" "$rc $(readlink "$WORK/failing-disk")" "1 /proc/self/mem"
rc=0
ensure_secret_file "$WORK/failing-disk" "a test secret" >/dev/null 2>&1 || rc=$?
ok "and so does ensure_secret_file" "$rc $(readlink "$WORK/failing-disk")" "1 /proc/self/mem"

# --- set_env_value ---------------------------------------------------------------

# Usage: set_value <KEY> <value> - prints the status; the message goes to $WORK/said.
set_value() {
    local rc=0
    set_env_value "$@" 2>"$WORK/said" || rc=$?
    echo "$rc"
}

printf '# a comment\nFIRST=1\nTARGET=old\nTARGET_LONGER=kept\nLAST=a|b&c\\d\n' >"$ENV_FILE"
chmod 640 "$ENV_FILE"
ok "set_env_value succeeds"               "$(set_value TARGET "$AWKWARD")" 0
ok "  writes the value as given"          "$(value_of "$ENV_FILE" TARGET)" "$AWKWARD"
ok "  touches no other line"              "$(grep -v '^TARGET=' "$ENV_FILE")" \
    "$(printf '# a comment\nFIRST=1\nTARGET_LONGER=kept\nLAST=a|b&c\\d')"
ok "  and leaves it to its owner only"    "$(stat -c %a "$ENV_FILE")" 600
ok "an empty value clears the key"        "$(set_value TARGET "")" 0
ok "  keeping its line"                   "$(grep -c '^TARGET=$' "$ENV_FILE")" 1

cp "$ENV_FILE" "$WORK/before"
ok "a key with no line is refused"        "$(set_value ABSENT x)" 1
contains "  naming the fix"               "$(cat "$WORK/said")" "ABSENT is missing from $ENV_FILE; add its line"
ok "so is a value on two lines"           "$(set_value TARGET "$(printf 'two\nlines')")" 1
ok "  leaving the file as it was"         "$(cat "$ENV_FILE")" "$(cat "$WORK/before")"

# Another writer landing between the copy and the rename.
ok "a file changed meanwhile is refused"  "$(
    read_env_value_from_file() { echo 'LANDED=1' >>"$ENV_FILE"; echo new; }
    set_value TARGET new
)" 1
ok "  keeping what the other one wrote"   "$(cat "$ENV_FILE")" "$(cat "$WORK/before"; echo LANDED=1)"
ok "  and no copy is left behind"         "$(find "$WORK" -maxdepth 1 -name '*.tmp.*' | wc -l | tr -d ' ')" 0
ok "the caller's own EXIT trap survives"  "$(
    trap 'echo cleaned' EXIT
    set_env_value TARGET new
)" cleaned
rm -f "$ENV_FILE"

# --- render_template -------------------------------------------------------------

printf 'user: __USER__\npassword: "__PASSWORD__" # __PASSWORD__\nkept: a|b&c\\d\n' >"$WORK/template"
ok "render_template puts each value in as it is" \
    "$(render_template "$WORK/template" __USER__ '__PASSWORD_' __PASSWORD__ "$AWKWARD")" \
    "$(printf 'user: __PASSWORD_\npassword: "%s" # %s\nkept: a|b&c\\d' "$AWKWARD" "$AWKWARD")"
ok "  an empty one too" "$(render_template "$WORK/template" __PASSWORD__ "" | sed -n 2p)" 'password: "" # '
ok "  and leaves the template alone" "$(grep -c __PASSWORD__ "$WORK/template")" 1
rc=0
render_template "$WORK/template" __PASSWORD__ "$(printf 'two\nw %s' "$WORK/written")" >"$WORK/out" 2>&1 || rc=$?
ok "a value on two lines fails, and runs no sed command" "$([ "$rc" -ne 0 ] && [ ! -e "$WORK/written" ] && echo yes)" yes

# Its values come after a shift, where tests/argv-credentials-test.py loses them.
ok "render_template gives sed no value as an argument" "$(
    sed_escape() { printf '%s' "$1"; }
    sed() {
        cat >/dev/null
        echo "$*"
    }
    render_template "$WORK/template" __PASSWORD__ made-up </dev/null
)" "-f - $WORK/template"

# --- A credential in front of a function ---------------------------------------

# POSIX leaves the export unspecified; dash(1) promises it. Shelfmark's settings,
# rotate-secret.sh and Backrest's config give jq their credentials this way.
unset REPO_PASSWORD
REPO_PASSWORD="$AWKWARD" write_file_atomic "$WORK/out" sh -c 'printf %s "$REPO_PASSWORD"'
ok "a variable assigned in front of a function reaches what it runs" "$(cat "$WORK/out")" "$AWKWARD"
ok "  and is gone after the call" "${REPO_PASSWORD-gone}$(sh -c 'echo "${REPO_PASSWORD-gone}"')" gonegone

# --- confirm_or_abort ----------------------------------------------------------

# Usage: answer <input or "EOF"> - prints the status, then the output.
answer() {
    local rc=0 out=""
    if [ "$1" = EOF ]; then
        out="$( (confirm_or_abort "Wipe it?") </dev/null 2>&1)" || rc=$?
    else
        out="$(printf '%s\n' "$1" | (confirm_or_abort "Wipe it?") 2>&1)" || rc=$?
    fi
    printf '%s %s' "$rc" "$out"
}

ok "a typed yes goes ahead"       "$(answer yes)" "0 Wipe it? Type 'yes' to confirm: "
ok "anything else aborts"         "$(answer y)" "1 Wipe it? Type 'yes' to confirm: Aborted"
ok "so does the end of input"     "$(answer EOF)" "1 Wipe it? Type 'yes' to confirm: Aborted"

# --- what a suite inherits -----------------------------------------------------

# Usage: as_caller <command...> - with another install, a log level and a selection exported.
as_caller() {
    PROJECT_DIR=/elsewhere ENV_FILE=/elsewhere/settings LOG_LEVEL=debug COMPOSE_PROFILES=headplane \
        PYTHONPATH="$TESTS_DIR" "$@"
}

# testlib.py resolves symlinks, REPO_DIR does not.
real_repo="$(cd "$REPO_DIR" && pwd -P)"
# shellcheck disable=SC2016
ok "a shell suite drops the caller's install, log level and selection" \
    "$(as_caller sh -c '. "$0/testlib.sh"; echo "${PROJECT_DIR-}${ENV_FILE-}${LOG_LEVEL-}${COMPOSE_PROFILES-}"' "$TESTS_DIR")" ""
ok "  and so does a Python one" "$(as_caller python3 -c '
import os, testlib
pilib = testlib.load_script("pilib.py")
print(pilib.PROJECT_DIR, pilib.ENV_FILE.parent, pilib.LOG_THRESHOLD, os.environ.get("COMPOSE_PROFILES"))')" \
    "$real_repo $real_repo 6 None"

# --- log levels ----------------------------------------------------------------

# Usage: logged <LOG_LEVEL> [LOG_STYLE] - what each level prints, one line per call.
logged() {
    LOG_LEVEL="$1" LOG_STYLE_OVERRIDE="${2:-}" SCRIPT_NAME=t sh -c '
        . "$0/scripts/lib.sh"
        [ -z "$LOG_STYLE_OVERRIDE" ] || LOG_STYLE="$LOG_STYLE_OVERRIDE"
        log_debug d; log i; log_warn w; log_error e
    ' "$REPO_DIR" 2>&1 | sed 's/ [0-9][0-9]:[0-9][0-9]:[0-9][0-9]//' | tr '\n' '|'
}

ok "info by default, debug hidden"  "$(logged '')" "[t] i|[t] WARNING: w|[t] ERROR: e|"
ok "debug shows everything"         "$(logged debug)" "[t] d|[t] i|[t] WARNING: w|[t] ERROR: e|"
ok "warn keeps the problems only"   "$(logged warn)" "[t] WARNING: w|[t] ERROR: e|"
ok "an unknown level reads as info" "$(logged loud)" "[t] i|[t] WARNING: w|[t] ERROR: e|"
ok "a pipe gets no colour"          "$(logged '' | grep -c "$(printf '\033')")" 0
ok "the journal gets a priority"    "$(logged '' journal)" "<6>[t] i|<4>[t] WARNING: w|<3>[t] ERROR: e|"

# --- wait_for_cmd and wait_until -----------------------------------------------

# Usage: succeeds_from <n> - fails until its <n>th call, counted in $WORK/attempts.
succeeds_from() {
    echo x >>"$WORK/attempts"
    [ "$(wc -l <"$WORK/attempts")" -ge "$1" ]
}

: >"$WORK/attempts"
ok "a command is retried until it succeeds" \
    "$(wait_for_cmd 5 0 succeeds_from 3 && wc -l <"$WORK/attempts")" 3
: >"$WORK/attempts"
ok "and tried no more than asked" \
    "$(wait_for_cmd 4 0 succeeds_from 9 || wc -l <"$WORK/attempts")" 4
ok "a timeout is logged as an error" \
    "$(SCRIPT_NAME=t sh -c '. "$0/scripts/lib.sh"; wait_until "the thing" 2 0 false' "$REPO_DIR" 2>&1 \
        | sed 's/ [0-9][0-9]:[0-9][0-9]:[0-9][0-9]//')" "[t] ERROR: Timed out waiting for the thing"

# --- docker_dns_address --------------------------------------------------------
#
# Every docker_curl asks it, so the common case must not inspect every container
# on the network: a service name or a container name is one inspect, and only an
# alias falls back to the scan.

mkdir -p "$WORK/bin"
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
echo "$1" >>"$DOCKER_CALLS"
case "$1" in
    compose) printf 'traefik\nkavita\n' ;;
    ps) printf 'c1\nc2\nc3\n' ;;
    inspect)
        # inspect --type container --format <format> <container>...
        shift 5
        rc=0
        for ref in "$@"; do
            case "$ref" in
                c1 | pi-trilium) echo "192.0.2.14 pi-trilium trilium c1" ;;
                # Stopped: the format's .State.Running guard prints nothing.
                c2 | pi-old) echo "" ;;
                c3 | pi-gluetun) echo "192.0.2.30 pi-gluetun gluetun proxy" ;;
                *) rc=1 ;;
            esac
        done
        exit "$rc"
        ;;
esac
STUB
chmod +x "$WORK/bin/docker"

# Usage: traced <command> [args...] - its output, then the docker calls it took,
# each on one line.
traced() {
    : >"$WORK/docker-calls"
    printf '%s|%s' \
        "$(PATH="$WORK/bin:$PATH" DOCKER_CALLS="$WORK/docker-calls" "$@" | tr '\n' ' ')" \
        "$(tr '\n' ' ' <"$WORK/docker-calls")"
}

ok "a service name is one inspect"       "$(traced docker_dns_address trilium)" "192.0.2.14 |inspect "
ok "so is a container name"              "$(traced docker_dns_address pi-trilium)" "192.0.2.14 |inspect "
ok "an alias falls back to the scan"     "$(traced docker_dns_address proxy)" "192.0.2.30 |inspect ps inspect "
ok "a stopped container answers nothing" "$(traced docker_dns_address old)" "|inspect ps inspect "
ok "nor does an unknown name"            "$(traced docker_dns_address nosuch)" "|inspect ps inspect "

# --- selected_services ---------------------------------------------------------
#
# Each render loads the whole project, so a hook reuses the one stack-up.sh
# exports and renders only when run on its own.

ok "the exported selection is reused" \
    "$(SELECTED_SERVICES='traefik gluetun ' traced selected_services)" "traefik gluetun |"
ok "a run on its own renders it" \
    "$(SELECTED_SERVICES='' traced selected_services)" "traefik kavita |compose "
ok "a selected service is found" \
    "$(SELECTED_SERVICES='traefik gluetun' service_selected gluetun && echo yes)" yes
ok "and only by its whole name" \
    "$(SELECTED_SERVICES='traefik gluetun' service_selected glue || echo no)" no

# --- docker_curl_resolve -------------------------------------------------------
#
# Every bootstrap request goes through these pins: a URL left unpinned makes the
# host's resolver look up a compose service name, and a wrong port pins nothing.

docker_dns_address() {
    case "$1" in
        trilium) echo 192.0.2.14 ;;
        pi-audiobookshelf) echo 192.0.2.20 ;;
    esac
}

# Usage: pins <curl args...> - prints the status, then the pins on one line.
pins() {
    local rc=0 out=""
    out="$(docker_curl_resolve "$@" 2>/dev/null)" || rc=$?
    printf '%s %s' "$rc" "$(printf '%s' "$out" | tr '\n' ' ')"
}

ok "a service name and its port"  "$(pins -H 'X: y' http://trilium:8080/api/setup)" "0 --resolve trilium:8080:192.0.2.14"
ok "the scheme's default port"    "$(pins -X POST http://pi-audiobookshelf/login)" "0 --resolve pi-audiobookshelf:80:192.0.2.20"
ok "a query and no path"          "$(pins 'https://trilium?a=b')" "0 --resolve trilium:443:192.0.2.14"
ok "userinfo is not the host"     "$(pins http://bot@trilium:8080/)" "0 --resolve trilium:8080:192.0.2.14"
ok "an IP literal is left alone"  "$(pins http://127.0.0.1:8080/api)" "0 "
ok "and so is localhost"          "$(pins http://localhost:9696/)" "0 "
ok "a name nobody answers fails"  "$(pins http://nosuch:80/)" "6 "

# --- docker_curl_send_json -----------------------------------------------------
#
# A `set -e` hook assigns the status it prints: a failing curl would end the hook
# there, before it reports the failure. Nothing listens on port 1.
ok "a service that does not answer has no status" \
    "$(set -e; code="$(echo '{}' | docker_curl_send_json POST http://127.0.0.1:1/ 2>/dev/null)"; echo "went on: $code")" \
    "went on: 000"

# --- headscale_api_key_to_replace ---------------------------------------------
#
# The shape `headscale apikeys list --output json` prints at the pinned tag
# (cmd/headscale/cli/api_key.go, hscontrol/types/api_key.go): encoding/json over
# the protobuf ApiKey, so a masked prefix and a Timestamp of seconds and nanos.
# Read from upstream's source, not from a live Headscale.
NOW="$(date +%s)"
DAY=86400
HEADSCALE_LIST="[
  {\"id\": 3, \"prefix\": \"hskey-api-fixtureKeyA1-***\", \"expiration\": {\"seconds\": $((NOW + 90 * DAY)), \"nanos\": 5}},
  {\"id\": 4, \"prefix\": \"hskey-api-fixtureKeyB2-***\", \"expiration\": {\"seconds\": $((NOW + 10 * DAY))}},
  {\"id\": 5, \"prefix\": \"legacy1***\", \"expiration\": {\"seconds\": $((NOW - DAY))}},
  {\"id\": 6, \"prefix\": \"hskey-api-fixtureKeyC3-***\"},
  {\"id\": 7, \"prefix\": \"hskey-api-fixtureKeyD4-***\", \"expiration\": \"2020-01-01T00:00:00.5Z\"}
]"

docker() {
    case "$*" in
        *"apikeys list --output json") printf '%s' "$HEADSCALE_LIST" ;;
        *) return 1 ;;
    esac
}

# Usage: to_replace <key> - prints the status, then the id to replace.
to_replace() {
    local rc=0 out=""
    out="$(headscale_api_key_to_replace "$1" 2>/dev/null)" || rc=$?
    printf '%s %s' "$rc" "$out"
}

ok "a key far from expiry is kept"         "$(to_replace hskey-api-fixtureKeyA1-secret)" "0 "
ok "one inside the margin is replaced"     "$(to_replace hskey-api-fixtureKeyB2-secret)" "0 4"
ok "a legacy key is matched too"           "$(to_replace legacy1.secret)" "0 5"
ok "a key with no expiry is kept"          "$(to_replace hskey-api-fixtureKeyC3-secret)" "0 "
ok "an expiry of another shape fails"      "$(to_replace hskey-api-fixtureKeyD4-secret)" "1 "
ok "a key Headscale no longer lists fails" "$(to_replace hskey-api-fixtureKeyZ9-secret)" "1 "
HEADSCALE_LIST='{"api_keys": [{"id": 4, "prefix": "hskey-api-fixtureKeyB2-***"}]}'
ok "a list of another shape fails"         "$(to_replace hskey-api-fixtureKeyB2-secret)" "1 "
HEADSCALE_LIST='[{"id": 8, "prefix": "***"}]'
ok "an empty prefix matches nothing"       "$(to_replace hskey-api-fixtureKeyB2-secret)" "1 "
HEADSCALE_LIST=''
ok "an empty answer fails"                 "$(to_replace hskey-api-fixtureKeyA1-secret)" "1 "
docker() { return 1; }
ok "an unreachable Headscale fails"        "$(to_replace hskey-api-fixtureKeyA1-secret)" "1 "

# --- container_json ------------------------------------------------------------
#
# Its callers write the answer back: {} for a file that is there would drop
# every setting they do not manage.

# The container's files are the host's here; $EXEC_STATUS is an exec that never
# ran, which docker reports as 1 when the container has stopped.
docker() {
    [ "$1 $2" = "exec pi-service" ] || return 1
    shift 2
    [ -z "$EXEC_STATUS" ] || return "$EXEC_STATUS"
    "$@"
}

# Usage: json_of <path> [exec status] - prints the status, then the answer.
json_of() {
    local rc=0 out=""
    out="$(EXEC_STATUS="${2:-}" container_json pi-service "$1" 2>/dev/null)" || rc=$?
    printf '%s %s' "$rc" "$out"
}

SETTINGS="$WORK/settings.json"
ok "a file that is not there yet is {}"  "$(json_of "$SETTINGS")" "0 {}"
printf '{\n  "kept": 1\n}\n' >"$SETTINGS"
ok "one that is there is its content"    "$(json_of "$SETTINGS")" '0 {"kept":1}'
ok "a container that stopped fails"      "$(json_of "$SETTINGS" 1)" "1 "
ok "so does one killed during the read"  "$(json_of "$SETTINGS" 137)" "1 "
ok "and a read that fails"               "$(json_of "$WORK/failing-disk")" "1 "
for damaged in '' '{"kept": 1' '["kept"]' '{} {}'; do
    printf '%s' "$damaged" >"$SETTINGS"
    ok "a file holding [$damaged] fails" "$(json_of "$SETTINGS")" "1 "
done

# --- get_oidc_secret -------------------------------------------------------------
#
# Its callers write what it returns without looking at it, so it has to fail when
# there is nothing to return.

# What the authelia container's own copy holds.
compose() { printf '%s' "$IN_CONTAINER"; }

resolve_data_location_path() { printf '%s' "$WORK/oidc"; }
mkdir -p "$WORK/oidc/authelia-config/secrets"
printf '%s\n' "$AWKWARD" >"$WORK/oidc/authelia-config/secrets/oidc_written_secret.txt"
: >"$WORK/oidc/authelia-config/secrets/oidc_empty_secret.txt"
IN_CONTAINER=""
ok "a client's secret is the file's content" "$(get_oidc_secret written || echo failed)" "$AWKWARD"
ok "  an empty file fails"                   "$(get_oidc_secret empty || echo failed)" failed
ok "  and so does a missing one"             "$(get_oidc_secret missing || echo failed)" failed
IN_CONTAINER="$AWKWARD"
ok "  unless the container can read it"      "$(get_oidc_secret missing || echo failed)" "$AWKWARD"

# --- new_audiobookshelf_api_key -------------------------------------------------

err="$(new_audiobookshelf_api_key http://pi-audiobookshelf token reader "" 2>&1)" && rc=0 || rc=$?
ok "no account to create a key for is refused, not replaced by the caller's" "$rc" 1
contains "  with an error that says so" "$err" "no Audiobookshelf account to create the API key 'reader' for"

# --- arr_api_key_from_xml ------------------------------------------------------

ok "an *arr config.xml yields its key" \
    "$(printf '<Config>\n  <Port>9696</Port>\n  <ApiKey>0123abcd</ApiKey>\n</Config>\n' | arr_api_key_from_xml)" 0123abcd
ok "a config with no key yields nothing" "$(printf '<Config></Config>\n' | arr_api_key_from_xml)" ""

finish
