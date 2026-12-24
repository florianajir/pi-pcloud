#!/bin/sh
# Tests for when scripts/open-webui-bootstrap.sh fails: a connection or a seed
# its database did not take has to show in its exit status, which is what stops a
# bump that moves those tables in CI, while an Open WebUI without an account yet
# is only left for later. A stub `docker` plays Postgres and the container. Run
# with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

KEY="$WORK/data/agentgateway/secrets/llm_api_key"
mkdir -p "$WORK/scripts" "$WORK/bin" "$(dirname "$KEY")"
cp "$REPO_DIR/scripts/open-webui-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'DATA_LOCATION=%s\n' "$WORK/data" >"$WORK/.env"

# FAILS: a string of the statement Postgres refuses, or a word the stub looks
# for. The database's state is in $WORK/db: the connections with their key, how
# the others stand (missing or stale), the markers, and whether there is an
# admin. $WORK/calls has every write, by its marker or its URL, and the restarts.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
    ps*)
        [ "$FAILS" = no-postgres ] || echo pi-postgres
        [ "$FAILS" = stopped ] || echo pi-open-webui
        exit
        ;;
    inspect*) echo healthy; exit ;;
    "compose restart open-webui") echo restart >>"$WORK/calls"; [ "$FAILS" != no-restart ]; exit ;;
    "exec -i pi-postgres psql"*) ;;
    *) echo "unexpected: docker $*" >&2; exit 1 ;;
esac
case "$*" in
    *" -c "* | *" -tAc "*) for sql in "$@"; do :; done ;;
    *) sql="$(cat)" ;;
esac
if [ -n "$FAILS" ]; then
    case "$sql" in *"$FAILS"*) echo "ERROR:  refused" >&2; exit 3 ;; esac
fi
db="$WORK/db"
url="$(printf '%s' "$sql" | grep -o "http://agentgateway:4000/[a-z0-9/]*" | head -n1)"
case "$sql" in
    *"THEN 'absent'"*) if grep -qxF "$url" "$db/connections"; then echo current; else cat "$db/others"; fi ;;
    *"key LIKE 'pi-pcloud.%'"*) cat "$db/markers" ;;
    *"SELECT EXISTS"*) cat "$db/admin" ;;
    *"target text := "*) echo "$url" | tee -a "$db/connections" >>"$WORK/calls" ;;
    *)
        printf '%s' "$sql" | tr '\n' ' ' | grep -oE "'pi-pcloud\.[a-z_]+', *'[^']*'::json" \
            | sed "s/^'\([^']*\)', *'\([^']*\)'::json/\1 \2/" | tee -a "$db/markers" | cut -d' ' -f1 >>"$WORK/calls"
        ;;
esac
STUB
printf '#!/bin/sh\n' >"$WORK/bin/sleep"
chmod +x "$WORK/bin/docker" "$WORK/bin/sleep"
PATH="$WORK/bin:$PATH"
export PATH

# An Open WebUI whose first account has just signed in.
fresh() {
    rm -rf "$WORK/db"
    mkdir -p "$WORK/db"
    : >"$WORK/db/connections"
    : >"$WORK/db/markers"
    echo missing >"$WORK/db/others"
    echo t >"$WORK/db/admin"
    echo 0123abcd >"$KEY"
}

# Usage: bootstrap [what goes wrong]
bootstrap() {
    : >"$WORK/calls"
    rc=0
    FAILS="${1:-}" env -u PROJECT_DIR -u ENV_FILE -u LOG_LEVEL \
        sh "$WORK/scripts/open-webui-bootstrap.sh" >"$WORK/log" 2>&1 || rc=$?
    log="$(cat "$WORK/log")"
    calls="$(cat "$WORK/calls")"
}

# Usage: fails <description> <what the error names>
fails() {
    ok "$1 fails the hook" "$rc" 1
    ok "  with one error" "$(grep -c '\] .* ERROR: ' "$WORK/log" || true)" 1
    contains "  which names it" "$(grep '\] .* ERROR: ' "$WORK/log" || true)" "$2"
}

fresh
bootstrap
every_write="$calls"
ok "an Open WebUI that takes everything succeeds" "$rc" 0
lacks "  with no error" "$log" "ERROR"
ok "  two connections, ten seeds and a restart" "$(printf '%s\n' "$every_write" | wc -l)" 13
bootstrap
ok "a second run changes nothing and says nothing" "$rc [$calls] [$log]" "0 [] []"

# Usage: refusal <what Postgres refuses> <the write left out> <what the error names>
refusal() {
    fresh
    bootstrap "$1"
    fails "a refused $2" "$3"
    ok "  once every other write is made, and loaded" "$calls" "$(printf '%s\n' "$every_write" | grep -vxF "$2")"
    bootstrap
    ok "  and the next run makes it" "$rc $(printf '%s' "$calls" | paste -sd' ')" "0 $2 restart"
}

refusal "'task.title.enable'" pi-pcloud.local_ai_defaults "Open WebUI defaults"
refusal "'ui.default_locale'" pi-pcloud.default_locale "default language"
refusal "DELETE FROM model" pi-pcloud.ollama_model_cleanup "stale gemma4:e2b model row"
refusal "'audio.tts.engine'" pi-pcloud.local_tts_defaults "text-to-speech"
refusal "'audio.stt.engine'" pi-pcloud.local_stt_defaults "speech-to-text"
refusal "'web.search.engine'" pi-pcloud.web_search "web search"
refusal "'models.default_metadata'" pi-pcloud.global_model_metadata "global model metadata"
refusal "'{toolIds}'" pi-pcloud.system_tools "system-status tool server"
refusal "'ui.default_user_role'" pi-pcloud.open_access "access to every SSO user"
refusal "'{suggestion_prompts}'" pi-pcloud.prompt_suggestions "prompt suggestions"
refusal "target text := 'http://agentgateway:4000/v1'" http://agentgateway:4000/v1 "failed to register http://agentgateway:4000/v1"

fresh
echo stale >"$WORK/db/others"
bootstrap "target text := 'http://agentgateway:4000/openrouter/v1'"
fails "a key that cannot be corrected" "failed to correct the key for http://agentgateway:4000/openrouter/v1"

fresh
bootstrap "= 'http://agentgateway:4000/openrouter/v1'"
fails "a connection that cannot be read" "could not read Open WebUI's connection to http://agentgateway:4000/openrouter/v1"

fresh
rm "$KEY"
bootstrap
fails "a gateway key that cannot be read" "no readable agentgateway LLM API key"
ok "  once every seed is made" "$calls" "$(printf '%s\n' "$every_write" | grep -v '^http')"

fresh
bootstrap "key LIKE 'pi-pcloud.%'"
fails "a config table that cannot be read" "could not read Open WebUI's config table"
ok "  and nothing is written" "$calls" ""

fresh
bootstrap "SELECT EXISTS (SELECT 1 FROM \"user\""
fails "accounts that cannot be read" "could not read Open WebUI's accounts"
contains "  once what needs none is seeded" "$calls" pi-pcloud.web_search

fresh
bootstrap no-restart
fails "an Open WebUI that does not restart" "could not restart open-webui"

fresh
echo f >"$WORK/db/admin"
bootstrap
ok "an Open WebUI without an account succeeds" "$rc" 0
contains "  and leaves the rest for later" "$log" "no Open WebUI account yet"
ok "  but takes what needs none" "$(printf '%s\n' "$calls" | wc -l)" 10
bootstrap
ok "  once" "$rc [$calls]" "0 []"

for stopped in stopped no-postgres; do
    fresh
    bootstrap "$stopped"
    ok "nothing is done while it cannot be ($stopped)" "$rc [$calls]" "0 []"
done

finish
