#!/bin/sh
# Pre-start: make sure Trilium's OIDC client secret exists as a *file* before
# the container binds it.
#
# `make enable` runs only `<service>-pre-start.sh`, and Trilium is the first
# OIDC client whose secret is written by no hook of its own - so without this
# `docker compose up` would refuse to start it.
#
# A pre-start hook (scripts/run-hooks.sh). Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

main() {
    # Idempotent: a no-op once the secret and the client stanza both exist.
    #
    # Fatal on purpose. The alternative is the failure this script exists to
    # prevent: `export VAR="$(cat <missing>)"` exits 0, so the container starts
    # healthy and only reveals the empty secret at the next sign-in.
    ensure_authelia_oidc_materials trilium "Trilium" \
        || die "Could not prepare Trilium's OIDC client secret"

    log_debug "Ensured Trilium OIDC materials"
}

main "$@"
