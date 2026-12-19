#!/bin/sh
# Pre-start: the API key pair LiveKit and Tuwunel share. Tuwunel signs call
# tokens and its RoomService requests with it, and LiveKit signs the webhooks it
# sends Tuwunel.
#
# One generated secret under the names each reader takes: Tuwunel's
# [global.livekit] settings from the environment (it has no *_file variant),
# LiveKit's "key: secret" pairs from LIVEKIT_KEYS. Tuwunel loads this file too,
# as an env_file, so changed-services.sh recreates it with LiveKit.
#
# A pre-start hook (scripts/run-hooks.sh). Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

# Not secret: it names the pair. webhook.api_key in LIVEKIT_CONFIG
# (compose/compose-cloud.yaml) must match it.
API_KEY=tuwunel

ensure_env_secrets "$PROJECT_DIR/config/livekit/livekit.env" \
    TUWUNEL_LIVEKIT__API_SECRET \
    "TUWUNEL_LIVEKIT__API_KEY=$API_KEY" \
    "LIVEKIT_KEYS=$API_KEY: {TUWUNEL_LIVEKIT__API_SECRET}"
