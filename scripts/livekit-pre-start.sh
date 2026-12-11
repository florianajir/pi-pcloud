#!/bin/sh
# Pre-start: the API key pair LiveKit and Tuwunel share. Tuwunel signs call
# tokens and its RoomService requests with it, and LiveKit signs the webhooks it
# sends Tuwunel.
#
# One generated secret, written under the two names its readers take: Tuwunel's
# [global.livekit] settings from the environment (it has no *_file variant at
# v2.1.0), LiveKit's "key: secret" pairs from LIVEKIT_KEYS. ensure_env_secrets
# mints every key on its own, so it cannot write one value twice.
#
# A pre-start hook (scripts/run-hooks.sh). Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

# Not secret: it names the pair. webhook.api_key in LIVEKIT_CONFIG
# (compose/compose-cloud.yaml) must match it.
API_KEY=tuwunel

main() {
    local env_file="" env_dir="" secret="" body=""

    env_file="$PROJECT_DIR/config/livekit/livekit.env"
    env_dir="$(dirname "$env_file")"
    if [ ! -d "$env_dir" ]; then
        mkdir -p "$env_dir"
        fix_ownership "$env_dir"
    fi
    ensure_config_target_is_file "$env_file" \
        || die "Could not restore $env_file as a file"
    # Read back as empty, it would be replaced by a new secret that the
    # running containers do not share.
    if [ -e "$env_file" ] && [ ! -r "$env_file" ]; then
        die "$env_file exists but is not readable - refusing to replace its secret"
    fi

    secret="$(read_env_value_from_file "$env_file" TUWUNEL_LIVEKIT__API_SECRET)"
    if [ -z "$secret" ]; then
        secret="$(generate_secret)"
        [ -n "$secret" ] || die "Could not generate the LiveKit API secret"
        log "Generated the LiveKit API secret"
    fi

    body="# Managed by scripts/$(basename "$0") - do not edit, values here are generated
LIVEKIT_KEYS=$API_KEY: $secret
TUWUNEL_LIVEKIT__API_KEY=$API_KEY
TUWUNEL_LIVEKIT__API_SECRET=$secret"

    if [ -f "$env_file" ] && [ "$(cat "$env_file")" = "$body" ]; then
        log_debug "LiveKit API key pair already in place"
        return 0
    fi

    printf '%s\n' "$body" | write_secret_file "$env_file" \
        || die "Could not write $env_file"
    safe_chmod 600 "$env_file"
    fix_ownership "$env_file"
    log "Wrote the LiveKit API key pair to $env_file"
}

main "$@"
