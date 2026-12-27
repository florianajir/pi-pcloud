#!/bin/sh
# Tests for scripts/recovery-kit.sh (`make recovery-kit`): a repository the
# values do not open leaves no sheet, and a kit holds the five values, the
# password on its own half. A stub `docker` stands for restic, so no repository
# is opened. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/bin" "$WORK/app/scripts" "$WORK/app/config/backrest" "$WORK/tmp"
cp "$REPO_DIR/scripts/recovery-kit.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/app/scripts/"
CONFIG="$WORK/app/config/backrest/config.json"

# Keeps what restic was given, and answers as the case says.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
printf '%s\n' "$*" >>"$WORK/calls"
while [ "$#" -gt 0 ]; do
    [ "$1" != "--env-file" ] || cat "$2" >"$WORK/given"
    shift
done
[ -z "${REFUSED-}" ] || { echo "$REFUSED" >&2; exit 1; }
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

URI="s3:s3.example/bucket/restic"
S3_SECRET="k$AWKWARD"
REPO_SECRET="p$AWKWARD"

# Usage: configure [secret key]
configure() {
    KEY="${1-$S3_SECRET}" REPO_PASSWORD="$REPO_SECRET" jq -n --arg uri "$URI" '{repos: [
        {id: "usb", uri: "/local", password: "another"},
        {id: "s3", uri: $uri, password: $ENV.REPO_PASSWORD, env: [
            "AWS_ACCESS_KEY_ID=AKEXAMPLE", "AWS_SECRET_ACCESS_KEY=\($ENV.KEY)", "AWS_DEFAULT_REGION=xx-test-1"]}]}' \
        >"$CONFIG"
}

# Sets $rc, $out, $log and $sheets, how many files the run left behind.
kit() {
    rm -f "$WORK/tmp/"* "$WORK/given"
    : >"$WORK/calls"
    rc=0
    out="$(env TMPDIR="$WORK/tmp" "$@" sh "$WORK/app/scripts/recovery-kit.sh" 2>"$WORK/log")" || rc=$?
    log="$(cat "$WORK/log")"
    sheets="$(find "$WORK/tmp" -type f | wc -l | tr -d ' ')"
}

configure
kit REFUSED="Fatal: wrong password or no key found"
ok "a repository the values do not open fails the run" "$rc" 1
ok "  and leaves no file behind" "$sheets" 0
contains "  and restic's reason is shown" "$log" "wrong password or no key found"

kit
ok "a repository the values open gives a kit" "$rc" 0
ok "  one file, and the values given to restic are gone" "$sheets" 1
ok "  nothing on stdout" "$out" ""
kit="$(cat "$WORK/tmp/"*)"
ok "  readable by its owner alone" "$(stat -c %a "$WORK/tmp/"*)" 600
sheet_a="${kit%%CUT HERE*}"
sheet_b="${kit#*CUT HERE}"
for value in "$URI" AKEXAMPLE "$S3_SECRET" xx-test-1; do
    contains "  sheet A holds $value" "$sheet_a" "$value"
done
lacks "  but not the password" "$sheet_a" "$REPO_SECRET"
contains "  which sheet B holds" "$sheet_b" "$REPO_SECRET"
lacks "  without naming the repository" "$sheet_b" "$URI"
for secret in "$S3_SECRET" "$REPO_SECRET"; do
    lacks "  no secret in the log" "$log" "$secret"
    lacks "  nor on docker's command line" "$(cat "$WORK/calls")" "$secret"
    contains "  restic was given what the sheets hold" "$(cat "$WORK/given")" "=$secret"
done

configure ""
kit
ok "a value missing from config.json fails the run" "$rc $sheets" "1 0"
contains "  and is named" "$log" "AWS_SECRET_ACCESS_KEY"
ok "  before restic is called" "$(cat "$WORK/calls")" ""

finish
