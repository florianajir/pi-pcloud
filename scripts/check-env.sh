#!/bin/sh
# `make check-env`: every required variable is set in .env, to a value Docker
# Compose's .env parser passes through unmangled, and every required line exists.
#
#   check-env.sh           check both
#   check-env.sh --list    print the required variables, for install.sh's prompts
#   check-env.sh --lines   print the keys whose line must exist, possibly empty
#
# Both lists live here and nowhere else: install.sh prompts for exactly what this
# check enforces. The reader and the safety rule come from lib.sh, which
# install.sh's prompt also calls - a second copy here would let the installer
# and this check disagree the moment either is tightened.
#
# Host-only, never mounted into a container, so sourcing lib.sh is fine here.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

REQUIRED_ENV_VARS='HOST_NAME TIMEZONE EMAIL ADMIN_USER PASSWORD HOST_LAN_IP
CLOUDFLARE_DNS_API_TOKEN CLOUDFLARE_ZONE_ID'

# Empty is a choice (core services only, no IPv6 prefix, no hairpin address); a
# missing line is one never made, and wan-allowlist-sync.sh rewrites the last
# two in place rather than appending them.
REQUIRED_ENV_LINES='COMPOSE_PROFILES HOST_LAN_SUBNET6 WAN_HAIRPIN_IP'

check_required_vars() {
    local var="" value="" missing=0
    require_env_file
    echo "🔍 Checking required .env variables..."
    for var in $REQUIRED_ENV_VARS; do
        value="$(read_env_value_from_file "$ENV_FILE" "$var")"
        if [ -z "$value" ]; then
            echo "  ❌ $var is not set or empty"
            missing=1
        elif ! env_value_is_safe "$value"; then
            echo "  ❌ $var $ENV_VALUE_RULES"
            missing=1
        fi
    done
    for var in $REQUIRED_ENV_LINES; do
        if ! grep -q "^$var=" "$ENV_FILE"; then
            echo "  ❌ $var is missing (copy its line from .env.dist; it may stay empty)"
            missing=1
        fi
    done
    [ "$missing" -eq 0 ] || exit 1
    echo "✔ Required .env variables OK"
}

case "$*" in
    "") check_required_vars ;;
    --list) printf '%s\n' $REQUIRED_ENV_VARS ;;
    --lines) printf '%s\n' $REQUIRED_ENV_LINES ;;
    *) die "usage: $(basename "$0") [--list | --lines]" ;;
esac
