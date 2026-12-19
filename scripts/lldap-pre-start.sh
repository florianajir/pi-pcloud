#!/bin/sh
# LLDAP's generated JWT secret, the connection string it reads through
# LLDAP_DATABASE_URL_FILE with its role's own password (OWN_PASSWORD_SERVICES in
# config/postgres/init-databases.sh), and the key_file line its config lacks.
# Idempotent.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

DATA_ROOT="$(resolve_data_location_path)"
LLDAP_DATA_DIR="$DATA_ROOT/lldap"
LLDAP_CONFIG="$LLDAP_DATA_DIR/lldap_config.toml"

ensure_env_secrets "$PROJECT_DIR/config/lldap/lldap.env" LLDAP_JWT_SECRET ||
    die "could not write LLDAP's JWT secret"

# 0644: LLDAP reads it as uid 1000, whoever owns the project here; the 0700
# directory guards it on the host.
render_postgres_url postgres lldap "$DATA_ROOT/lldap-secrets/database_url" 644

# Silences lldap's key_seed/key_file warning on every start.
if [ -f "$LLDAP_CONFIG" ] && ! grep -q '^key_file' "$LLDAP_CONFIG"; then
    sed -i '/^key_seed/i key_file = ""' "$LLDAP_CONFIG"
    log "Added key_file override to lldap_config.toml"
fi
fix_ownership "$LLDAP_DATA_DIR"
