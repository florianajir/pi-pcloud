#!/bin/sh
# Sets what no variable of the open-webui service can: the connections to
# agentgateway, and what belongs to the local model and to the accounts.
#
# OPENAI_API_BASE_URL and friends are "PersistentConfig" variables: Open WebUI
# copies them into its database on first start and reads the database from then
# on, so a rotated key would never reach an instance that already has one.
#
# The connection API needs an admin session token, and logins go through Authelia
# SSO (ENABLE_LOGIN_FORM=false), so there is no scriptable credential to obtain
# one with - the config table is the practical route.
#
# Restarts open-webui only when something changed; the running process caches the
# config it loaded at startup.
#
# A setting that is refused does not stop the others, and fails the hook at the
# end: that exit status is what stops a bump that moves these tables in CI.
set -eu

. "$(dirname "$0")/lib.sh"

# Read from the file rather than the environment: this script writes to the
# database directly, and so never sees the variables compose expands.
DEFAULT_LANGUAGE="$(get_env_value DEFAULT_LANGUAGE)"
[ -n "$DEFAULT_LANGUAGE" ] || DEFAULT_LANGUAGE="en-US"
# This value is spliced into SQL through SUGGESTIONS_VERSION, so a quote in it
# would run as SQL against a superuser connection. env_value_is_safe does not
# cover that: it only rejects a quote at the very start or end of the value. A
# BCP-47 tag needs nothing outside this set.
case "$DEFAULT_LANGUAGE" in
    *[!A-Za-z0-9_-]*)
        die "DEFAULT_LANGUAGE may only contain letters, digits, '-' and '_'"
        ;;
esac

GATEWAY_URL="http://agentgateway:4000/v1"
# A separate connection because it is a separate base URL, which is also why
# nothing on it shows up under /v1. See docs/AI.md.
OPENROUTER_URL="http://agentgateway:4000/openrouter/v1"
# The same file compose exports the gateway's own key from, so this cannot
# disagree with it. Hex, which is what makes it safe to splice into SQL.
GATEWAY_KEY_FILE="$(resolve_data_location_path)/agentgateway/secrets/llm_api_key"
# Must match the model `name` in config/agentgateway/config.yaml, which is in
# turn LLAMA_ARG_ALIAS in compose/compose-ai.yaml.
LLAMA_MODEL="gemma-4-e2b-it"

# Each settings group carries its own marker row, so it is seeded once and never
# re-imposed - anything changed afterwards in Admin Settings stays changed. Bump
# a version to seed that group's new values once.

ACCESS_MARKER="pi-pcloud.open_access"
ACCESS_VERSION='"2"'
TOOLS_MARKER="pi-pcloud.system_tools"
TOOLS_VERSION='"1"'
# Must match the id in TOOL_SERVER_CONNECTIONS on the open-webui service: a model
# names its tools as "server:<id>".
TOOLS_ID="pi-system"
SUGGESTIONS_MARKER="pi-pcloud.prompt_suggestions"
SUGGESTIONS_VERSION="\"5-$DEFAULT_LANGUAGE\""
# No tile for `memory`: `overview` already reports RAM.
suggestions_fr() { cat <<'JSON'
[
  {"title": ["Combien d'espace disque", "reste-t-il ?"],
   "content": "Combien d'espace disque reste-t-il sur le serveur ?"},
  {"title": ["Y a-t-il des anomalies", "sur le serveur ?"],
   "content": "Y a-t-il des anomalies sur le serveur en ce moment ?"},
  {"title": ["Donne-moi l'état", "du serveur"],
   "content": "Donne-moi un état général du serveur."},
  {"title": ["Le Pi chauffe-t-il ?", "température et charge"],
   "content": "Quelle est la température du CPU et la charge en ce moment ?"},
  {"title": ["Depuis quand", "le serveur tourne-t-il ?"],
   "content": "Depuis combien de temps le serveur tourne-t-il ?"},
  {"title": ["Qui est en ligne", "sur le tailnet ?"],
   "content": "Quels appareils sont actuellement en ligne sur le tailnet ?"},
  {"title": ["La sauvegarde de cette nuit", "est-elle passée ?"],
   "content": "Est-ce que la sauvegarde de cette nuit est passée ?"},
  {"title": ["Quelque chose a-t-il", "redémarré récemment ?"],
   "content": "Est-ce que quelque chose a redémarré récemment ?"},
  {"title": ["Montre-moi les erreurs", "des services en panne"],
   "content": "Montre-moi les erreurs des services en panne."}
]
JSON
}

suggestions_en() { cat <<'JSON'
[
  {"title": ["How much disk space", "is left?"],
   "content": "How much disk space is left on the server?"},
  {"title": ["Are there any anomalies", "on the server?"],
   "content": "Are there any anomalies on the server right now?"},
  {"title": ["Give me an overview", "of the server"],
   "content": "Give me a general overview of the server."},
  {"title": ["Is the Pi hot?", "temperature and load"],
   "content": "What is the CPU temperature and the load right now?"},
  {"title": ["How long has the server", "been up?"],
   "content": "How long has the server been running?"},
  {"title": ["Who is online", "on the tailnet?"],
   "content": "Which devices are currently online on the tailnet?"},
  {"title": ["Did last night's", "backup succeed?"],
   "content": "Did last night's backup succeed?"},
  {"title": ["Has anything", "restarted recently?"],
   "content": "Has anything restarted recently?"},
  {"title": ["Show me the errors", "from failing services"],
   "content": "Show me the errors from the services that are failing."}
]
JSON
}

case "$DEFAULT_LANGUAGE" in
    fr*) SUGGESTIONS="$(suggestions_fr)" ;;
    *)   SUGGESTIONS="$(suggestions_en)" ;;
esac

# `docker exec`, not `compose exec`, which loads the whole project on every call.
psql_owui() {
    docker exec -i pi-postgres psql -v ON_ERROR_STOP=1 -U postgres -d open-webui "$@"
}

# Three states, not two. `absent` means Open WebUI has not persisted its
# connection list yet, so the compose environment is what seeds it and there is
# nothing to do here. `stale` means the URL is registered but the key stored
# beside it is not the one the gateway now accepts, so a wrong or rotated key
# is repaired rather than taken for `present`.
connection_state() {
    local url="$1" key="$2"

    # Scalar subqueries inside a one-row derived table, not a join: both config
    # rows are absent on a fresh install, and any join of two empty sides
    # returns no row at all - which would read as "cannot query" and skip.
    # On stdin rather than -c, which would put the key in the host's argv.
    psql_owui -tA 2>/dev/null <<SQL | tr -d ' \r\n'
SELECT CASE
    WHEN s.urls IS NULL THEN 'absent'
    WHEN NOT (s.urls ? '$url') THEN 'missing'
    WHEN coalesce(s.keys ->> (
        SELECT (ord - 1)::int
        FROM jsonb_array_elements_text(s.urls) WITH ORDINALITY AS t(val, ord)
        WHERE t.val = '$url'
        LIMIT 1
    ), '') = '$key' THEN 'current'
    ELSE 'stale'
END
FROM (SELECT
        (SELECT value::jsonb FROM config WHERE key = 'openai.api_base_urls') AS urls,
        (SELECT value::jsonb FROM config WHERE key = 'openai.api_keys') AS keys
     ) s;
SQL
}

# The repair half of the above: overwrite the key at the URL's own index. The
# arrays are parallel, so the index is looked up from the URL list rather than
# assumed.
update_connection_key() {
    local url="$1" key="$2"

    psql_owui -q <<SQL
DO \$\$
DECLARE
    target text := '$url';
    urls   jsonb;
    keys   jsonb;
    idx    int;
    stamp  bigint := extract(epoch from now())::bigint;
BEGIN
    SELECT value::jsonb INTO urls FROM config WHERE key = 'openai.api_base_urls';
    IF urls IS NULL OR NOT (urls ? target) THEN
        RETURN;
    END IF;

    SELECT ord - 1 INTO idx
        FROM jsonb_array_elements_text(urls) WITH ORDINALITY AS t(val, ord)
        WHERE t.val = target
        LIMIT 1;

    SELECT coalesce(value::jsonb, '[]'::jsonb) INTO keys FROM config WHERE key = 'openai.api_keys';
    keys := coalesce(keys, '[]'::jsonb);
    WHILE jsonb_array_length(keys) <= idx LOOP
        keys := keys || to_jsonb(''::text);
    END LOOP;

    UPDATE config SET value = jsonb_set(keys, ARRAY[idx::text], to_jsonb('$key'::text))::json,
            updated_at = stamp
        WHERE key = 'openai.api_keys';
END
\$\$;
SQL
}

# Via the file so a credential never reaches argv, and hex-checked before being
# spliced into a SQL literal.
read_api_key() {
    local file="$1" key=""

    [ -r "$file" ] || return 1
    key="$(tr -d '\r\n' < "$file")"
    case "$key" in
        "" | *[!0-9a-fA-F]*) return 1 ;;
    esac
    printf 'sk-%s' "$key"
}

add_connection() {
    local url="$1" key="$2" prefix="$3"

    # api_base_urls, api_keys and api_configs are parallel: the config for a URL
    # is looked up by its index in the URL list, so all three have to grow
    # together. api_keys is padded first in case it is short, then the key is
    # appended at the index this URL lands on - the gateway's apiKey policy is
    # `strict`, so it rejects a call without one.
    psql_owui -q <<SQL
DO \$\$
DECLARE
    target text := '$url';
    urls   jsonb;
    keys   jsonb;
    idx    int;
    stamp  bigint := extract(epoch from now())::bigint;
BEGIN
    SELECT value::jsonb INTO urls FROM config WHERE key = 'openai.api_base_urls';
    IF urls IS NULL OR urls ? target THEN
        RETURN;
    END IF;

    idx := jsonb_array_length(urls);

    SELECT coalesce(value::jsonb, '[]'::jsonb) INTO keys FROM config WHERE key = 'openai.api_keys';
    keys := coalesce(keys, '[]'::jsonb);
    WHILE jsonb_array_length(keys) < idx LOOP
        keys := keys || to_jsonb(''::text);
    END LOOP;

    UPDATE config SET value = (urls || to_jsonb(target))::json, updated_at = stamp
        WHERE key = 'openai.api_base_urls';
    UPDATE config SET value = (keys || to_jsonb('$key'::text))::json, updated_at = stamp
        WHERE key = 'openai.api_keys';
    UPDATE config SET value = jsonb_set(
            coalesce(value::jsonb, '{}'::jsonb),
            ARRAY[idx::text],
            jsonb_build_object(
                'enable', true, 'tags', '[]'::jsonb, 'model_ids', '[]'::jsonb,
                'prefix_id', '$prefix'
            ),
            true
        )::json, updated_at = stamp
        WHERE key = 'openai.api_configs';
    UPDATE config SET value = 'true'::json, updated_at = stamp
        WHERE key = 'openai.enable';
END
\$\$;
SQL
}

# Logs what could not be set up and has main() fail once the other steps have run.
refused() {
    log_error "$@"
    failed=1
}

# Idempotent by URL, so a connection deleted on purpose comes back - as /v1
# always has.
ensure_connection() {
    local url="$1" key="$2" prefix="$3"

    case "$(connection_state "$url" "$key")" in
        absent | current) ;;
        missing)
            log "Registering $url as an Open WebUI connection"
            if add_connection "$url" "$key" "$prefix"; then
                changed=1
            else
                refused "failed to register $url"
            fi
            ;;
        stale)
            log "Stored key for $url does not match the gateway's; correcting it"
            if update_connection_key "$url" "$key"; then
                changed=1
            else
                refused "failed to correct the key for $url"
            fi
            ;;
        *) refused "could not read Open WebUI's connection to $url" ;;
    esac
}

# On the model's workspace row, which no variable writes, so the tool is offered
# without being ticked per chat.
attach_tool_server() {
    cat <<SQL
INSERT INTO model (id, user_id, base_model_id, name, meta, params, created_at, updated_at, is_active)
SELECT
    '$LLAMA_MODEL',
    (SELECT id FROM "user" WHERE role = 'admin' ORDER BY created_at LIMIT 1),
    NULL,
    '$LLAMA_MODEL',
    -- No capabilities here: a key on the workspace row wins over
    -- DEFAULT_MODEL_METADATA, so pinning one would put this model alone
    -- outside it for good.
    '{"toolIds": ["server:$TOOLS_ID"]}',
    '{}',
    extract(epoch from now())::bigint,
    extract(epoch from now())::bigint,
    true
WHERE EXISTS (SELECT 1 FROM "user" WHERE role = 'admin')
ON CONFLICT (id) DO UPDATE SET
    meta = jsonb_set(
        coalesce(model.meta::jsonb, '{}'::jsonb),
        '{toolIds}',
        coalesce(model.meta::jsonb->'toolIds', '[]'::jsonb) || '["server:$TOOLS_ID"]'::jsonb,
        true
    )::text,
    updated_at = extract(epoch from now())::bigint
WHERE NOT coalesce(model.meta::jsonb->'toolIds', '[]'::jsonb) ? 'server:$TOOLS_ID';
SQL
}

# On the model rather than in ui.prompt_suggestions: the frontend reads
# model.info.meta.suggestion_prompts first and only falls back to the global
# list, and these assume the tool is attached.
#
# Each wording was checked against llama-server with the schema attached - a
# prompt that reads well is not necessarily one this model turns into a call.
# Singular ("est-ce qu'un conteneur est arrêté ?") makes it ask which container,
# and negation ("depuis quand X n'est-il plus en ligne ?") makes it answer with
# nothing at all; both work stated positively and in the plural.
apply_prompt_suggestions() {
    cat <<SQL
INSERT INTO model (id, user_id, base_model_id, name, meta, params, created_at, updated_at, is_active)
SELECT
    '$LLAMA_MODEL',
    (SELECT id FROM "user" WHERE role = 'admin' ORDER BY created_at LIMIT 1),
    NULL,
    '$LLAMA_MODEL',
    -- toolIds too, or this path recreates the row without the tool the
    -- suggestions depend on.
    jsonb_build_object('toolIds', jsonb_build_array('server:$TOOLS_ID'),
                       'suggestion_prompts', \$j\$$SUGGESTIONS\$j\$::jsonb)::text,
    '{}',
    extract(epoch from now())::bigint,
    extract(epoch from now())::bigint,
    true
WHERE EXISTS (SELECT 1 FROM "user" WHERE role = 'admin')
ON CONFLICT (id) DO UPDATE SET
    meta = jsonb_set(
        coalesce(model.meta::jsonb, '{}'::jsonb),
        '{suggestion_prompts}',
        \$j\$$SUGGESTIONS\$j\$::jsonb,
        true
    )::text,
    updated_at = extract(epoch from now())::bigint;
SQL
}

mark_seeded() {
    cat <<SQL
INSERT INTO config (key, value, updated_at)
    VALUES ('$1', '$2'::json, extract(epoch from now())::bigint)
    ON CONFLICT (key) DO UPDATE
    SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at;
SQL
}

# Every write to the model row is guarded by `WHERE EXISTS (... role = 'admin')`,
# and on a fresh install nobody has signed in yet. Prints t or f, or nothing when
# it could not be asked.
admin_present() {
    psql_owui -tAc "SELECT EXISTS (SELECT 1 FROM \"user\" WHERE role = 'admin');" 2>/dev/null \
        | tr -d '[:space:]'
}

# Every marker row, as "<key> <value>" lines, so the checks below share one psql
# round trip. Every marker key starts with pi-pcloud.
read_markers() {
    psql_owui -tA <<'SQL'
SELECT key || ' ' || value::text FROM config WHERE key LIKE 'pi-pcloud.%';
SQL
}

# Whether <marker> does not hold <version>, from what read_markers returned.
# Usage: marker_missing <marker> <version>
marker_missing() {
    ! printf '%s\n' "$MARKERS" | grep -qxF "$1 $2"
}

# Run the SQL <command> prints, unless the group's marker says it was. In one
# transaction with the marker: a group marked but not applied would be skipped
# forever, and one applied but not marked would overwrite the admin's changes.
# Usage: seed <marker> <version> <what it does> <what is refused> <command>
seed() {
    marker_missing "$1" "$2" || return 0
    log "$3"
    if { echo "BEGIN;"; "$5"; mark_seeded "$1" "$2"; echo "COMMIT;"; } | psql_owui -q; then
        changed=1
    else
        refused "failed to seed $4"
    fi
}

# Rows no variable writes. An account parked as `pending` had passed Authelia. And
# get_filtered_models keeps a model that has a workspace row for its owner and
# named grantees only: that row being the admin's, every other account would get
# an empty model picker. ('user', '*', 'read') is the public-read shape the code
# documents, and stays revocable in the UI.
apply_open_access() {
    cat <<SQL
UPDATE "user" SET role = 'user' WHERE role = 'pending';

INSERT INTO access_grant
    (id, resource_type, resource_id, principal_type, principal_id, permission, created_at)
VALUES
    ('pi-pcloud-model-public-read', 'model', '$LLAMA_MODEL', 'user', '*', 'read',
     extract(epoch from now())::bigint)
ON CONFLICT (resource_type, resource_id, principal_type, principal_id, permission)
    DO NOTHING;
SQL
}

restart_open_webui() {
    log "Restarting open-webui to pick up the new configuration"
    compose restart open-webui >/dev/null 2>&1 || {
        refused "could not restart open-webui; it has not loaded its new configuration"
        return 0
    }
    wait_for_health_warning pi-open-webui 90 2 || true
}

main() {
    changed=0
    failed=0

    if ! container_is_running "pi-postgres" || ! container_is_running "pi-open-webui"; then
        log "postgres or open-webui is not running; skipping Open WebUI bootstrap"
        return 0
    fi

    wait_for_health_warning pi-open-webui 60 2 || true

    MARKERS="$(read_markers)" || die "could not read Open WebUI's config table; none of its settings were checked"

    _key="$(read_api_key "$GATEWAY_KEY_FILE")" || _key=""
    if [ -z "$_key" ]; then
        refused "no readable agentgateway LLM API key; leaving the connections alone"
    else
        ensure_connection "$GATEWAY_URL" "$_key" ""

        # The gateway key, not AGENT_API_KEY: Open WebUI runs inside the stack,
        # and the route accepts either. Storing the external-client key here
        # would make revoking it 401 the chat as well - the opposite of why
        # there are two - and put it on display in Admin Settings.
        #
        # No model_ids filter, deliberately: naming models here would be the
        # hardcoded list the route exists to avoid, so OpenRouter's catalogue
        # arrives whole. Filter in Admin Settings; this leaves what is set there
        # alone.
        ensure_connection "$OPENROUTER_URL" "$_key" "openrouter"
    fi

    # The groups under `t` write the model's workspace row or grant access to it,
    # and every one of their statements is guarded by `WHERE EXISTS (... role =
    # 'admin')` - so before the first SSO login they would write nothing, exit 0,
    # and be marked as seeded forever.
    case "$(admin_present)" in
        t)
            seed "$TOOLS_MARKER" "$TOOLS_VERSION" \
                "Attaching the system-status tool to $LLAMA_MODEL" \
                "the system-status tool of $LLAMA_MODEL" attach_tool_server
            seed "$ACCESS_MARKER" "$ACCESS_VERSION" \
                "Granting Open WebUI access to every SSO user (no admin approval)" \
                "the access of every SSO user" apply_open_access
            seed "$SUGGESTIONS_MARKER" "$SUGGESTIONS_VERSION" \
                "Seeding the new-chat suggestions that exercise the status tool" \
                "the new-chat suggestions" apply_prompt_suggestions
            ;;
        f) log "no Open WebUI account yet; leaving the rest to the next run" ;;
        *) refused "could not read Open WebUI's accounts; leaving the settings of its model alone" ;;
    esac

    [ "$changed" -eq 0 ] || restart_open_webui
    return "$failed"
}

main "$@"
