#!/bin/sh
# Pre-start: the one thing SearXNG cannot get for itself - the secret_key it
# refuses to start without.
#
# An env_file rather than a value in settings.yml: the container runs as uid
# 977 and the project owner is 1000, so a 0600 secret in the mounted config
# would be one SearXNG could not read, and a readable one would be a secret at
# 0644. SEARXNG_SECRET is an override the image already supports, so the config
# file stays non-sensitive and the secret stays 0600.
#
# Frozen at container creation like every env_file here: a rotated secret needs
# `up -d`, not `restart`. Nothing rotates this one - regenerating it only
# invalidates saved /preferences cookies and image-proxy links.
#
# A pre-start hook (scripts/run-hooks.sh). Idempotent.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

ensure_env_secrets "$PROJECT_DIR/config/searxng/searxng.env" SEARXNG_SECRET
