#!/bin/sh
# Tests for scripts/dockhand-oidc-bootstrap.sh when Dockhand's ntfy password is
# missing: every setting is made, then the hook fails. Dockhand, its database and
# Authelia are stubs, in place of the functions main() calls. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/config/ntfy" "$WORK/bin"
cp "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'HOST_NAME=pi.example\n' >"$WORK/settings"
ENV_FILE="$WORK/settings"
export ENV_FILE

# A function renamed in the hook escapes its stub: it must not reach the host's Dockhand.
printf '#!/bin/sh\nexit 1\n' >"$WORK/bin/docker"
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"

# As from the second start on: the local sign-in is closed.
{
    sed '/^main "\$@"$/d' "$REPO_DIR/scripts/dockhand-oidc-bootstrap.sh"
    cat <<'STUBS'
ensure_authelia_dockhand_materials() { :; }
wait_for_container() { :; }
wait_for_dockhand_http() { :; }
dockhand_api_get() { echo '{"authEnabled": true}'; }
verify_dockhand_provider_visibility() { :; }
verify_dockhand_auth_public_session() { :; }
get_oidc_secret() { echo secret; }
configure_dockhand_via_db() { echo configured; }
main
STUBS
} >"$WORK/scripts/dockhand-oidc-bootstrap.sh"

# Usage: bootstrap <ntfy.env's content>
bootstrap() {
    printf "$1" >"$WORK/config/ntfy/ntfy.env"
    rc=0
    out="$(sh "$WORK/scripts/dockhand-oidc-bootstrap.sh" 2>"$WORK/log")" || rc=$?
}

bootstrap 'NTFY_DOCKHAND_PASSWORD=pw\n'
ok "a Dockhand that takes every setting succeeds" "$rc $out" "0 configured"

bootstrap ''
ok "a missing ntfy password fails the hook, once the settings are made" "$rc $out" "1 configured"
contains "  which the log names" "$(cat "$WORK/log")" "ERROR: NTFY_DOCKHAND_PASSWORD not found"

finish
