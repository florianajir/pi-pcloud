#!/bin/sh
# Pre-start: the secrets digarr reads from its environment. The key encrypts the
# credentials it stores, so a new one would lose them.
#
# A pre-start hook (scripts/run-hooks.sh), after authelia-pre-start.sh. Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

oidc_secret="$(get_oidc_secret digarr)" || die "no OIDC client secret for digarr; authelia-pre-start.sh writes it"

ensure_env_secrets "$(resolve_data_location_path)/digarr/digarr.env" \
    DIGARR_ENCRYPTION_KEY DIGARR_INITIAL_PASSWORD "OIDC_CLIENT_SECRET=$oidc_secret"
