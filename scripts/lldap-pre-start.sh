#!/bin/sh
# Renders the connection string LLDAP reads through LLDAP_DATABASE_URL_FILE,
# with its role's own password (OWN_PASSWORD_SERVICES in
# config/postgres/init-databases.sh). Idempotent.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

# 0644: LLDAP reads it as uid 1000, whoever owns the project here; the 0700
# directory guards it on the host.
render_postgres_url postgres lldap "$(resolve_data_location_path)/lldap-secrets/database_url" 644
