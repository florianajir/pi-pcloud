#!/bin/sh
# Pre-start: the OIDCCryptoPassphrase compose binds into pi-freshrss, which
# `docker compose up` refuses to start it without.
#
# The passphrase is deliberately not derived from PASSWORD and is left alone by
# rotate-password.sh, like the OIDC client secrets and the Vaultwarden admin
# token. mod_auth_openidc uses it to encrypt its session cookie and its cache,
# so all a regenerated one costs is that everyone signs in again - there is no
# reason to couple it to the SSO password.
#
# A pre-start hook (scripts/run-hooks.sh). Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

main() {
    secrets_dir="$(resolve_data_location_path)/authelia-config/secrets"

    # authelia-pre-start.sh owns this directory and runs first, but this hook is
    # gated on the freshrss profile and that one is not, so it can also be run
    # on its own.
    mkdir -p "$secrets_dir"
    ensure_secret_file "$secrets_dir/freshrss_oidc_crypto_key" "the FreshRSS OIDC crypto passphrase"
}

main "$@"
