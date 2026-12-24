#!/bin/sh
# Tests for when scripts/forgejo-oidc-bootstrap.sh fails: a Forgejo that nobody
# can sign in to through Authelia has to show in its exit status, which CI's
# boot and `make enable` read. Stub `docker` plays Forgejo. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

AUTHELIA="$WORK/data/authelia-config"
FINGERPRINT="$WORK/data/forgejo/.oidc-source-fingerprint"
mkdir -p "$WORK/scripts" "$WORK/bin" "$AUTHELIA/secrets"
cp "$REPO_DIR/scripts/forgejo-oidc-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'HOST_NAME=test.local\nDATA_LOCATION=%s\n' "$WORK/data" >"$WORK/.env"

# FAILS: what goes wrong, one of the words below. $WORK/source: the source
# Forgejo holds; $WORK/calls: what was written to it, and its restarts.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    ps*) [ "$FAILS" = stopped ] || echo pi-forgejo ;;
    inspect*)
        case "$FAILS" in
            health) echo starting ;;
            comeback) if [ -s "$WORK/calls" ]; then echo starting; else echo healthy; fi ;;
            *) echo healthy ;;
        esac
        ;;
    *"compose"*" restart forgejo"*) echo restart >>"$WORK/calls"; [ "$FAILS" != restart ] ;;
    *"compose"*) exit 1 ;;
    *"auth list"*) printf 'ID\tName\t\tType\tEnabled\n'; cat "$WORK/source" ;;
    *add-oauth*)
        echo add >>"$WORK/calls"
        [ "$FAILS" != write ] || exit 1
        printf '1\tauthelia\tOAuth2\ttrue\n' >"$WORK/source"
        ;;
    *update-oauth*) echo update >>"$WORK/calls"; [ "$FAILS" != write ] ;;
    *.well-known/openid-configuration*) [ "$FAILS" != discovery ] ;;
    *) echo "unexpected: docker $*" >&2; exit 1 ;;
esac
STUB
printf '#!/bin/sh\n' >"$WORK/bin/sleep"
chmod +x "$WORK/bin/docker" "$WORK/bin/sleep"
PATH="$WORK/bin:$PATH"
export PATH

# A Forgejo that was never configured, next to an Authelia that is ready.
fresh() {
    rm -rf "$WORK/data/forgejo"
    mkdir -p "$WORK/data/forgejo"
    : >"$WORK/source"
    echo 'client_id: forgejo' >"$AUTHELIA/configuration.yml"
    echo secret >"$AUTHELIA/secrets/oidc_forgejo_secret.txt"
}

# Usage: bootstrap [what goes wrong]
bootstrap() {
    : >"$WORK/calls"
    rc=0
    FAILS="${1:-}" env -u PROJECT_DIR -u ENV_FILE -u LOG_LEVEL \
        sh "$WORK/scripts/forgejo-oidc-bootstrap.sh" >"$WORK/log" 2>&1 || rc=$?
    log="$(cat "$WORK/log")"
    calls="$(paste -sd' ' "$WORK/calls")"
}

# Usage: fails <description> <what the error names>
fails() {
    ok "$1 fails the hook" "$rc" 1
    contains "  with an error that names the sign-in and the cause" \
        "$(grep 'ERROR: .*sign-in through Authelia' "$WORK/log")" "$2"
}

fresh
bootstrap
ok "a fresh Forgejo gets the source and a restart" "$rc $calls" "0 add restart"
bootstrap
ok "a second run changes nothing and says nothing" "$rc $calls [$log]" "0  []"
bootstrap discovery
ok "  nor needs Authelia for that" "$rc $calls [$log]" "0  []"

echo rotated >"$AUTHELIA/secrets/oidc_forgejo_secret.txt"
bootstrap write
fails "a source Forgejo refuses to update" "update the source"
bootstrap
ok "  and the next run updates it" "$rc $calls" "0 update restart"

fresh
bootstrap stopped
ok "a Forgejo that is not running is left alone" "$rc $calls" "0 "

rm "$AUTHELIA/configuration.yml"
bootstrap
fails "an Authelia without its client files" "client files"

fresh
: >"$AUTHELIA/secrets/oidc_forgejo_secret.txt"
bootstrap
fails "an empty client secret" "client secret"

fresh
bootstrap health
fails "a Forgejo that is not healthy in time" "not healthy"
bootstrap discovery
fails "a discovery document out of reach" "discovery document"
ok "  before anything is written" "$calls" ""
bootstrap write
fails "a source Forgejo refuses to create" "create the source"

bootstrap restart
fails "a Forgejo that does not restart" "not loaded"
check "  and leaves no fingerprint" [ ! -e "$FINGERPRINT" ]
bootstrap
ok "  so the next run restarts it" "$rc $calls" "0 update restart"

fresh
bootstrap comeback
fails "a Forgejo that does not come back from the restart" "since the restart"

finish
