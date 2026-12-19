#!/bin/sh
# Generates the password of every Postgres role that keeps one of its own
# (OWN_PASSWORD_SERVICES in config/postgres/init-databases.sh), before the
# cluster can start: init-databases.sh creates the roles with them. Not gated on
# a profile, because the cluster creates every role at once. Idempotent.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

ROLE_DIR="$(postgres_role_password_dir)"
# postgres reads the files as uid 999, which this hook cannot chown to: 0644
# files in a 0755 directory, guarded on the host by this 0700 parent.
GUARD_DIR="$(dirname "$ROLE_DIR")"

# The parser's own pattern: a line it cannot read must stop the boot here, not
# leave the vault's role on PASSWORD.
grep -q '^OWN_PASSWORD_SERVICES="[^"]*"' "$PROJECT_DIR/config/postgres/init-databases.sh" ||
    die "no OWN_PASSWORD_SERVICES=\"...\" line in config/postgres/init-databases.sh"

mkdir -p "$ROLE_DIR"
safe_chmod 700 "$GUARD_DIR"
safe_chmod 755 "$ROLE_DIR"

for role in $(postgres_own_password_roles); do
    # A path here, and an identifier in rotate-secret.sh's SQL.
    case "$role" in
        *[!a-z0-9-]*) die "unexpected role name '$role' in OWN_PASSWORD_SERVICES" ;;
    esac
    ensure_secret_file "$ROLE_DIR/$role" "the Postgres password of the $role role" 644
done

fix_ownership "$GUARD_DIR"
