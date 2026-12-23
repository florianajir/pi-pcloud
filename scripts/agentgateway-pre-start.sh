#!/bin/sh
# Prepares what agentgateway cannot get for itself: an env_file carrying the
# secrets its config reads from the environment.
#
# An env_file rather than the `export $(cat ...)` entrypoint the other services
# use, because the image is distroless and has no shell to run it in.
#
# A pre-start hook, after authelia-pre-start.sh so the client secret exists.
# Runs for open-webui too, not just agentgateway: open-webui's entrypoint reads
# the LLM API key this writes. Idempotent.

set -eu

. "$(dirname "$0")/lib.sh"

# Not ENV_FILE: lib.sh uses that name for .env, and resolve_data_location_path
# reads DATA_LOCATION out of it.
AGW_ENV_DIR="$PROJECT_DIR/config/agentgateway"
AGW_ENV_FILE="$AGW_ENV_DIR/agentgateway.env"

main() {
    local secrets_dir="" cookie_file="" key_file="" agent_key_file=""
    local client_secret="" cookie_secret="" llm_api_key="" agent_api_key=""
    local trilium_key_file="" mcp_key_file="" trilium_llm_key="" mcp_api_key=""
    local trilium_etapi_token="" openclaw_key_file="" openclaw_llm_key=""
    local n8n_key_file="" n8n_llm_key="" self_key_file="" self_llm_key=""
    local digarr_key_file="" digarr_llm_key=""

    secrets_dir="$(resolve_data_location_path)/agentgateway/secrets"
    cookie_file="$secrets_dir/cookie_secret"
    key_file="$secrets_dir/llm_api_key"
    agent_key_file="$secrets_dir/agent_api_key"
    trilium_key_file="$secrets_dir/trilium_llm_key"
    mcp_key_file="$secrets_dir/mcp_api_key"
    openclaw_key_file="$secrets_dir/openclaw_llm_key"
    n8n_key_file="$secrets_dir/n8n_llm_key"
    digarr_key_file="$secrets_dir/digarr_llm_key"
    self_key_file="$secrets_dir/self_llm_key"

    mkdir -p "$secrets_dir"
    safe_chmod 700 "$secrets_dir"

    # AES-256-GCM: agentgateway refuses to start unless this is exactly 64 hex
    # characters, which generate_secret produces. Persisted, or every start
    # would log everyone out.
    ensure_secret_file "$cookie_file" "the agentgateway session cookie secret"
    # The credential every /v1 caller presents, open-webui included. Not derived
    # from PASSWORD: llm.<HOST_NAME> carries no forward-auth on /v1, so a
    # PASSWORD leak would otherwise be a free pass to the models. It also has to
    # outlive a rotation - OPENAI_API_KEY is PersistentConfig in Open WebUI, so
    # whatever that container starts with is copied into its database.
    ensure_secret_file "$key_file" "the agentgateway LLM API key"
    # What tools on other machines present to /openrouter/v1. Separate from the
    # key above so revoking one does not lock the other out. Generated, not taken
    # from .env: empty exits at startup and a placeholder would be a password
    # readable off a tracked file, so Compose can supply no safe default.
    ensure_secret_file "$agent_key_file" "the agentgateway agent API key"
    # Trilium's own /v1 credential, separate for the same reason agent_api_key
    # is: revoking the notes' access to the models must not log the chat out.
    ensure_secret_file "$trilium_key_file" "the Trilium LLM API key"
    # The inbound credential for /mcp, a different surface from /v1 with no
    # gate of its own by default (docs/AI.md). Everything behind it reads and
    # writes every note, so it is nobody else's key.
    ensure_secret_file "$mcp_key_file" "the agentgateway MCP API key"
    # The assistant's credential, valid on its /assistant/v1 route and nowhere
    # else: whatever a prompt talks the agent into, this key reaches one model.
    # scripts/openclaw-pre-start.py hands it to OpenClaw.
    ensure_secret_file "$openclaw_key_file" "the OpenClaw LLM API key"
    # n8n's AI nodes. Its own key, so revoking the workflows' access to the
    # models leaves the chat alone. scripts/n8n-pre-start.sh hands it to n8n.
    ensure_secret_file "$n8n_key_file" "the n8n LLM API key"
    # digarr's recommendations; scripts/digarr-bootstrap.py hands it over.
    ensure_secret_file "$digarr_key_file" "the digarr LLM API key"
    # What the gateway presents to itself to serve `auto` and `local`, two models
    # of /v1 that relay to a route. No client holds it.
    ensure_secret_file "$self_key_file" "the key agentgateway calls itself with"
    # The directory too: a root-run systemd boot leaves a 0700 directory the
    # next non-root run cannot mktemp in, and this is a blocking pre-start hook.
    fix_ownership "$secrets_dir"

    cookie_secret="$(cat "$cookie_file")"
    llm_api_key="sk-$(cat "$key_file")"
    agent_api_key="sk-$(cat "$agent_key_file")"
    trilium_llm_key="sk-$(cat "$trilium_key_file")"
    mcp_api_key="sk-$(cat "$mcp_key_file")"
    openclaw_llm_key="sk-$(cat "$openclaw_key_file")"
    n8n_llm_key="sk-$(cat "$n8n_key_file")"
    digarr_llm_key="sk-$(cat "$digarr_key_file")"
    self_llm_key="sk-$(cat "$self_key_file")"

    # Minted post-start by scripts/trilium-bootstrap.sh, which re-runs this
    # hook and recreates agentgateway once it holds the real one - so the gap
    # closes inside the same `make update`.
    #
    # The placeholder is not cosmetic: an empty expansion leaves a null where
    # config.yaml wants a string and agentgateway refuses the whole mcp:
    # section. A wrong token 401s one target; an empty one downs the gateway.
    trilium_etapi_token="$(read_trilium_etapi_token)"
    [ -n "$trilium_etapi_token" ] || trilium_etapi_token="pending-trilium-bootstrap"

    client_secret="$(get_oidc_secret agentgateway)" || client_secret=""
    if [ -z "$client_secret" ]; then
        log_warn "no Authelia OIDC secret for agentgateway yet; it will not start until there is one"
        return 0
    fi

    mkdir -p "$AGW_ENV_DIR"
    printf 'OIDC_COOKIE_SECRET=%s\nUI_CLIENT_SECRET=%s\nLLM_API_KEY=%s\nAGENT_API_KEY=%s\nTRILIUM_LLM_KEY=%s\nMCP_API_KEY=%s\nTRILIUM_ETAPI_TOKEN=%s\nOPENCLAW_LLM_KEY=%s\nN8N_LLM_KEY=%s\nDIGARR_LLM_KEY=%s\nSELF_LLM_KEY=%s\n' \
        "$cookie_secret" "$client_secret" "$llm_api_key" "$agent_api_key" \
        "$trilium_llm_key" "$mcp_api_key" "$trilium_etapi_token" "$openclaw_llm_key" \
        "$n8n_llm_key" "$digarr_llm_key" "$self_llm_key" \
        | write_secret_file "$AGW_ENV_FILE" \
        || die "Failed to write $AGW_ENV_FILE"
    safe_chmod 600 "$AGW_ENV_FILE"
    # The systemd unit runs this as root; without this the file lands root:root
    # 0600, and then a non-root `docker compose up` cannot read the env_file
    # (`required: false` covers a missing one, not an unreadable one).
    fix_ownership "$AGW_ENV_FILE"

    log_debug "Ensured agentgateway secrets"
}

main "$@"
