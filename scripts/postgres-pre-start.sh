#!/bin/sh
# Generates the password of every Postgres role that keeps one of its own
# (OWN_PASSWORD_SERVICES in config/postgres/init-databases.sh). Before the
# cluster can start, because init-databases.sh reads them when it creates the
# roles; the services and backrest read the same files. Not gated on a profile:
# the cluster creates every role at once, enabled or not. Rotate them with
# `make rotate-secret TARGET=postgres-roles`. Idempotent.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

SECRETS_DIR="$(resolve_data_location_path)/authelia-config/secrets"
# Mounted into postgres, whose init script runs as uid 999. This hook runs as
# root or as the project owner and can hand a file to neither, so the
# directory is 0755 and the files 0644: the 0700 secrets directory around them
# protects them on the host, as it does the Grafana client secret.
ROLE_DIR="$(postgres_role_password_dir)"

# An absent line is a renamed variable, not a list that is empty on purpose,
# and would leave every role on PASSWORD without a word.
grep -q '^OWN_PASSWORD_SERVICES=' "$PROJECT_DIR/config/postgres/init-databases.sh" ||
    die "no OWN_PASSWORD_SERVICES line in config/postgres/init-databases.sh"

mkdir -p "$ROLE_DIR"
safe_chmod 700 "$SECRETS_DIR"
safe_chmod 755 "$ROLE_DIR"

for role in $(postgres_own_password_roles); do
    # The name becomes a path here and an identifier in rotate-secret.sh's SQL.
    case "$role" in
        *[!a-z0-9-]*) die "unexpected role name '$role' in OWN_PASSWORD_SERVICES" ;;
    esac
    # -s, not -f: an empty leftover would become the role's password.
    if [ ! -s "$ROLE_DIR/$role" ]; then
        write_file_atomic "$ROLE_DIR/$role" generate_secret ||
            die "could not generate the Postgres password of the $role role"
        log "Generated the Postgres password of the $role role"
    fi
    safe_chmod 644 "$ROLE_DIR/$role"
done

fix_ownership "$ROLE_DIR"
