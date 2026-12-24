#!/bin/sh
# Keep the shared cluster in the shape config/postgres/init-databases.sh creates
# it: one role and database per Postgres-backed service, the superuser without a
# password, and each database of SUPERUSER_EXTENSIONS with a role that is no
# superuser and its extensions at the versions the running postgres image ships.
# A post-start hook (scripts/stack-up.sh), and a pre-start one on `make enable`
# (scripts/services.sh). Idempotent, cheap, and safe on every boot. A refused
# repair does not stop the others, and fails the hook at the end.
#
# It repairs three things nothing else can:
#
#   * a service whose role init-databases.sh never created, because that script
#     only runs on a fresh PGDATA and the service joined the stack (or
#     COMPOSE_PROFILES) afterwards. Without this it cannot authenticate at all.
#
#   * init-databases.sh only ever runs on a *fresh* PGDATA, from
#     docker-entrypoint-initdb.d. A cluster restored from a dump, or migrated by
#     scripts/pg-major-upgrade.sh (whose pg_dumpall --roles-only faithfully
#     reproduces the source's role attributes), carries whatever the source had
#     — including the SUPERUSER the immich role was created with before the
#     current init script dropped it. The upgrade's target cluster also starts
#     from POSTGRES_PASSWORD, so its superuser has a password again. Re-asserting
#     both here means the cutover runbook cannot forget a step, and a restore
#     cannot silently regress one.
#
#   * immich-server's bootstrap aborts when a newer vchord is available but its
#     own role cannot install it: vchord.control sets `superuser = true`, and
#     the immich role deliberately is not one — it shares this instance with the
#     vaultwarden, authelia and lldap databases. Running ALTER EXTENSION here as
#     postgres is what upstream asks a non-superuser deployment to do, and keeps
#     image bumps hands-off.
#
# Being a post-start hook, this races immich-server's own boot rather than
# preceding it: `compose up -d` returns once immich-server has *started*, not
# once it is healthy. Losing costs one immich-server restart
# (`restart: unless-stopped`), not an outage.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

PG_CONTAINER="${PG_CONTAINER:-pi-postgres}"

if ! container_is_running "$PG_CONTAINER"; then
    log "$PG_CONTAINER is not running, skipping"
    exit 0
fi

failed=0

# Logs what could not be repaired, and has the hook fail at the end.
refused() {
    log_error "$@"
    failed=1
}

# -q drops the command tags, so a query's own output is all that comes back.
# Usage: psql_on <database> [psql args...]
psql_on() {
    database="$1"
    shift
    docker exec -i "$PG_CONTAINER" psql -U postgres -d "$database" -v ON_ERROR_STOP=1 -Atq "$@"
}

psql_postgres() {
    psql_on postgres "$@"
}

# <database>:<extension>[,<extension>] per database whose extensions only the
# superuser may create, read from init-databases.sh rather than restated.
superuser_extensions() {
    sed -n 's/^SUPERUSER_EXTENSIONS="\([^"]*\)".*/\1/p' \
        "$PROJECT_DIR/config/postgres/init-databases.sh"
}

# --- A service enabled after the cluster was created has no role ---
#
# config/postgres/init-databases.sh runs once, from docker-entrypoint-initdb.d
# on a *fresh* PGDATA. A Postgres-backed service added to the stack later, or
# left out of COMPOSE_PROFILES until now, therefore finds neither role nor
# database and cannot authenticate at all - `make enable freshrss` on an
# existing install started a container that could only crash-loop.
#
# CREATE, never ALTER: an existing role's password belongs to rotate-password.sh
# or `rotate-secret.sh postgres-roles`, and re-asserting it would undo a
# rotation. A new role gets what its service reads: PASSWORD, or its own file.

# What init-databases.sh does for one service, never altering a role. On stdin,
# as the process table is world-readable. No DO block, no failed statement in the
# server log: either would quote the password of a role that is refused.
create_role_and_database() {
    service="$1"
    password_sql="$2"

    psql_postgres <<EOF
SET log_min_error_statement = panic;
SELECT format('CREATE USER %I PASSWORD %L', '$service', '$password_sql')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '$service')
\gexec
SELECT 'CREATE DATABASE "$service"'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = '$service')
\gexec
GRANT ALL PRIVILEGES ON DATABASE "$service" TO "$service";

\connect "$service"
GRANT ALL ON SCHEMA public TO "$service";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO "$service";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO "$service";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON FUNCTIONS TO "$service";
-- Last: ensure_service_roles takes a database its role owns for complete.
ALTER DATABASE "$service" OWNER TO "$service";
EOF
}

ensure_service_roles() {
    services="$(postgres_backed_services)"
    # An empty parse is a renamed variable, not a cluster with no services, and
    # would silently turn this whole pass into a no-op.
    if [ -z "$services" ]; then
        refused "no SERVICES list in config/postgres/init-databases.sh; no role was checked"
        return 0
    fi

    # One round-trip for the whole list: the `docker exec` around it costs far
    # more than the query, and this runs on every boot. The databases their role
    # owns, so a creation that stopped halfway is found and finished too.
    existing="$(psql_postgres -c \
        "SELECT datname FROM pg_database WHERE datname = pg_get_userbyid(datdba);")" \
        || die "could not list the roles and databases of this cluster; nothing was checked"

    missing=""
    for service in $services; do
        # Interpolated into SQL below, so it is checked rather than trusted.
        # Being [a-z0-9-] only, it is also a literal grep pattern.
        case "$service" in
            *[!a-z0-9-]*)
                refused "unexpected service name '$service' in the SERVICES list; its role was not checked"
                continue
                ;;
        esac
        printf '%s\n' "$existing" | grep -qx -- "$service" || missing="$missing $service"
    done

    [ -n "$missing" ] || return 0

    own_roles=" $(postgres_own_password_roles) "
    for service in $missing; do
        # Never PASSWORD for a role that keeps its own: a file this run cannot
        # read (a non-root `make enable`) must not quietly become the shared one.
        case "$own_roles" in
            *" $service "*) password="$(cat "$(postgres_role_password_dir)/$service" 2>/dev/null || true)" ;;
            *) password="$(get_env_value PASSWORD)" ;;
        esac
        if [ -z "$password" ]; then
            refused "no password to create the $service role with; it stays missing"
            continue
        fi
        if create_role_and_database "$service" "$(sql_escape "$password")"; then
            log "$service: set up its role and database, which this cluster lacked or had half created"
        else
            refused "could not create the $service role and database"
        fi
    done
}

# --- What the superuser alone can repair ---

# Runs in <database> each statement the queries answer: Postgres itself says
# what is to be repaired. Never one holding a password, as they are logged.
# Usage: repair <database> -c <query> [-c <query>]
repair() {
    statements="$(psql_on "$@")" \
        || { refused "could not read what to repair in the $1 database"; return 0; }

    # Not piped into the loop, whose `failed` would be lost with the subshell.
    # /dev/null, or `docker exec -i` would read the statements left.
    while read -r statement; do
        [ -n "$statement" ] || continue
        if psql_on "$1" -c "$statement" </dev/null; then
            log "$1 database: $statement"
        else
            refused "the $1 database refused: $statement"
        fi
    done <<EOF
$statements
EOF
}

# A role whose extensions postgres creates needs no SUPERUSER, and must not keep
# one from a restored cluster.
# Usage: ensure_not_superuser <role>
ensure_not_superuser() {
    repair postgres -c "
        SELECT format('ALTER ROLE %I NOSUPERUSER', rolname)
        FROM pg_roles WHERE rolname = '$1' AND rolsuper;"
}

# The image's versions, then the extensions still missing, without which a first
# migration fails on "permission denied to create extension". By oid: Postgres
# creates a dependency (vector) before the extension that requires it (vchord).
# Usage: ensure_extensions <database> <extension>[,<extension>]
ensure_extensions() {
    repair "$1" -c "
        SELECT format('ALTER EXTENSION %I UPDATE', extname)
        FROM pg_extension JOIN pg_available_extensions ON name = extname
        WHERE installed_version <> default_version
        ORDER BY pg_extension.oid;" -c "
        SELECT format('CREATE EXTENSION IF NOT EXISTS %I CASCADE', wanted)
        FROM unnest('{$2}'::name[]) AS wanted
        WHERE wanted NOT IN (SELECT extname FROM pg_extension);"
}

# With one, every container holding PASSWORD could log in as postgres over TCP.
ensure_superuser_without_password() {
    repair postgres -c "
        SELECT format('ALTER ROLE %I PASSWORD NULL', rolname)
        FROM pg_authid WHERE rolname = 'postgres' AND rolpassword IS NOT NULL;"
}

ensure_service_roles
for entry in $(superuser_extensions); do
    ensure_not_superuser "${entry%%:*}"
    ensure_extensions "${entry%%:*}" "${entry#*:}"
done
ensure_superuser_without_password
exit "$failed"
