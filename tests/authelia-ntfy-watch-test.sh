#!/bin/sh
# Tests for how scripts/authelia-ntfy-watch.sh groups the events of Authelia's
# log, and pauses after a publication that failed. That each line is read as
# Authelia words it is tests/authelia-contract.py's to say. Stubs stand for
# docker, curl, the clock and the wait before a reconnection, which ends the
# run: nothing touches the real stack. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/bin"

cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$1" in
    ps) echo pi-authelia ;;
    logs) cut -d' ' -f2- "$WORK/events" ;;
esac
STUB

# The script asks for the time once per event it recognises.
cat >"$WORK/bin/date" <<'STUB'
#!/bin/sh
[ "$*" = "+%s" ] || exec /bin/date "$@"
echo x >>"$WORK/asked"
sed -n "$(wc -l <"$WORK/asked")p" "$WORK/events" | cut -d' ' -f1 | tee "$WORK/now"
STUB

# Records each alert on a line, then fails while the clock is before $NTFY_BACK_AT.
cat >"$WORK/bin/curl" <<'STUB'
#!/bin/sh
cat >/dev/null
while [ "$#" -gt 0 ]; do
    case "$1" in
        Title:*) title="${1#Title: Authelia: }" ;;
        --data-binary) said="$(printf '%s\n' "$2" | sed -n 's/^\(User\|IP\|Reason\): / /p' | tr -d '\n')" ;;
    esac
    shift
done
echo "$title$said" >>"$WORK/published"
[ "$(cat "$WORK/now")" -ge "${NTFY_BACK_AT:-0}" ]
STUB

cat >"$WORK/bin/sleep" <<'STUB'
#!/bin/sh
kill "$PPID"
STUB
chmod +x "$WORK/bin/"*

echo NTFY_AUTHELIA_PASSWORD=stub >"$WORK/credentials"

# A line of the log, after the second it is written at. The hold-off counts from
# a failure at 0, so the clock starts late.
# Usage: event <second> <message> <address>
event() {
    echo "$((1000000 + $1)) time=\"T\" level=error msg=\"$2\" method=POST path=/api/x remote_ip=$3"
}
failed_login() { event "$1" "Unsuccessful 1FA authentication attempt by user '$2'" "$3"; }
banned() { event "$1" "Unsuccessful 1FA authentication attempt by user '$2' and they are banned until $4" "$3"; }
dead_grant() { event "$1" "Access Request failed with error: $3" "$2"; }

# Runs the script over the events on stdin, and prints what it published.
# Usage: watch [NAME=value for the script...]
watch() {
    cat >"$WORK/events"
    : >"$WORK/asked"
    : >"$WORK/published"
    env PATH="$WORK/bin:$PATH" NTFY_ENV_FILE="$WORK/credentials" NTFY_URL=http://ntfy.example "$@" \
        sh "$REPO_DIR/scripts/authelia-ntfy-watch.sh" 2>/dev/null || true
    cat "$WORK/published"
}

ok "the same failure within a minute is one alert, and one more after it" "$({
    failed_login 0 alice 10.0.0.1
    failed_login 59 alice 10.0.0.1
    failed_login 60 alice 10.0.0.1
} | watch)" "failed login alice 10.0.0.1
failed login alice 10.0.0.1"

ok "another account, another address and a ban each have their own" "$({
    failed_login 0 alice 10.0.0.1
    failed_login 1 bob 10.0.0.1
    failed_login 2 alice 10.0.0.2
    banned 3 alice 10.0.0.1 11PM
    banned 4 alice 10.0.0.1 12PM
    failed_login 5 bob 10.0.0.1
} | watch)" "failed login alice 10.0.0.1
failed login bob 10.0.0.1
failed login alice 10.0.0.2
user banned alice 10.0.0.1"

ok "a client's dead grant is told once an hour, and again when its reason changes" "$({
    dead_grant 0 172.30.0.5 expired
    failed_login 10 alice 10.0.0.1
    dead_grant 1800 172.30.0.5 expired
    dead_grant 1801 172.30.0.5 secret
    dead_grant 3600 172.30.0.5 expired
} | watch)" "OIDC grant rejected 172.30.0.5 expired
failed login alice 10.0.0.1
OIDC grant rejected 172.30.0.5 secret
OIDC grant rejected 172.30.0.5 expired"

ok "an event pushed out of the memory is told again" "$({
    failed_login 0 alice 10.0.0.1
    failed_login 1 bob 10.0.0.1
    failed_login 2 carol 10.0.0.1
    failed_login 3 carol 10.0.0.1
    failed_login 4 alice 10.0.0.1
} | watch AUTHELIA_NTFY_SEEN_MAX=2)" "failed login alice 10.0.0.1
failed login bob 10.0.0.1
failed login carol 10.0.0.1
failed login alice 10.0.0.1"

ok "a failed publication holds the others for a minute, then its event is told" "$({
    failed_login 0 alice 10.0.0.1
    failed_login 30 bob 10.0.0.1
    failed_login 60 alice 10.0.0.1
    failed_login 61 bob 10.0.0.1
} | watch NTFY_BACK_AT=1000060)" "failed login alice 10.0.0.1
failed login alice 10.0.0.1
failed login bob 10.0.0.1"

ok "a line that is no failure publishes nothing" "$(event 0 "Startup complete" - | watch)" ""

finish
