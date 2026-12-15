#!/bin/sh
# Pre-start: the paths compose binds that nothing else creates before
# `docker compose up`, where a bind source the daemon does not find becomes a
# *directory*.
#
# HOMEPAGE_AUTH_SECRET is the key NextAuth signs its session cookie with; the
# entrypoint's `cat` would hand homepage an empty one, which it rejects at
# start. Not derived from PASSWORD and left alone by rotate-password.sh, like
# the OIDC client secrets and FreshRSS's OIDCCryptoPassphrase: a regenerated one
# only costs everyone a fresh sign-in. The OIDC client secret homepage also
# mounts comes from authelia-pre-start.sh, which runs first.
#
# A pre-start hook (scripts/run-hooks.sh). Idempotent.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

WIDGET_SECRETS_DIR="$PROJECT_DIR/config/homepage/secrets"

# Every file a HOMEPAGE_FILE_* in compose/compose-monitoring.yaml points at.
# Homepage opens all of them on each render, so a missing one is an ENOENT
# thrown out of the dashboard page, and Grafana and system-tools bind-mount
# some. scripts/homepage-widgets-bootstrap.sh fills them once their service
# runs, Paperless's scripts/paperless-bootstrap.py, and Immich's nothing: its
# keys are stored hashed and no script holds an Immich admin login, so paste
# one in (Immich > Account Settings > API Keys, "server.statistics"). tests/compose-invariants.py fails if this list and
# those variables drift.
WIDGET_SECRET_FILES='prowlarr_api_key lidarr_api_key kavita_api_key audiobookshelf_api_key
headscale_api_key headscale_node_id immich_api_key paperless_api_key
backrest_password changedetection_api_key'

# 0644 in a 0700 directory: Grafana reads the ones it mounts as its own uid,
# and the directory keeps every other host user out. Never overwrites: a
# filled-in key must survive every run.
ensure_widget_secret_files() {
    local name="" file=""

    mkdir -p "$WIDGET_SECRETS_DIR"
    safe_chmod 700 "$WIDGET_SECRETS_DIR"
    for name in $WIDGET_SECRET_FILES; do
        file="$WIDGET_SECRETS_DIR/$name"
        ensure_config_target_is_file "$file"
        if [ ! -e "$file" ]; then
            : > "$file"
            log "Created empty $file - its widget stays unauthenticated until it is filled"
        fi
        safe_chmod 644 "$file"
    done
    fix_ownership "$WIDGET_SECRETS_DIR"
}

main() {
    ensure_widget_secret_files

    data_dir="$(resolve_data_location_path)"
    secrets_dir="$data_dir/authelia-config/secrets"
    auth_secret="$secrets_dir/homepage_auth_secret"

    # authelia-pre-start.sh owns this directory and runs first, but this hook
    # can stand on its own - including the 0700, or a standalone run would leave
    # the Authelia secrets directory at the caller's umask.
    mkdir -p "$secrets_dir"
    safe_chmod 700 "$secrets_dir"

    # Before the -s test, not after: a directory has a non-zero size, so
    # `[ ! -s ]` is FALSE for one and the generate block would be skipped - the
    # hook logging success forever while homepage read an empty secret and 500'd
    # its auth stack. write_file_atomic refuses a directory, but never gets
    # called. Same removal headscale-pre-start.sh does for its own mounts.
    if [ -d "$auth_secret" ]; then
        log_warn "$auth_secret is a directory (Docker bind-mount artifact). Removing..."
        rm -rf "$auth_secret"
    fi

    # -s, not -f, like the hooks this is copied from: write_file_atomic stops
    # NEW empty files, but a zero-byte leftover from an interrupted run must be
    # regenerated, not accepted forever.
    if [ ! -s "$auth_secret" ]; then
        # `openssl rand -hex 32` - 64 chars, over NextAuth's 32 minimum.
        write_file_atomic "$auth_secret" generate_secret \
            || die "Failed to generate the Homepage auth secret"
        safe_chmod 600 "$auth_secret"
        log "Generated the Homepage auth secret"
    fi

    # Unconditional: the unit runs this as root, and a root-owned 0600 file is
    # one the next non-root `make update` cannot read (tests/stack-up-test.sh
    # enforces this).
    fix_ownership "$auth_secret"

    log_debug "Ensured the Homepage auth secret"
}

main "$@"
