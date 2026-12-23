#!/bin/bash
set -eu

# Runs once from docker-entrypoint-initdb.d, on a fresh PGDATA: one role plus
# one database per Postgres-backed service, sharing $POSTGRES_PASSWORD unless
# OWN_PASSWORD_SERVICES says otherwise. Rotating it is rotate-password.sh's job.

TEMP_SQL=$(mktemp)
trap 'rm -f "$TEMP_SQL"' EXIT

# Escape a value for a single-quoted SQL literal. Mirrors lib.sh's sql_escape,
# which this script cannot source: it runs inside the postgres container, where
# only this one file is mounted. Without it an apostrophe in PASSWORD is a
# syntax error, and ON_ERROR_STOP aborts the entire init.
sql_escape() {
    printf '%s' "$1" | sed "s/'/''/g"
}

# Role name and database name are identical for every service.
SERVICES="immich nextcloud authelia lldap open-webui vaultwarden freshrss forgejo paperless digarr"

# Roles a container holding PASSWORD must not open, each with a password file
# from scripts/postgres-pre-start.sh. Kept out of rotate-password.sh; on an
# existing cluster, a role added here needs `make rotate-secret TARGET=postgres-roles`.
OWN_PASSWORD_SERVICES="vaultwarden authelia lldap paperless digarr"
OWN_PASSWORD_DIR=/run/secrets/postgres

role_password() {
    case " $OWN_PASSWORD_SERVICES " in
        *" $1 "*)
            if [ ! -s "$OWN_PASSWORD_DIR/$1" ]; then
                echo "no password file for the $1 role in $OWN_PASSWORD_DIR" >&2
                return 1
            fi
            cat "$OWN_PASSWORD_DIR/$1"
            ;;
        *) printf '%s' "$POSTGRES_PASSWORD" ;;
    esac
}

for service in $SERVICES; do
    # Two assignments: a failure inside a nested substitution would not stop set -e.
    password=$(role_password "$service")
    PASSWORD_SQL=$(sql_escape "$password")
    cat >> "$TEMP_SQL" << EOF
-- $service
DO \$\$
BEGIN
	IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '$service') THEN
		CREATE USER "$service" WITH ENCRYPTED PASSWORD '$PASSWORD_SQL';
	ELSE
		ALTER USER "$service" WITH ENCRYPTED PASSWORD '$PASSWORD_SQL';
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
\connect postgres

EOF
done

# Extensions the postgres superuser creates, as <database>:<extension>[,...],
# so the database's own role needs no SUPERUSER: vchord's control file demands
# one, and the immich role shares this instance with the vaultwarden, authelia
# and lldap databases while Immich is the only service here reachable without
# Authelia forward-auth. See
# https://docs.immich.app/administration/postgres-standalone/ ("without
# superuser"). scripts/postgres-bootstrap.sh reads this list too, to keep those
# roles without SUPERUSER and to update the extensions after an image bump.
SUPERUSER_EXTENSIONS="immich:vchord,earthdistance"

for entry in $SUPERUSER_EXTENSIONS; do
    printf '\\connect "%s"\n' "${entry%%:*}"
    for extension in $(printf '%s' "${entry#*:}" | tr ',' ' '); do
        printf 'CREATE EXTENSION IF NOT EXISTS %s CASCADE;\n' "$extension"
    done
    printf '\\connect postgres\n'
done >> "$TEMP_SQL"

# Every service holding PASSWORD could otherwise log in as postgres over TCP.
# With no password scram refuses it there, while the local socket still trusts
# `docker exec ... psql -U postgres`.
cat >> "$TEMP_SQL" << 'EOF'
ALTER ROLE postgres WITH PASSWORD NULL;
EOF

psql -v ON_ERROR_STOP=1 --username postgres --dbname postgres < "$TEMP_SQL"
