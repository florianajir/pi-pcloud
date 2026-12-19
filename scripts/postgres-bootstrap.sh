#!/bin/sh
# Keep the shared cluster in the shape config/postgres/init-databases.sh creates
# it: one role and database per Postgres-backed service, the superuser without a
# password, and each database of SUPERUSER_EXTENSIONS with a role that is no
# superuser and its extensions at the versions the running postgres image ships.
# A post-start hook (scripts/stack-up.sh), and a pre-start one on `make enable`
# (scripts/services.sh). Idempotent, cheap, and safe on every boot.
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
# once it is healthy. The hook is one psql round-trip against a database Immich
# spends far longer migrating, so it normally wins — and when it does not,
# `restart: unless-stopped` costs one immich-server restart, not an outage.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

PG_CONTAINER="${PG_CONTAINER:-pi-postgres}"

# pg_available_extensions comes back in no particular order, and an extension's
# upgrade script may need its dependency updated first (vchord requires vector).
# Rather than hardcode that graph, retry the whole pass while it makes progress.
MAX_PASSES=4

if ! container_is_running "$PG_CONTAINER"; then
    log "$PG_CONTAINER is not running, skipping"
    exit 0
fi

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

# The SQL init-databases.sh runs for one service, minus its ELSE ALTER branch.
# Heredoc on stdin, never argv: the host's process table is world-readable.
create_role_and_database() {
    service="$1"
    password_sql="$2"

    psql_postgres <<EOF
DO \$\$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '$service') THEN
        CREATE USER "$service" WITH ENCRYPTED PASSWORD '$password_sql';
    END IF;
END
\$\$;
SELECT 'CREATE DATABASE "$service"'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = '$service')
\gexec
GRANT ALL PRIVILEGES ON DATABASE "$service" TO "$service";
ALTER DATABASE "$service" OWNER TO "$service";

\connect "$service"
GRANT ALL ON SCHEMA public TO "$service";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO "$service";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO "$service";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON FUNCTIONS TO "$service";
EOF
}

# What init-databases.sh creates as postgres for <database>, if anything.
# Separate connection: the database this installs into has just been created,
# so the heredoc above could not have reached it.
create_superuser_extensions() {
    for entry in $(superuser_extensions); do
        [ "${entry%%:*}" = "$1" ] || continue
        for extension in $(printf '%s' "${entry#*:}" | tr ',' ' '); do
            printf 'CREATE EXTENSION IF NOT EXISTS %s CASCADE;\n' "$extension"
        done | psql_on "$1" || {
            log_warn "could not create the $1 extensions (${entry#*:})"
            return 0
        }
    done
}

ensure_service_roles() {
    services="$(postgres_backed_services)"
    # An empty parse is a renamed variable, not a cluster with no services, and
    # would silently turn this whole pass into a no-op.
    if [ -z "$services" ]; then
        log_warn "no SERVICES list in config/postgres/init-databases.sh; skipping role check"
        return 0
    fi

    # One round-trip for the whole list: the `docker exec` around it costs far
    # more than the query, and this runs on every boot. Role *and* database, so
    # an interrupted first run that left one without the other is repaired too.
    existing="$(psql_postgres -c \
        "SELECT rolname FROM pg_roles INTERSECT SELECT datname FROM pg_database;")" \
        || { log_warn "could not list the roles in this cluster"; return 0; }

    missing=""
    for service in $services; do
        # Interpolated into SQL below, so it is checked rather than trusted.
        # Being [a-z0-9-] only, it is also a literal grep pattern.
        case "$service" in
            *[!a-z0-9-]*)
                log_warn "ignoring unexpected service name '$service' in the SERVICES list"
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
            log_warn "no password to create the $service role with; it stays missing"
            continue
        fi
        if ! create_role_and_database "$service" "$(sql_escape "$password")" >/dev/null; then
            log_warn "could not create the $service role and database"
            continue
        fi
        log "$service: created the missing role/database (it joined this cluster after it was initialised)"
        # Without them, a first migration fails on "permission denied to create
        # extension": init-databases.sh pre-creates them as postgres.
        create_superuser_extensions "$service" >/dev/null
    done
}

# --- A role whose extensions postgres creates must not be a superuser ---

ensure_not_superuser() {
    is_super="$(psql_postgres -c \
        "SELECT rolsuper FROM pg_roles WHERE rolname = '$1';")" \
        || { log_warn "could not read the $1 role's attributes"; return 0; }

    case "$is_super" in
        f)  : ;;
        t)
            if psql_postgres -c "ALTER ROLE \"$1\" WITH NOSUPERUSER;" >/dev/null; then
                log "revoked SUPERUSER from the $1 role (restored or pre-migration cluster)"
            else
                log_warn "could not revoke SUPERUSER from the $1 role"
            fi
            ;;
        '') log "no $1 role in this cluster, nothing to assert" ;;
        *)  log_warn "unexpected rolsuper value '$is_super' for the $1 role" ;;
    esac
}

# --- The superuser must have no password ---
#
# With one, every container holding PASSWORD could log in as postgres over TCP.
# A failure fails the hook: unlike the repairs above, this is the boundary itself.
ensure_superuser_without_password() {
    has_password="$(psql_postgres -c \
        "SELECT rolpassword IS NOT NULL FROM pg_authid WHERE rolname = 'postgres';")" \
        || { log_error "could not read whether the postgres superuser has a password"; return 1; }

    case "$has_password" in
        f) log_debug "the postgres superuser has no password" ;;
        t)
            psql_postgres -c 'ALTER ROLE postgres WITH PASSWORD NULL;' >/dev/null \
                || { log_error "could not remove the postgres superuser's password"; return 1; }
            log "removed the postgres superuser's password: TCP logins as postgres are refused"
            ;;
        *)
            log_error "unexpected answer '$has_password' about the postgres superuser's password"
            return 1
            ;;
    esac
}

# --- A database's extensions must match the image ---

# Usage: outdated_count <database>
outdated_count() {
    psql_on "$1" -c "
        SELECT count(*) FROM pg_available_extensions
        WHERE installed_version IS NOT NULL
          AND installed_version IS DISTINCT FROM default_version;"
}

# No ON_ERROR_STOP: one extension whose dependency has not been updated yet must
# not abort the others, or the retry below would replay the same failing order
# forever. psql still reports each failure on stderr, and the count is the
# authority on whether the pass actually worked.
# Usage: update_pass <database>
update_pass() {
    docker exec -i "$PG_CONTAINER" psql -U postgres -d "$1" -Atq << 'EOF'
SELECT format('ALTER EXTENSION %I UPDATE', name)
FROM pg_available_extensions
WHERE installed_version IS NOT NULL
  AND installed_version IS DISTINCT FROM default_version
\gexec
EOF
}

# Usage: update_extensions <database>
update_extensions() {
    # Separated from the "not there" case on purpose: a psql that fails (the
    # cluster still in crash recovery, say) also returns an empty string, and
    # reporting that as "no such database" would send the reader looking in
    # entirely the wrong place for why the extension update was skipped.
    has_db="$(psql_postgres -c \
        "SELECT 1 FROM pg_database WHERE datname = '$1';")" \
        || { log_warn "could not list the databases in this cluster"; return 0; }

    if [ "$has_db" != "1" ]; then
        log_debug "no $1 database in this cluster, skipping extension updates"
        return 0
    fi

    remaining="$(outdated_count "$1")" \
        || { log_warn "could not read the $1 extension versions"; return 0; }

    pass=0
    while [ "$remaining" != "0" ] && [ "$pass" -lt "$MAX_PASSES" ]; do
        pass=$((pass + 1))
        update_pass "$1" || true

        previous="$remaining"
        remaining="$(outdated_count "$1")" \
            || { log_warn "could not re-read the $1 extension versions"; return 0; }

        # A pass that changed nothing will not change anything next time either.
        [ "$remaining" != "$previous" ] || break
    done

    if [ "$remaining" = "0" ]; then
        if [ "$pass" -eq 0 ]; then
            log_debug "$1 extensions are current"
        else
            log "$1 extensions updated in $pass pass(es)"
        fi
    else
        log_warn "$remaining $1 extension(s) still outdated after $pass pass(es); see the psql errors above"
    fi
}

ensure_service_roles
for entry in $(superuser_extensions); do
    ensure_not_superuser "${entry%%:*}"
    update_extensions "${entry%%:*}"
done
# Last, because a failure here ends the hook and must not skip the repairs above.
ensure_superuser_without_password
