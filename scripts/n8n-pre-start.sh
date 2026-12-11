#!/bin/sh
set -eu

# Generates the shared secret the n8n task broker and its external runner
# authenticate with.
#
# The broker listens on 0.0.0.0 inside `frontend`, so this is what stops any of
# the ~25 containers there registering as a task runner and receiving the
# workflow code n8n hands out. It must never fall back to a shared default.
#
# Not derived from PASSWORD - machine-to-machine, no login behind it - so
# rotate-password.sh leaves it alone, like ntfy's own secrets.
#
# Then points n8n's OpenAI credentials at agentgateway; see
# write_credentials_overwrite.

. "$(dirname "$0")/lib.sh"

OVERWRITE_FILE="${PROJECT_DIR}/config/n8n/credentials-overwrite.env"
GATEWAY_URL="http://agentgateway:4000/v1"

# Fills the empty fields of every OpenAI credential with the gateway's URL and
# n8n's key. An env_file, not the _FILE variant: Compose recreates n8n when an
# env_file changes, never when a mounted file does.
write_credentials_overwrite() {
    local key_file="" key="" data="" content=""
    key_file="$(resolve_data_location_path)/agentgateway/secrets/n8n_llm_key"
    # The key outlives a disabled gateway: without this, every OpenAI
    # credential would keep pointing at a host that is not there.
    if ! service_enabled agentgateway,open-webui,openclaw; then
        if [ -e "$OVERWRITE_FILE" ]; then
            rm -f "$OVERWRITE_FILE"
            log "agentgateway is not enabled; removed n8n's credential overwrite"
        fi
        return 0
    fi
    if [ ! -s "$key_file" ]; then
        log_debug "agentgateway has not minted n8n's key; n8n gets no AI credential"
        return 0
    fi
    key="$(cat "$key_file")" || die "cannot read $key_file"

    data="$(jq -cn --arg key "sk-${key}" --arg url "$GATEWAY_URL" \
        '{openAiApi: {apiKey: $key, url: $url}}')"
    [ -n "$data" ] || die "could not render n8n's credential overwrite"
    # Single quotes: Compose interpolates `$` in an unquoted or double-quoted
    # env_file value. The key is hex and the URL fixed, so neither holds one.
    content="CREDENTIALS_OVERWRITE_DATA='${data}'"

    if [ "$(cat "$OVERWRITE_FILE" 2>/dev/null || true)" = "$content" ]; then
        log_debug "n8n's credential overwrite is in place"
    else
        printf '%s\n' "$content" | write_secret_file "$OVERWRITE_FILE" \
            || die "Failed to write $OVERWRITE_FILE"
        log "Pointed n8n's OpenAI credentials at agentgateway"
    fi
    safe_chmod 600 "$OVERWRITE_FILE"
    fix_ownership "$OVERWRITE_FILE"
}

ensure_env_secrets "${PROJECT_DIR}/config/n8n/n8n.env" N8N_RUNNERS_AUTH_TOKEN
write_credentials_overwrite
