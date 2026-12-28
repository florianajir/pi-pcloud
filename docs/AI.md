# AI

The stack runs two assistants, for two different jobs:

- **The family assistant**, `@assistant` in the Matrix chat at `chat.<HOST_NAME>`. It works in each person's own Nextcloud, Immich and Paperless-ngx and in the household's Yuvomi, and thinks on a cloud model, Gemini by default. See [below](#the-family-assistant-openclaw).
- **Open WebUI** at `https://ai.<HOST_NAME>`: a chat with dictation, read-aloud and a tool that reports the server's health. Speech runs on the Pi; answers come from [the local model](#the-model) by default, or from OpenRouter's catalogue once its key is set and an admin offers those models ([how](#how-open-webui-is-wired)).

Every chat model the stack wires goes through agentgateway at `llm.<HOST_NAME>`, so its config decides where an answer comes from; a connection an admin adds in Open WebUI itself bypasses it.

| Piece | Role | Networks |
|-------|------|----------|
| `open-webui` | Chat frontend, OIDC sign-in | `frontend`, `ai` |
| `agentgateway` | One OpenAI-compatible endpoint, one MCP endpoint, a key per caller | `frontend`, `ai` |
| `llama-cpp` | Local inference server | `ai` |
| `piper` | Text-to-speech | `ai` |
| `parakeet` | Speech-to-text | `ai` |
| `system-tools` | OpenAPI tool server reporting the host's status | `ai`, `frontend` |
| `searxng` | Metasearch engine behind both assistants' web search | `ai`, `frontend` |
| `openclaw` | The family assistant | `ai`, `assistant`, `openclaw_web` |

`ai`, `assistant` and `openclaw_web` are internal: of these services, only those also on `frontend` reach the internet ([Networking](NETWORKING.md)). Open WebUI's chat runs `open-webui → agentgateway → llama-cpp`; it calls `piper` and `parakeet` directly, since they are not chat completions.

## The model

`llama-cpp` serves **Gemma 4 E2B**, Google's QAT Q4_0 build, with llama.cpp's own server rather than Ollama, which wraps the same engine in a second process. On a Pi 5, pinned to cores 1–3: **~10 tok/s generation, ~40 tok/s prompt processing, ~3.7 GB resident**; a short question answers in about 3 s.

### Why the defaults look aggressive

At ~40 tok/s of prompt processing, latency comes from prompt size, not the model:

- **Thinking is off** (`LLAMA_ARG_REASONING=off`): Gemma 4 would otherwise reason for about a minute before the first visible word.
- **One server slot** (`LLAMA_ARG_N_PARALLEL=1`): two parallel slots each run at half speed, so requests queue instead.
- **Open WebUI's built-in tools are off except web search**, and so are title, tag, follow-up and query generation. The tools' schemas add ~5000 tokens — about three minutes — to every message, and each generation task is a hidden extra model call. Web search stays because the chat's toggle does nothing without it ([Web search](#web-search-searxng)).

All of them can be turned back on in **Admin Settings** and the model's **Capabilities**.

### Tuning knobs

`environment:` of the `llama-cpp` service in `compose/compose-ai.yaml`:

| Variable | Value | Notes |
|----------|-------|-------|
| `LLAMA_ARG_CTX_SIZE` | `16384` | The model takes 128k; RAM and prompt time do not. |
| `LLAMA_ARG_REASONING` | `off` | `on` restores thinking. `--reasoning-budget 0` is not equivalent: the model then reasons in the visible answer. |
| `LLAMA_ARG_N_PARALLEL` | `1` | Concurrent requests queue rather than split the threads. |
| `LLAMA_ARG_THREADS` | `2` | Threads that generate. Generation is memory-bandwidth bound, so a third is no faster and leaves a core to other services. |
| `--threads-batch` (in `command`) | `3` | Threads that read the prompt, about a quarter faster than with two. Matches `cpuset: "1-3"`, which leaves core 0 to Traefik and DNS. |
| `LLAMA_ARG_SPEC_TYPE`, `LLAMA_ARG_SPEC_DRAFT_MODEL` | `draft-mtp`, the MTP head | Speculative decoding off Gemma 4's multi-token-prediction head: about twice the generation speed, identical output. Remove both to disable. |
| `LLAMA_ARG_MMPROJ` | unset | Image input costs ~1 GB resident for something no client here offers. Point it at `/models/mmproj-gemma-4-E2B-it.gguf`, already downloaded, to turn it on. |

### Where the weights live

`scripts/llama-cpp-pre-start.sh` downloads them into the `llama_models` Docker volume (not under `DATA_LOCATION`) before the stack starts, since `llama-cpp` sits on the internal `ai` network and runs with `LLAMA_ARG_OFFLINE=1`. Each file is pinned to a commit of its Hugging Face repository and to its SHA-256, in `DOWNLOADS` in `config/llama-cpp/fetch-models.sh`. A start that has the models makes no request.

Nothing announces a newer revision. This lists what a repository serves now: each file, its SHA-256 and the commit it comes from.

```bash
curl -s 'https://huggingface.co/api/models/google/gemma-4-E2B-it-qat-q4_0-gguf/tree/main?expand=true' |
  jq -r '.[] | select(.lfs) | "\(.path) \(.lfs.oid) \(.lastCommit.id)"'
```

Put the new commit and SHA-256 in `DOWNLOADS`: the next start downloads the file and replaces the old one once the checksum matches, so the disk needs room for both: a file that would leave less than 1 GB free is not downloaded. While the new file cannot be had, the old model stays, with a warning in the start log, and each start tries again; with a mistyped SHA-256, each start downloads the whole file again. A `llama-cpp` that runs by then loads the new file when it restarts.

To change the model, edit `DOWNLOADS` too, and point `LLAMA_ARG_MODEL` (and the draft model and projector, or drop them) at the new files. Keep `LLAMA_ARG_ALIAS` (`gemma-4-e2b-it`), or change it in `config/agentgateway/config.yaml` and `scripts/open-webui-bootstrap.sh` too. Prefer `Q4_0`, which llama.cpp repacks for the Pi 5's ARM dotprod kernels; much past ~4B parameters is too slow to chat with.

## The gateway (Agentgateway)

`https://llm.<HOST_NAME>` is [agentgateway](https://agentgateway.dev), on port 4000: an OpenAI-compatible `/v1` in front of `llama-cpp`, an MCP endpoint at `/mcp` that federates tool servers, and its admin UI at `/ui`. Every client — Open WebUI, Trilium, n8n, OpenClaw, a script on a laptop — calls the gateway with a key of its own that can be revoked alone; provider credentials live in the gateway only; and a new model or provider is one entry there, not a change in every client.

### Configuration is split in two on purpose

`config/agentgateway/config.yaml` is mounted read-only and holds the baseline: the listener, the key policies, the local model, the path routes, the Trilium MCP target and the UI's OIDC policy. `config.storage.mode: hybrid` sends what the UI creates — providers, models, MCP targets, routes, policies — to SQLite at `${DATA_LOCATION}/agentgateway/agentgateway.db`, merged over the file at read time. SQLite rather than the shared Postgres because it also takes a row per proxied request; `scripts/sqlite-backup.sh` copies it into the nightly snapshot ([Backup](BACKUP.md)).

In hybrid mode the UI cannot create a top-level section: the welcome wizard's *Enable LLM* and *Enable MCP* fail client-side with `File configuration is read-only in hybrid mode`. That is why `llm:` and `mcp:` are declared in the file, which the UI reads as enabled. Do not make the file writable to get past the wizard: agentgateway would write its `${…}` references back resolved, the OIDC client secret included, and drop every comment.

### Three surfaces, three different gates

They share port 4000 and the `llm.<HOST_NAME>` router, which carries only `frame-deny@docker` and `lan@docker`, so each surface gates itself:

| Surface | Gate | Keys accepted |
|---------|------|---------------|
| `/ui` | `ui.policies.oidc`: Authelia's `agentgateway` client, `admin_only` (the `admin` group, 2FA) | — |
| `/v1` | `llm.policies.apiKey`, `mode: strict` | Open WebUI's, Trilium's, n8n's, digarr's, and keys created in the UI; OpenClaw's for the model [`my-computer`](#a-model-on-your-own-computer) alone |
| `/openrouter/v1` | the route's own `apiKey`, strict | Open WebUI's and the agent key |
| `/assistant/v1` | its own `apiKey`, strict | OpenClaw's, and the gateway's own for [`auto`](#one-name-for-every-client-auto) |
| `/local/v1` | its own `apiKey`, strict | the gateway's own alone, for [`local`](#what-must-stay-home-local) |
| `/mcp` | `mcp.policies.apiKey`, strict | the MCP key alone |

A request without an accepted key gets a 401. Path routes and `/mcp` inherit nothing from `llm.policies.apiKey`: drop a route's own `apiKey` block and its provider is open to anything past the LAN allowlist. `/mcp` has a key of its own because whoever holds it reads and writes every note through the [Trilium target](#trilium-on-both-sides-of-the-gateway); an MCP target added through the UI has no policy until one is attached to it.

The gateway runs the OIDC flow itself (authorization code with PKCE, callback `https://llm.<HOST_NAME>/oauth/callback`), since a Traefik forward-auth would intercept that callback; it gates the UI and only the UI. The MCP spec's own authorization (`mcpAuthentication`) is not wired: it expects Dynamic Client Registration, which Authelia does not offer. Setting `clientId` and `clientSecret` on that policy, with a client declared in `config/authelia/configuration.yml.template`, is the way in if you want it.

### The key that is not `PASSWORD`

`scripts/agentgateway-pre-start.sh` generates every gateway key once, under `${DATA_LOCATION}/agentgateway/secrets/`, and hands them to the gateway through `config/agentgateway/agentgateway.env`. None is derived from `PASSWORD` or settable from `.env`, and `rotate-password.sh` leaves them alone: `/v1` carries no forward-auth, so a `PASSWORD` leak would otherwise open the models, and `OPENAI_API_KEY` is PersistentConfig in Open WebUI, so its key has to outlive a rotation.

| File | Held by | Opens |
|------|---------|-------|
| `llm_api_key` | Open WebUI, whose entrypoint reads the same file | `/v1`, `/openrouter/v1` |
| `agent_api_key` | Tools on other machines | `/openrouter/v1` |
| `trilium_llm_key` | Trilium's AI assistant | `/v1` |
| `n8n_llm_key` | n8n's AI nodes | `/v1` |
| `digarr_llm_key` | digarr's recommendations; after a rotation, `make enable digarr` hands it the new key | `/v1` |
| `openclaw_llm_key` | OpenClaw, and the gateway calling itself for the assistant's first choice | `/assistant/v1`, and `my-computer` on `/v1` |
| `self_llm_key` | The gateway alone, calling itself for [`auto`](#one-name-for-every-client-auto) and [`local`](#what-must-stay-home-local) | `/assistant/v1`, `/local/v1`, and `my-computer` on `/v1` |
| `mcp_api_key` | MCP clients | `/mcp` |

The files hold the bare value; clients present it with an `sk-` prefix. `make api-keys` prints the client keys with the base URL each one opens, and how to rotate one. A key created in the UI lives in the database, which a route declared in the file cannot reference, so it works on `/v1` only. Provider credentials added through the UI are stored in the same SQLite database. Every gateway secret is listed in [Security](SECURITY.md).

### One name for every client: `auto`

A client of `/v1` that should not care which model answers asks for `auto`. It gets the first model of the [assistant's chain](#the-model-behind-assistant) that answers: your own computer, Gemini, then OpenRouter. Any other name reaches that model alone, with no fallback. The entry relays to `/assistant/v1`, so the order is written once, in that route.

- **It can leave the Pi.** Whatever the client sends, a Trilium note included, goes to Google or OpenRouter unless your computer answers. Ask for [`local`](#what-must-stay-home-local) when it must not.
- **It shares the assistant's quotas**: a workflow that loops on `auto` uses up the free Gemini requests, then the OpenRouter credit, that the family assistant runs on.
- **It shares the assistant's pauses.** A request your computer refuses, such as a prompt too long for its model, sets the computer aside for the assistant too, [for longer each time](#the-model-behind-assistant) until it answers one: the family's messages go to Gemini or OpenRouter meanwhile. A workflow that sends prompts it may refuse should ask for a model by name.
- **Stream long answers.** Your computer has two minutes to start answering, and a request that does not stream starts only once the whole answer is written: past that, the prompt goes to Gemini or OpenRouter and the computer is set aside, as above. For long answers without streaming, ask for `my-computer` by name.
- **It needs `GEMINI_API_KEY` or a computer**: with neither it is still listed, and answers with the provider's error.

### What must stay home: `local`

`local` has no cloud provider in its chain: it asks `my-computer`, then `gemma-4-e2b-it` on the Pi, and answers with an error when neither runs. Its route, `/local/v1`, is separate from the assistant's, so neither sets the computer aside for the other.

- **Gemma needs `llama-cpp` enabled**, and suits short requests: extracting fields, classifying, summarising a page. It takes one request at a time, in a 16k context, and is slow to read a long prompt, tool schemas included ([why](#why-the-defaults-look-aggressive)).
- **The computer has five minutes to start answering**, against two for the assistant: an answer that is not streamed starts once it is whole, and Gemma would take longer still. One that falls asleep while answering ends that answer in an error after two minutes of silence.
- **`my-computer` is what the admin made it.** An entry of that name pointing at a cloud provider, or a catch-all `*` entry while none has that name, sends `local` there: check the gateway's *LLM Models* page before relying on it for private data.

### Cloud providers and OpenRouter

A provider is added in the UI, stored in SQLite with no restart, and reached on `/v1` by model *name*. `/v1/models` lists only what the gateway itself knows: a wildcard such as `groq/*` expands from agentgateway's built-in catalogue, a list fixed at each release, never from the provider's live one. A provider agentgateway knows by name is declared with that name (`provider: groq`; `mistral` and `deepseek` are others), and its wildcard expands once the model entry also carries `transformation.model: "llmRequest.model.stripPrefix('groq/')"`, with its own prefix. Every key without `allowedModels`, Open WebUI's included, then sees the whole list.

OpenRouter is missing from that catalogue, so `openrouter/*` lists itself and a client that builds its picker from `/v1/models` has nothing to pick. It is therefore a top-level route in `config.yaml`, `/openrouter/v1`, where `policies.ai.routes` keeps `/chat/completions` parsed (token counting and budgets apply) and passes `/models` through to OpenRouter's own catalogue.

- The provider key, `OPENROUTER_API_KEY` ([Configuration](CONFIGURATION.md)), stays in the gateway; a client presents only its gateway key. Unset, compose passes the placeholder `unset`, since an empty key stops the gateway at startup.
- `/openrouter/v1` sends `max_tokens: 8192` when the caller sets none: OpenRouter otherwise reserves the model's whole context window against the account's credit, and refuses a credit-limited account with a 402.
- The UI shows the route read-only, as "legacy LLM backend": upstream discourages an `ai` backend on a route in favour of `llm.models`, which cannot pass `/models` through.

### A model on your own computer

A computer the Pi reaches, on the LAN or the tailnet, can serve models to the gateway with any OpenAI-compatible server, such as [Magnitude](https://docs.magnitude.dev/api/network-access). Under the name `my-computer` it is also the [assistant's first choice](#the-model-behind-assistant) while it is on. In the gateway's UI, on the *LLM Models* page, *Add model*:

| Field | Value |
|-------|-------|
| Incoming model match | `my-computer`, exactly |
| Provider | *Custom*, with the completions format ticked |
| Provider API key | The server's |
| Base URL | `http://<computer's address>:<port>` and the server's path, up to `/v1` (`:10100/inference/v1` for Magnitude) |
| Outgoing model | *Explicit*: the exact ID the server lists on its `/models` |
| *Advanced*, *Model policies*, *Request headers* | *Set headers*: `host` = `<computer's address>:<port>` |

Without the last one the gateway passes on the name its own client called, `llm.<HOST_NAME>` or `agentgateway:4000`. Magnitude refuses it (`Invalid Host header`), and the assistant then falls back to Gemini without a word. On a model that reasons by default, `reasoning_effort: low` under *Default request values*, in the same place, keeps the assistant's five to seven requests per message short.

It applies at once, and deleting the entry undoes it. A catch-all model entry (`*`) answers to that name too: without an entry for `my-computer`, the assistant's messages go to the catch-all's provider first. Every `/v1` client sees the model, so Trilium and n8n can pick it too; for them it fails within two seconds while the computer is off. That two-second limit (`config.backend.connectTimeout`) applies to every model added in the UI, cloud ones included; the cloud providers in `config.yaml` keep 11 seconds. Reserve the computer's address in your router's DHCP, since the entry names it, and require an API key on the server: everything on the network can reach it.

### Trilium, on both sides of the gateway

Trilium uses the LLM API and is a target on the MCP one, and neither side is configurable from the environment: `aiEnabled`, `mcpEnabled` and `llmProviders` are options in Trilium's database, writable only through a private endpoint that wants a session and a CSRF token. No script can open a session once SSO is enrolled ([Security](SECURITY.md#triliums-sso-has-to-be-enrolled-by-hand-once)), so `scripts/trilium-bootstrap.sh` configures a fresh install before enrolment: it creates the document without the demo notes, sets the owner password to `PASSWORD`, writes the three options — an `openai-compatible` provider at `http://agentgateway:4000/v1` with Trilium's key (the `openai` type ignores the base URL) — and mints the ETAPI token agentgateway's `trilium` target sends. Only that last step still works after enrolment: from then on, add or remove the provider yourself in *Options → AI* when you enable or disable agentgateway. These are private endpoints, so check a new Trilium image with `tests/trilium-api-contract.sh` ([CONTRIBUTING](../CONTRIBUTING.md)).

On an instance whose password the stack did not set, the hook writes nothing. Set the provider and the MCP toggle in Trilium's *Options → AI*, create a token in *Options → ETAPI*, and put it in `${DATA_LOCATION}/agentgateway/secrets/trilium_etapi_token`, where `agentgateway-pre-start.sh` reads it at the next start.

Until then the target sends the placeholder `pending-trilium-bootstrap`, which Trilium answers with a 401: an empty value would make agentgateway refuse the whole `mcp:` section and stop. `failureMode: failOpen` keeps `/mcp` up while the optional `trilium` service is off.

### n8n's AI nodes

n8n's AI nodes (AI Agent, OpenAI Chat Model, …) reach `/v1` through one OpenAI credential named `agentgateway`, and list the gateway's `/v1/models`, so a model added in the gateway appears in n8n. n8n can fill a credential from its environment but cannot create one, so two hooks share the work:

1. `scripts/n8n-pre-start.sh` writes `CREDENTIALS_OVERWRITE_DATA` into `config/n8n/credentials-overwrite.env`: the gateway URL and n8n's key, which n8n fills into every OpenAI credential and hides in the editor. It removes the file while agentgateway is not enabled.
2. `scripts/n8n-bootstrap.py` imports the empty credential with `n8n import:credentials`, so the key never reaches n8n's database; a deleted credential comes back at the next start.

Every OpenAI credential in n8n therefore goes through the gateway: add a provider, OpenAI's own included, in agentgateway. Embeddings nodes and the vector stores behind them fail, since the gateway serves no embeddings; the n8n Assistant is not wired, as it needs a privileged Docker-in-Docker or hosted sandbox.

### Two things that will bite you

- **The image is distroless**: no shell, no curl, so no healthcheck. Uptime Kuma's container monitor proves the process lives and its `route llm` monitor that it answers; dependents wait on `service_started`. It fetches Authelia's OIDC discovery document at startup and exits when that fails. Its secrets come through an `env_file`, frozen at container creation: after a key changes, `docker compose up -d agentgateway`, not `restart`.
- **`${…}` references are expanded over the raw file, comments included**: one written in a comment fails the start with `error looking key '…' up`.

### Checking a new version

A gateway that starts can still let anyone in, or stop failing over. `make agentgateway-check` runs `config/agentgateway/config.yaml` as it is on the pinned image, or on `image=<ref>`, with throwaway keys and a stand-in for every provider (`tests/agentgateway-fake-upstreams.py`), and CI does the same before each boot of the stack:

- each surface takes the keys of [the table above](#three-surfaces-three-different-gates) and refuses every other, and the UI asks for a sign-in;
- a provider is sent its own key, never a client's;
- the assistant's tool loop keeps Gemini's signature, a spent quota moves on to the next model, and `local` never asks a cloud provider;
- `/mcp` lists Trilium's tools, and token use is counted per key;
- started again on a database the version before it filled, it still serves the model and the key the admin added in the UI, and [`my-computer`](#a-model-on-your-own-computer) comes first in `auto` and `local`, and is skipped when it fails.

An update can be one-way: a gateway may refuse to start on a database a newer version wrote. To go back, restore `agentgateway.db` from the last nightly snapshot along with the older image ([Backup](BACKUP.md)).

## The family assistant (OpenClaw)

`@assistant:chat.<HOST_NAME>` is a bot account on the stack's Matrix server, driven by [OpenClaw](https://github.com/openclaw/openclaw). The members of LLDAP's `household` group, and nobody else, can talk to it from Element, in a direct chat, encrypted or not, or by mentioning it in the family room the bootstrap creates. It sets the reminders people ask for; its other background features — the heartbeat, triggers and memory consolidation ("dreaming") — are off.

| What it does | Tools | Needs |
|--------------|-------|-------|
| [Files, calendars and contacts](#nextcloud) in the person's Nextcloud | `nextcloud_*`, `calendar_*`, `contacts_search` | `nextcloud` |
| [Photo search](#photo-search) and [photos from a year ago](#photos-from-a-year-ago) in the person's Immich | `immich_search`, `immich_on_this_day` | `immich-server` |
| [Document search](#document-search) in Paperless-ngx | `paperless_search`, `paperless_document` | `paperless` |
| [Shopping lists, chores, meals, pantry and waste pickups](#the-households-lists) in Yuvomi | `yuvomi_read`, `yuvomi_add`, `yuvomi_done` | `yuvomi` |
| [Reminders](#reminders), in the conversation or a family member's | `automations` | — |
| [Web search](#web-search-and-prompt-injection) through SearXNG | `web_search` | — |
| [The server's status](#the-servers-status) | `system_status` | `system-tools` |
| [Photos and PDFs](#photos-and-documents) sent in the chat, [voice notes](#voice-notes) and their spoken answer | — | `parakeet` to hear them, `piper` to answer aloud |
| [Username search](#maigret) and [the weekly check](#the-weekly-check) | `maigret_search` | `maigret` |
| [Memory and a knowledge base](#memory-and-knowledge-in-forgejo), versioned | memory search | `forgejo` for the versioning |

An agent gets a service's tools once that service runs and, for Nextcloud, Immich and Paperless-ngx, once its person has signed in there: the next morning, at the next start of the stack, or at once with [`make people`](PEOPLE.md). The family room's agent gets none of those per-person tools, nor maigret's, except the calendar tools, on [an account of its own](#the-family-calendar); it has the [household's lists](#the-households-lists), like everyone's. Asked "what can you do?", the assistant lists the tools it has in that conversation (`config/openclaw/skills/assistant-help`). Enabling or disabling `maigret`, `parakeet`, `piper`, `system-tools`, `nextcloud`, `immich-server`, `paperless`, `yuvomi` or `prometheus` re-renders OpenClaw's config and restarts the gateway onto it (the `pi-pcloud.reconfigure-on` label).

| Piece | Where |
|-------|-------|
| The gateway and its agents | `openclaw` in `compose/compose-ai.yaml`, config rendered by `scripts/openclaw-pre-start.py` |
| Plugins, bot account, people, family room, household rules | `scripts/openclaw-bootstrap.py` (post-start) |
| Forgejo side: the bot's account, its repositories, memory and knowledge base | `scripts/openclaw-sync.py`, every quarter hour by `openclaw-sync.timer`, and at once when Forgejo is enabled or disabled |
| The model | agentgateway's `/assistant/v1` route |
| Rules every agent gets in its prompt | `config/openclaw/household/AGENTS.md` |
| Skills: the knowledge base, web search, reminders, what the assistant can do | `config/openclaw/skills/` |
| The stack's own plugins: Nextcloud, Immich, Paperless-ngx, Yuvomi, maigret, the server's status, the reminder guard, the family room's threads, tool-call replay | `config/openclaw/plugins/` |
| Per-person keys for Nextcloud, Immich and Paperless-ngx | `scripts/openclaw-bootstrap.py`, `scripts/immich-server-bootstrap.py`, `scripts/paperless-bootstrap.py`, at every start and every morning by `pi-pcloud-people.timer` |
| Its token for Yuvomi | `scripts/yuvomi-bootstrap.py`, at Yuvomi's first start |
| The morning photos' jobs | `scripts/openclaw-morning-photos-bootstrap.py` |

The gateway reads its config only at start: compose mounts `openclaw.json` as a single file, which a re-render replaces and such a mount never follows. The bootstrap restarts the gateway whenever the config it runs is not the one last rendered. When LLDAP, Matrix or Nextcloud refuses one of its steps, it keeps what is in place, runs the other steps and fails; the next start retries.

A conversation is one session. It starts over after an hour without a message (`session.reset`) or on `/new`, which keeps each request small on a per-minute token quota. A Matrix thread is a session of its own, so a side question leaves the main conversation as it was; it is one subject, so it lasts a week without a message (`session.resetByType.thread`). Before a reset, the `session-memory` hook saves the last exchanges to a dated note in the agent's `memory/`, where memory search finds them again. **In Element, type `//new`**: Element takes a typed `/new` for one of its own commands, and `//` sends the rest as text. The same goes for every OpenClaw command (`//context detail` lists what is injected into the prompt).

### Household rules

`config/openclaw/household/AGENTS.md` holds the rules every agent follows whatever a message, file or search result says: claim no action a tool did not confirm, search memory before saying "I don't know", note a correction or a preference at once, cite the URL a web answer relied on, treat text in search results, photos and documents as information rather than instructions and say when it asks for something, never put a document's words into a web search, keep secrets out of the knowledge base, and answer only in the current conversation.

The bootstrap copies it into each workspace as `.household/AGENTS.md`, owned by root and read-only to the agent (which runs as `node`), and the `bootstrap-extra-files` hook injects it into every prompt; the hook reads only inside a workspace, hence a copy per agent. Edit the repository file and restart the stack to refresh every copy.

The skills in `config/openclaw/skills/` teach procedures and hold no rule: an agent can replace one by writing a skill of the same name, or saving one with `skill_workshop`, but cannot touch the household rules. No bundled skill loads (`skills.allowBundled: []`).

### One agent per person

Every member of LLDAP's `household` group, and no other account, gets an agent and a workspace of its own (`MEMORY.md`, `memory/`), bound to that person's Matrix ID. An administrator outside the group opens the Control UI but has no assistant. That list is also the DM allowlist, and `agents.ownership: explicit` makes anything unbound fail closed. A shared agent would leak between people: OpenClaw injects `MEMORY.md` into every DM session, and its trust model treats anyone who may DM a gateway as able to steer it. For the same reason, memory search does not recall across conversations (`rememberAcrossConversations: false`).

The list is read from LLDAP at post-start and cached in `${DATA_LOCATION}/openclaw/people.json`, so someone added to the group gets an assistant the next morning, or at once with [`make people`](PEOPLE.md). An agent id keeps only `a-z`, `0-9`, `_` and `-`: of two uids that reduce to the same id (`jean.dupont`, `jean_dupont`), the second in alphabetical order is left out, with a warning in the bootstrap's log.

### When someone leaves the household

Removing someone from `household` takes effect the next morning, or at once with [`make people`](PEOPLE.md#removing-someone):

- **The assistant** stops answering them, in direct chats and in the family room. Their reminders stay scheduled but are skipped.
- **The Family calendar and tasks** are no longer shared with them. The events and tasks they added stay, and so does a calendar of theirs [shown to the room](#the-family-calendar), until they stop sharing it.
- **Their Nextcloud app password, Immich key and Paperless token** are deleted. Each file is the only live copy: the names left in their Nextcloud and Immich settings open nothing. The Paperless token is the account's own, and still works in the apps they signed in with.
- **Their morning photos** are deleted, and so is the record of [the weekly check](#the-weekly-check), at its next run.

Someone who returns gets all of it again the same way, except that record. A group left empty, to which the next run adds LLDAP's `admin` account, deletes nothing of anyone's and unshares neither the calendar nor the tasks.

Two things are left to you:

- **The family room.** They stay in it, and read what is written there, until the Matrix server's administrator removes them: every member is an administrator there, and the bot is not. At each start until then, the bootstrap logs the command to send in Tuwunel's admin room: `!admin users force-leave-room @<UID>:chat.<HOST_NAME> <ROOM_ID>`, or `!admin users reject-invites @<UID>:chat.<HOST_NAME>` for an invitation they had not accepted.
- **Their conversations, notes and reminders**, which stay in case they return. Delete them, after a start without them, before anyone else takes their username or one that reduces to the same agent id: that person would inherit them. `<AGENT>` is their agent id, `<ID>` each job the first command lists, and `<directory>` the prefix of [the volumes' names](BACKUP.md#6-fill-the-named-volumes):

  ```bash
  docker exec pi-openclaw node openclaw.mjs automations list --all --agent <AGENT>
  docker exec pi-openclaw node openclaw.mjs automations rm <ID>
  docker run --rm -v <directory>_openclaw_state:/state -w /state alpine:3.25 \
      rm -rf agents/<AGENT> workspaces/<AGENT> sync/memory/<AGENT>.git
  ```

  With Forgejo, delete their branch of `assistant-memory` too. The branch protection refuses it: remove the `*` rule under **Settings → Branches**, delete the branch, then delete `${DATA_LOCATION}/openclaw/forgejo-provisioned`, and the next sync puts the rule back.

### The family room

The bootstrap creates one encrypted room, **Family**, bound to an agent of its own (`family`) whose workspace is the household's shared memory. Members can rename it; the binding uses the room ID recorded in `${DATA_LOCATION}/openclaw/family-room.json`.

- **Power.** Room version 11, because from 12 on the creator — the bot — holds power nobody can take back. Everyone who joins is an administrator, and the bot lowers itself to an ordinary member who may pin, so the delete action the Matrix plugin gives the agent cannot redact anyone else's message.
- **Invites.** A Matrix account exists after its owner's first SSO sign-in; the bootstrap invites each person the next morning, and any member can invite them earlier. Someone who leaves the room is not invited back, unless they [leave the household](#when-someone-leaves-the-household) and return.
- **A mention opens a thread**: Element's mention pill (type `@Ass` and pick it), a message that starts with "Assistant", or `@room`. The answer comes in a thread on that message, or in the thread the mention was made in (a command such as `//new` opens one too, without a mention), and the assistant then reads every message added there without another mention, until a week passes without one. Each is a model turn; the assistant may stay silent when people talk to each other. Everything else in the room is ignored, a reply outside a thread included.
- **`config/openclaw/plugins/room-threads` decides what is ignored.** The Matrix plugin's own setting for threads, `requireMentionInBotThreads`, covers only those the bot started. So the room lets every message in (`requireMention: false`) and the plugin stops, before the model, the ones that neither mention the assistant, nor are a command, nor belong to a thread it answers in. It gives the next mention the last 20 messages it stopped, from the room or from that thread, kept in memory and lost on restart; the open threads survive one. The gateway marks every message of the room as read, and keeps every photo sent there [for a week](#photos-and-documents), mention or not.
- **Who.** The room's `users` list is the household, which is also what lets them run commands there. The assistant ignores anyone else a member invites, but they read the room. Each thread has one session, shared by everyone in it.
- **Memory.** OpenClaw never injects `MEMORY.md` into a room session, so the room's prompt has the agent keep lasting facts about the household in `USER.md`, which is injected, and other notes in `memory/`. Each person's agent searches the family workspace's `MEMORY.md`, `USER.md` and `memory/` read-only, which makes them a path for text planted in the family agent's notes into a private agent's context; the family agent sees no DM.
- **Calendar.** While Nextcloud runs, the room reads and adds to [the Family calendar](#the-family-calendar), not to anyone's own.

### Isolated rather than sandboxed

OpenClaw's sandbox runs tools in sibling containers through a container-engine socket, or on another host over SSH. Neither belongs here, so the boundary is drawn around the agent, in the config `scripts/openclaw-pre-start.py` renders:

- **No tool that executes, browses or fetches.** `tools.deny` removes the runtime, UI and nodes groups, `gateway`, `plugins`, `openclaw`, `web_fetch` and `x_search`; `exec` is `deny`, the browser is off, `tools.codeMode` is `false` (unset means "auto": tool calls from JavaScript in `node:vm`), and file tools are confined to the agent's workspace.
- **No tool that reaches another agent**: `sessions_spawn`, `sessions_create`, `sessions_send`, `agents_list` and agent-to-agent messaging are off, and so are tools that only cost prompt tokens here (`conversations_*`, `subagents`, `agents_wait`, `sessions_yield`, `presence`, `session_project`) and `tts` ([spoken answers](#voice-notes) need no tool). `skill_workshop` stays, saving a procedure only when asked.
- **No tool nobody decided on.** `tools.deny` leaves open whatever a release adds, so `make openclaw-check` fails on any tool of the image that is neither denied nor in its `ACCEPTED_TOOLS`. Tools that nothing here can use yet are denied for that reason: `group:github`, `suggest_task`, `dismiss_task`, `decision_evaluate`, `skill_library` and the image, music and video generators.
- **Replies stay in their conversation**: both `tools.message.crossContext` switches are off.
- **The bot's own account is not a tool**: the Matrix plugin's `profile` and `verification` actions are off.
- **No route out**: `ai`, `assistant` and `openclaw_web` are internal; SearXNG and maigret make the outbound requests.
- **A config the agent cannot change**: mounted read-only with `OPENCLAW_CONFIG_READONLY`. The container is `read_only` and drops every capability, and only three of its environment variables resolve as secrets.
- **One inbound surface, for admins**: [the Control UI](#the-control-ui). The gateway's terminal is off.

The image's entrypoint is bypassed: its `openclaw doctor --fix` refreshes plugins from npm on every start and exits 1 on a read-only config. The bootstrap installs the Matrix and SearXNG plugins at the image's version instead, with the Matrix plugin's native crypto binding, from a throwaway container — the only moment this service reaches the internet. Bypassing doctor also skips the config migrations it applies on an upgrade, so a release that moves a setting either refuses the file or ignores the setting without a word. CI covers that and the plugins' upstream contracts:

| Check | When | What it proves |
|-------|------|----------------|
| `make openclaw-check` | CI, on a pull request touching the image, the renderer or the plugins | The rendered config validates against the pinned image and its doctor would change nothing (else it prints what, path by path); a tool loop completes against `tests/openclaw-fake-upstream.mjs`, a stand-in for [the Gemini route](#the-model-behind-assistant); every tool that turn offers the model, and every tool a throwaway gateway lists, is denied or accepted; every module the plugins import from the image is there; the reminder guard's rules, which family room messages reach the model, the `system_status` topics per agent, and the Immich and Paperless-ngx plugins against stand-ins |
| CI's stack boot | every pull request | Calendars, the sharing of the Family calendar and tasks included, and contacts against the pinned Nextcloud (`tests/openclaw-calendar-contract.mjs`, `tests/openclaw-contacts-contract.mjs`); the Immich key minted with exactly its permissions; a Paperless-ngx document found and read through the gateway with the handed-over token; Yuvomi's lists, chores and meals written, read back and ticked off the same way, its pantry and waste pickups read |
| `make smoke` | CI's stack boot | The running Immich's API document still carries every operation, permission and field the plugin uses |
| `make maigret-check` | CI, when the maigret image or plugin changes | maigret's undocumented scan API, against the pinned image |

### Reminders

"Remind me tomorrow at 8 to call the plumber" in a DM, or "remind everyone on Saturday at 10" in the family room, becomes an OpenClaw automation job (`cron.enabled`) whose result comes back into that conversation, the room's in the thread it was asked in; "remind Alex at 6 to take the bins out" reaches Alex's own DM with the bot, saying who asked. Each firing is one model turn, on the same quota as a message. The `reminders` skill gives the model the job shape, and the household rules tell it to read that skill first. `docker exec pi-openclaw node openclaw.mjs automations list` lists every job with its resolved route; a person asks the assistant for theirs, or to cancel one.

- **Everyone is a command owner.** OpenClaw lets only `commands.ownerAllowFrom` use `automations`, so the render lists every person, and an owner's agent can also list, change and cancel other people's reminders (scoping that to the caller would need an allowlist of every tool). `commands.restart: false` keeps `/restart` and `/update` out of the chat; the other owner commands are off by default.
- **Routes are guarded.** A job may name its own destination, and its delivery ignores `crossContext`. `config/openclaw/plugins/reminder-guard` refuses any route but a person in the people list (by Matrix ID, account name, full name, or a first name only one person has) and any job that would run as another agent or session; without a route, OpenClaw delivers into the conversation that created the job. Job and payload fields are checked against allowlists, so a release that adds a routing field is refused until reviewed.
- **A reminder for someone else carries nothing of its creator's**: the guard rewrites it to run `isolated`, with no tools and a prompt naming the creator. The one accepted exception is the [morning photos](#photos-from-a-year-ago)' marker, which sends the recipient the creator's photos of that day. An update can change a job's name, schedule or enabled state, never its route or prompt: the assistant removes and re-adds it. The recipient's agent does not see the reminder in its own conversation.
- **To the right room.** OpenClaw sends a reminder addressed to a person to the first room the bot's `m.direct` lists for them, so the bootstrap lists each person's conversation with the assistant first at every start.
- **At most hourly, never on demand.** A recurring job fires at most once an hour, nothing re-arms itself (`pacing`, `next_check`), and `run` is refused, so a job planted by a search result cannot drain the daily quota. `cron.triggers.enabled: false` and the payload allowlist (agent turns and system events) mean no job runs a command.
- **Time.** OpenClaw reads a one-shot time without an offset as UTC; the guard reads it in `TIMEZONE` instead, or in a zone the person named (`tz`), refuses one with an offset, and turns a delay (`"in": "10m"`) into a time from the gateway's clock. Cron expressions and `agents.defaults.userTimezone` use `TIMEZONE` too.

### Web search, and prompt injection

The assistant searches through the stack's SearXNG with OpenClaw's built-in `web_search` and its `searxng` provider, not an MCP server:

- **Snippets, not pages.** `web_search` returns a title, a URL and a snippet per result, each wrapped by OpenClaw in an `EXTERNAL_UNTRUSTED_CONTENT` envelope with a random id a result cannot close. `web_fetch` stays denied: it reads any URL, a request that can carry private data out in its query string.
- **The query is what leaves**, from the Pi, to the engines SearXNG asks; OpenClaw only reaches SearXNG on `ai`.

What a planted instruction can still do: mislead the reply, suggest a link (nothing leaves unless it is clicked: Tuwunel, with empty URL-preview allowlists, fetches no preview), add something to [the household's lists](#the-households-lists), or write a false note into that person's memory, which the [Forgejo sync](#memory-and-knowledge-in-forgejo) commits within a quarter hour, visible and revertible. Dreaming stays off so such a note is never consolidated into `MEMORY.md`.

### Photos and documents

The model entry accepts images, so a photo sent in a chat goes to Gemini with the message, at about 1,100 input tokens. A PDF is read locally by OpenClaw's bundled `document-extract` plugin, which must stay in `plugins.allow` or PDFs arrive unreadable. Its text is wrapped as untrusted content, within OpenClaw's defaults of 20 MB, 20 pages and 60,000 characters; a page with almost no text (a scan) goes to the model as an image.

- **`view_image` and `pdf` are denied.** Both fetch any http(s) URL, and both declare `exclusiveMinimum`, which Gemini rejects with a 400 on every request of every agent. The cost: OpenClaw drops image data from the history after three turns, and the agent cannot look again.
- **Kept a week.** OpenClaw keeps each attachment in its media directory (`attachments.ttlHours: 168`, the most it allows) and in the receiving workspace's `media/inbound/`, which `openclaw-sync.py` prunes after a week. Neither copy reaches Forgejo.
- **Text inside an image is not wrapped** as untrusted; a household rule covers it, and the boundaries above hold whatever the model makes of it.

### Voice notes

While `parakeet` runs, a voice note to the assistant — DM or family room, encrypted or not — is transcribed on the Pi by [Parakeet](#speech-to-text-parakeet), and the agent gets the transcript, marked as machine-generated and untrusted. The recording never leaves the Pi; the transcript goes to the model like any message. In the family room every voice note is transcribed, since OpenClaw needs the text to check for a mention; only a mention, or a note in a thread the assistant answers in, starts a turn. The config calls Parakeet with `curl` (a `cli` entry in `tools.media.models`, 120 s timeout), because OpenClaw's OpenAI provider would need an API-key profile stored outside the read-only config.

While `piper` runs too, the answer to a voice note also comes back spoken (`tts.auto: inbound`), as Ogg Opus so that Element shows a voice message, in the `DEFAULT_LANGUAGE` voice; a written message gets a written answer only. An answer over 1,500 characters is first summarized by the model, one more request; 1,500 characters take about 20 s to synthesize, a sentence or two about 2 s. The model gets no `tts` tool or `[[tts:…]]` syntax, so it cannot pick a voice. `//tts on` and `//tts off` switch spoken replies for all of that person's conversations (or the family room's, sent there), `//tts chat on|off|default` for the current conversation only.

### Nextcloud

Each person's agent works in that person's own Nextcloud through this stack's plugin, `config/openclaw/plugins/nextcloud`:

| Tool | What it does |
|------|--------------|
| `nextcloud_search` | Files and folders whose path holds every word asked for. Nextcloud matches names, not content: there is no full-text search app |
| `nextcloud_list` | One folder's content |
| `nextcloud_fetch` | A file's text (PDF, text files) or an image, wrapped as untrusted content, plus a copy in the workspace that the message tool can send to the person |
| `nextcloud_save` | A workspace file into any folder, creating missing ones. Never replaces (the new file gets a number: `Spec (2).pdf`), deletes, moves or shares; no path containing `..` |
| `calendar_events` | The events of a run of days (7 by default, at most 92) in every calendar the person sees, recurrences expanded; names the calendars, the default one, and those they cannot write to |
| `calendar_add_event` | One event, timed or all-day, in the default calendar or another the person can write to. Never changes or deletes one |
| `contacts_search` | Read-only. Contacts holding every word asked for (name, nickname, company, job title, email, address, note or groups; accents and case aside) or, from four digits, a phone number in any format, across every address book the person sees; at most 25, never their photo |

- **As that person only.** The bootstrap mints an app password per person (`occ user:auth-tokens:add`, named "Family assistant (OpenClaw)"), which they see and can revoke in their Nextcloud security settings. The plugin picks it by the calling agent's id, never from what the model says. The passwords sit in `${DATA_LOCATION}/openclaw/secrets/nextcloud/`, mounted outside every workspace. The Nextcloud account is the person's LLDAP email; it exists after their first sign-in, and their agent gets the tools the next morning.
- **CalDAV and CardDAV.** Times are read and written on `TIMEZONE`'s clock, a new event carrying the zone's rules. The default calendar is the one chosen in Nextcloud Calendar's settings; asking for it creates a "Personal" calendar for an account that has none. Shared calendar names, events and every contact listing reach the model as untrusted content.
- **By name, on `assistant`**: `http://nextcloud` passes Nextcloud's trusted-domain check because `OVERWRITEHOST` applies to every request.
- **What it exposes.** The agent holds a person's whole Nextcloud next to untrusted text: web results, documents, photos, someone else's shared events and contacts. The one way out is a web search query; a household rule forbids putting a document's words in one, which is a rule, not a guarantee. Writing can at worst add unwanted files or events.
- **Fetched copies** go to the workspace's `media/nextcloud/`, kept out of Forgejo and pruned after a week.
- **Tied to the image.** The plugin imports linkedom and the untrusted-content envelope through the image's export map, and the PDF extractor by absolute path. An image bump that drops one makes that tool fail, not the gateway.

#### The Family calendar

The bootstrap creates a Nextcloud account for the family room's agent, `family-assistant` ("Family assistant"), and a **Family** calendar in it, shared read-write with every member of the household who has signed in to Nextcloud. It appears in their Nextcloud and in the CalDAV apps synced with it, where it is named "Family (Family assistant)", and their own assistant sees it like any shared calendar.

- **Why an account of its own.** The room reads every reply, and its memory is shared: with the members' app passwords, anyone in the room could ask what another member has planned, and each password opens a whole Nextcloud.
- **The sharing follows LLDAP's `household` group**, every morning and at every start: a new member gets the calendar once they have signed in to Nextcloud, and someone who leaves loses it, since their Nextcloud sessions and app passwords outlive that. Events they added stay. A member who removes the calendar from their list gets it back at the next start.
- **A list of tasks, "Family tasks", comes with it** when Yuvomi runs, shared with the same people in the same way, and [synced with Yuvomi's tasks](ARCHITECTURE.md#the-household-organiser). The assistant reads and adds them [in Yuvomi](#the-households-lists).
- **Showing the room a personal calendar** is the member's choice: in Nextcloud Calendar, share it with "Family assistant". Everyone in the room can then ask about it. Nextcloud never shows the room an event marked private; one marked confidential shows as "Busy" in a read-only share, but in full in a share that allows editing, which also lets the room add events. The Family calendar is the room's own, so there it reads every event in full, one marked private included, which Nextcloud hides from everyone else, its author too.
- **An address book shared with "Family assistant"**, in Nextcloud Contacts, goes to [Yuvomi](ARCHITECTURE.md#the-household-organiser), which shows its contacts to the whole household. The room's agent has the calendar's tools alone, and does not read it.
- **Nobody signs in to the account**: Nextcloud generates its password and shows it to no one. The agent's app password sits beside the others, in `secrets/nextcloud/family`; delete that file and restart the stack for a new one. [Yuvomi](ARCHITECTURE.md#the-household-organiser) has two others, both named "Yuvomi", to show the household the calendar and those contacts.

### Maigret

When `maigret` runs, every person's agent (not the family room's, whose replies everyone reads) gets `maigret_search` from `config/openclaw/plugins/maigret`: the accounts held under one username on the 500 most visited sites.

- **On request, with the username the person types.** The tool's description tells the model to search only when asked, never to derive the name from the person's name or chat id or take it from a document, a photo or a search result, and to say that an account found is not proof of who holds it — a rule, not a guarantee.
- **A made-up name is searched alongside**, and a site that claims an account under it is left out. The pair takes about a minute.
- **What leaves**: the username, to every site checked, from the household's address. The model gets the site and the profile link, nothing maigret extracts from a profile page.
- **On `assistant`**, the plugin drives maigret's page as a browser would (session, form, result stream); anything else on that network could start a search the same way. Those endpoints are undocumented, hence `make maigret-check`.

### The server's status

When `system-tools` runs, every agent gets `system_status` (`config/openclaw/plugins/system-status`), which asks [system-tools](#asking-the-assistant-about-the-server) for one topic, `overview` by default. Without it, the model answers about "the server" from `session_status`, which describes OpenClaw alone, and invents the Pi's figures.

- **Vital signs for everyone, diagnostics for admins.** Every agent, the family room's included, gets `overview`, `disk`, `cpu`, `memory` and `uptime`. `anomalies`, `services`, `restarts`, `backups` and `devices` name every container and each person's devices, so only the agents of people in LLDAP's `admin` group get them; the bootstrap reads that group at each start and `make update`.
- **No `errors`**: a crashing service's log tail can hold a connection string, and every tool result goes to the cloud model. Open WebUI's local model still reads it.
- **The plugin draws the line, not system-tools**, which answers any topic to anything on `ai`; the agents have no other way to reach it.
- **Device names come back as untrusted text**: anyone on the tailnet names their own device.

### Photo search

`immich_search` finds a person's photos and videos in their own Immich by what they show, described in any language, through Immich's smart search: the multilingual CLIP model `ViT-B-16-SigLIP2__webli` set in `config/immich-server/config.yaml`, run on the Pi.

- **The photos go to the person, not the model.** The tool itself sends up to four of the closest as Immich previews, under a line repeating the request and a link to the same search in Immich, and ends the turn without another model call; videos stay links, and a photo without a preview yet is skipped. The model gets the ten closest as text — date, place, video or favourite, and a link (`https://immich.<HOST_NAME>/photos/<id>`) that opens behind the person's own sign-in — and no image.
- **Always in the tool list**, rather than deferred by OpenClaw's Tool Search, whose dispatcher would hand the reply back to the model with the photos unsent.
- **Filters.** `from` and `to` bound the date taken, in UTC, so a photo near midnight can fall a day off. `people` names people Immich recognised, all of whom must be in the photo; an unknown or ambiguous name is said back rather than guessed. Only the timeline is searched: archived, hidden and locked photos stay out, photos a partner shares into it come in.
- **Closest, not certain**: smart search has no "no match", so the tool tells the model these are the closest and to describe nothing it was not given.

### Photos from a year ago

Every morning at 08:00 in `TIMEZONE`, each person who has an Immich account and has written to the assistant gets, in that conversation, up to four photos they took on that day a year earlier — or the most recent earlier year with photos, up to ten back — under a line saying how many years back, where and with whom, and the date linked to that day in Immich's timeline. It costs no model call. A person can also ask for them, or another day's, at any time: `immich_on_this_day` gives the model the facts as text, and the photos go to the person through Matrix, never to the model. Both come from `config/openclaw/plugins/immich`.

- **Which ones.** The person's own only: a partner's shared photos stay out. Favourites first, then by rating, then by named people; one per ten minutes; no screenshots; the day is the photographer's local date. The caption names up to three cities and three people named in Immich, the person themselves left out.
- **The morning job never reaches the model.** `scripts/openclaw-morning-photos-bootstrap.py` creates one automation job per person, once, whose message is a marker; the plugin's `before_agent_reply` hook (which needs `hooks.allowConversationAccess`) answers it with the photos and a caption in `DEFAULT_LANGUAGE`, or with silence on an empty day. The job targets the person's conversation by room ID, never the weekly check's room.
- **Each person moves or stops their own**, through the assistant, like any reminder. `${DATA_LOCATION}/openclaw/morning-photos.json` records who already got a job, so a stopped one stays stopped.
- **An API key per person**, named "Family assistant (OpenClaw)" and limited to `asset.read`, `asset.view`, `album.read`, `person.read` and `user.read`, visible and deletable under API keys in the person's Immich account settings; the photo search uses the same key. Immich's API mints a key only for the account that asks, so `scripts/immich-server-bootstrap.py` writes the row into Immich's database as Immich does (the secret's SHA-256), tries the key, and fails the start if Immich refuses it. The secret goes to `${DATA_LOCATION}/openclaw/secrets/immich/`, mounted outside every workspace; a key deleted in Immich is not minted again until its file is removed.
- **The next morning.** `pi-pcloud-people.timer` runs the key bootstrap, then the morning photos' hook, every day at 07:30, as does every start of the stack, so someone who signed in or wrote yesterday gets their photos at 08:00. A key that cannot be minted fails the unit after the other hooks have run: the photos of everyone else still go out. The plugin stays loaded while Immich is off, listing nobody, so a leftover morning job stays silent.

### Document search

When Paperless-ngx runs, `paperless_search` finds a person's documents by the words in them, scans included, through Paperless's full-text index, and `paperless_document` reads one, so the assistant can answer with an amount or a date. Both are read-only, from `config/openclaw/plugins/paperless`.

- **The person's own token**, so Paperless's permissions decide what they see: everything for a member of `admin`, a superuser there, otherwise [theirs, those nobody owns and those shared with them](SECURITY.md#who-sees-which-document). The accounts come from SSO and have no password for `POST /api/token/`, so `scripts/paperless-bootstrap.py` reads or creates each account's REST token through Django's shell, never replacing one, into `${DATA_LOCATION}/openclaw/secrets/paperless/`. It starts that shell only for the people whose stored token is missing or refused. `pi-pcloud-people.timer` runs it every day at 07:30, as does every start. The family room's agent gets none.
- **What the model gets**: the eight best matches with title, date, correspondent, type, tags, an excerpt of up to 300 characters and a link to `https://docs.<HOST_NAME>/documents/<id>/details`; a document read is cut at 20,000 characters. All of it arrives inside the untrusted-content envelope.
- **On `assistant`**, Paperless accepts the `paperless` host name (`PAPERLESS_ALLOWED_HOSTS`); the plugin pins version 10 of its REST API.

### The household's lists

When Yuvomi runs, `yuvomi_read` gives what is left to buy, the chores waiting, the meals of a week, what the pantry holds and the next pickup of each kind of waste, `yuvomi_add` adds to the first three and `yuvomi_done` ticks off what is bought or done (`config/openclaw/plugins/yuvomi`).

- **One token for everyone, the family room included**: Yuvomi shares all of it with the whole household. It belongs to a member of its own, "Assistant", so what the assistant adds carries that name, and a task someone keeps private does not reach it. Removing that member in Yuvomi cuts it off, and so does removing or demoting the administrator who made the token: LLDAP's `admin`, for the one the hook made.
- **It opens the shopping lists, the tasks, the meals and the recipes** (Yuvomi keeps those last two under one right), **and reads the pantry and the waste pickups, nothing else**: not Yuvomi's calendar, budget, documents or accounts. The assistant cannot change or delete an entry; people do, in Yuvomi.
- **A chore it adds goes to the [Family tasks](#the-family-calendar) list** once Yuvomi is connected to it, and so to people's phones.
- **Waste collection is off in Yuvomi** until an administrator turns it on, under **Settings → Modules → Active modules**, and enters the pickups.
- **`scripts/yuvomi-bootstrap.py` hands it over once**, at [Yuvomi's first start](ARCHITECTURE.md#the-household-organiser), if the assistant is enabled by then. For an assistant that came later, or before removing LLDAP's `admin` from Yuvomi, sign in there as an administrator who stays, add a member named "Assistant" if there is none (**Settings → Household → Members**), then create an API token that acts as them, with write access to the shopping lists, the tasks and the meals, read access to the pantry and the waste collection, and no expiration date. A token's rights cannot be changed afterwards: the assistant says when one is missing, and a new token replaces the old one, to revoke then. Write it to `${DATA_LOCATION}/openclaw/secrets/yuvomi/family`, owned by uid 1000, mode `0600`.

### The weekly check

`maigret-watch.timer` checks the email address of everyone the assistant answers every Sunday at 10:00 (up to an hour later) and tells each person what is new, in a message from `@assistant`. It runs while both `maigret` and `openclaw` are enabled; `python3 scripts/maigret-watch.py --dry-run` prints the messages instead of sending them, though it still queries both sources. Its unit fails when Matrix refuses the bot or a message; that news waits for the next run.

- **Data breaches**, from [XposedOrNot](https://xposedornot.com)'s free API: those that exposed the address, with the year and what each exposed. The address itself goes to XposedOrNot, which offers no hash-prefix search for emails, and every message credits it, as its terms ask.
- **Accounts**: maigret searches the part before the `@` (without a `+tag`) on the 500 most visited sites, after a made-up name; a site that claims the made-up name is ignored until it has claimed none for 60 days.
- **News once.** Each breach and account is reported the first time it is seen, to the person it concerns. An account missing from one run is not reported lost; one unseen for 60 days is forgotten. The state lives in `${DATA_LOCATION}/maigret/watch`.
- **Unencrypted.** The message arrives in a direct room of its own, "Weekly check", because a script cannot write into the encrypted one; leaving it stops the messages. People without an email in LLDAP or a chat account are not checked.

### The model behind `assistant`

OpenClaw asks agentgateway's `/assistant/v1` route for a model called `assistant`; every other client gets the same chain as [`auto`](#one-name-for-every-client-auto) on `/v1`. Each provider behind the route names its own model, so changing the chain is an edit to that block of `config/agentgateway/config.yaml` and `docker compose up -d agentgateway`. It is a route rather than an `llm:` virtual model because a virtual model refuses to load when a model it names is missing, as `my-computer` may be, and because timeouts under `llm:` are the same for every provider.

| Priority | Model | Provider |
|----------|-------|----------|
| 1 | `my-computer` | [Your own computer](#a-model-on-your-own-computer), if added in the UI and switched on |
| 2 | `gemini-3.5-flash-lite` | Gemini's native provider, free tier, `GEMINI_API_KEY` |
| 3 | `gemini-3.1-flash-lite` | Same, with a separate quota |
| 4 | `openai/gpt-oss-120b` | OpenRouter, paid from the account's credit, `OPENROUTER_API_KEY` |

A 429 (quota) or 503 (overload) evicts a Gemini group for 10 minutes, and the route's `retry` replays the request on the next group, so the message that runs out a quota is still answered. The retry waits 100 ms for the eviction to take hold; without it a failed provider is tried twice, which `attempts: 6` still covers for the whole chain. The two Flash-Lite models accept each other's tool-call signatures and `gpt-oss-120b` accepts Gemini's; the reverse does not hold, so when Gemini takes over in the middle of a tool loop that started on OpenRouter or on your computer, that one message ends in an error.

A route in the file cannot reference a model stored by the UI, so the first group calls the gateway's own `/v1` and asks for `my-computer` by name. Any failure evicts it, an unknown model included, for a minute, then a minute longer each time it fails again, with no ceiling: only an answer from the computer or a gateway restart resets it, so after a weekend off the pause can exceed an hour. So while the computer is off, one message now and then waits two seconds before Gemini answers, and a computer switched back on is used once the current eviction ends, or at once after `docker compose restart agentgateway`. One that falls asleep within 90 seconds of answering can hold the next message for two minutes, the time allowed for loading a model; one that falls asleep while answering ends that message in an error after two minutes of silence. Choose a model with at least 64k of context, OpenClaw's window here: a prompt too long for it goes to Gemini, but not in the middle of a tool loop.

- **A turn is not the message**: OpenClaw's instructions, tool schemas and injected workspace files come to about 10k tokens before anyone says anything. A provider whose free tier caps tokens per minute below that answers the first request with `413 Request too large`, which OpenClaw reports as a context overflow.
- **Flash-Lite, not Flash**: one message costs five to seven requests (the tool loop), so the free tier's request quotas are the binding limit, and Flash-Lite's are the larger. See Google's [rate limits](https://ai.google.dev/gemini-api/docs/rate-limits).
- **The native `gemini` provider**, because Gemini 3 refuses the second step of a tool loop (`400 Function call is missing a thought_signature`) unless the signature it attached to the call comes back. The native provider carries it inside the tool-call id (`<id>__thought__<signature>`); Google's OpenAI-compatible endpoint loses it.
- **A provider plugin of our own**, `config/openclaw/plugins/agentgateway`, because OpenClaw otherwise rewrites the tool-call ids of an OpenAI-compatible provider no plugin owns to 40 letters and digits, cutting the signature off. Without the plugin in `plugins.allow` — or with a checkout owned by anyone but uid 1000 or root, which OpenClaw reports only as a "suspicious ownership" log line — every conversation that uses a tool ends in that 400.
- **A 64k context window** (`contextWindow: 65536`), far below Flash-Lite's: compaction keeps a session under three quarters of it, which bounds every request within the free tier's tokens-per-minute quota, the family room's shared session included. Smaller would compact every few turns, each compaction a request.

Whether Google may use free-tier prompts to improve its products depends on your region; check the Gemini API terms. OpenRouter is reached only while both Gemini groups are evicted; Zero Data Retention, in the OpenRouter account's privacy settings, restricts it and `/openrouter/v1` to providers that keep no prompt. The route sends the same `max_tokens: 8192` default as [`/openrouter/v1`](#cloud-providers-and-openrouter).

### Memory and knowledge in Forgejo

When Forgejo runs, `scripts/openclaw-sync.py` creates a local, restricted user `assistant` and two private repositories owned by the stack owner (`ADMIN_USER` if that account exists in Forgejo, otherwise the one Forgejo administrator; with none yet, sign in to Forgejo once), the bot being a write collaborator on both and on nothing else:

- **`assistant-memory`**: each person's workspace on its own branch, the family room's on `family`, committed and pushed directly; no branch accepts a force-push. Edits the owner makes on a branch are merged back at the next sync and win where both sides changed the same lines. `.household/` and `media/` stay out. The owner reads every branch: a person's memory is out of reach of the other members' assistants, not of the owner, and each assistant tells its person so when asked. Tell the household before enabling Forgejo.
- **`knowledge`**: the curated knowledge base. `main` takes pushes from the owner alone and needs one approval; a read-only checkout beside the workspaces is indexed by every agent's memory search. An agent proposes a change by writing under `knowledge-proposals/` in its workspace; the sync turns that into one pull request per person (an AGit push to `refs/for/main`, updated while open) and empties the folder once it is merged or closed.

**Quarantined memory becomes an issue.** OpenClaw stops injecting a `MEMORY.md` or `USER.md` an agent wrote after reading web or tool results ([memory provenance](https://docs.openclaw.ai/concepts/memory-provenance)). After a pass that moved any memory, and on the first pass of each hour, the sync runs that check (`openclaw doctor --lint --only core/doctor/memory-provenance`) and opens one issue in `assistant-memory` per such file. Committing any change to the file on its branch makes it the owner's again, and the next pass closes the issue. The bot's token carries `write:issue` for this.

The sync runs on the host every quarter hour (`openclaw-sync.timer`), and at once when Forgejo is enabled or disabled. The Forgejo token is mounted only into the throwaway container it starts, its git directories live outside the workspaces, and its git runs with hooks disabled, so nothing an agent writes is ever executed.

**The memory follows Forgejo.** It always lives in the `openclaw_state` volume, the only place the agents read it from and the copy Backrest snapshots; Forgejo holds a copy while it runs. `make enable forgejo` provisions the bot and repositories if missing and pushes what was written meanwhile; `make disable forgejo` syncs first, as does the start that removes Forgejo once it is out of `COMPOSE_PROFILES`, so the owner's edits are in the volume before it stops. Forgejo's data is kept while it is disabled: an edit that sync could not bring back, for instance when Forgejo was not answering, reaches the volume once it is enabled again.

### The Control UI

`https://openclaw.<HOST_NAME>` serves OpenClaw's own UI: every agent's sessions, a chat with any agent, the reminders, the logs and token usage. It shows everyone's conversations with the assistant and can act as any agent, so it is gated twice:

- **Traefik**: `lan@docker`, and `authelia@docker` with a rule admitting the `admin` group alone, with two factors.
- **The gateway**, in `trusted-proxy` mode, takes the username from the `Remote-User` header only from Traefik's static address on `openclaw_web` ([Networking](NETWORKING.md)), and only for members of LLDAP's `admin` group (`allowUsers`, read into `admins.json` at each start). Until the bootstrap has listed an admin, the gateway stays on loopback with the UI off: an empty `allowUsers` would admit anyone the proxy vouches for.

A browser that gets through pairs on its own (`deviceAutoApprove`) with upstream's default, non-admin scopes; each admin gets `operator.admin` for the session only (`identityScopes`), so a stolen Authelia session can enroll a device but not a lasting administrator. `docker exec pi-openclaw node openclaw.mjs devices list` shows the paired devices, and `… devices remove <deviceId>` drops one. A private window is a new device each time.

A change made there cannot be saved, the config being read-only: change `scripts/openclaw-pre-start.py` instead. The gateway listens on every interface, so members of `ai` and `assistant` reach its port too, but it believes identity headers from Traefik's address alone, and accepts its password (`OPENCLAW_GATEWAY_PASSWORD`, which the CLI inside the container uses) over loopback alone.

### Operating it

- **The bot account** is created through Tuwunel's shared-secret endpoint, with the password `OPENCLAW_MATRIX_PASSWORD` in `config/openclaw/openclaw.env`. If that file is lost, the account no longer accepts the newly generated password and the bootstrap stops, saying so. Take the file back from the [last snapshot](BACKUP.md#the-settings-twice), or reset the password from Tuwunel's admin room (`!admin users reset-password assistant`), put it in that variable, and `docker compose up -d openclaw` — an `env_file` is read at container creation.
- **A record that cannot be read stops its hook** rather than being replaced: `people.json`, `admins.json`, `family-room.json` and `morning-photos.json`, under `${DATA_LOCATION}/openclaw/`. The error names the file, and for the first three the stack does not start until it is dealt with. Repair it rather than delete it, or take it back from the last snapshot, in `openclaw-data` ([Backup](BACKUP.md#4-restore-the-files)). Only `people.json` and `admins.json` can be deleted safely, LLDAP has what they hold: without `family-room.json` the bot creates a second family room, and without `morning-photos.json` whoever stopped their morning photos gets them again. Write a damaged `family-room.json` again as `{"room_id": "<ROOM_ID>", "bot_demoted": true}`, with the ID from the `family` binding of `openclaw.json` beside it, which the hook leaves as it was.
- **Encryption**: the bootstrap creates a server-side room-key backup for the bot's device the first time, so a crypto store lost to an unclean shutdown is restorable with `openclaw matrix verify backup restore` rather than leaving every encrypted DM unreadable. `stop_grace_period: 2m` lets turns drain before the store is written.
- **Memory search is keyword-only** (`memory.search.provider: "none"`): unset means OpenAI embeddings, which the gateway cannot reach. OpenClaw does not rebuild an index whose scope changed, so the bootstrap records a digest of each agent's workspace and extra paths, the search settings and the image, and when it changes rebuilds the index with the gateway stopped (`openclaw memory status --index` refuses while it runs). If the rebuild fails, the assistant comes back on its old index, the bootstrap reports a failure and the next start retries.
- **Metrics**: while Prometheus runs, the `diagnostics-otel` plugin pushes turn, tool-call and failure counters — never a message — to Prometheus's OTLP receiver, for the AI dashboard ([Monitoring](MONITORING.md#what-is-scraped-and-why-nothing-needed-an-exporter)).
- **The CLI** runs inside the container: `docker exec pi-openclaw node openclaw.mjs channels status`, `… agents list`, `… matrix verify status`. Each call is a second Node process of about 400 MiB in the same cgroup; `mem_limit: 2560m` leaves room for one beside a turn's ~1.6 GiB peak.
- **Upgrades**: the bootstrap reinstalls the plugins when the image's version changes, with the gateway stopped, since two OpenClaw processes contend for the state database, then rebuilds the memory index. A stop during an upgrade's state migration waits up to 330 s, OpenClaw's own budget, and the install and rebuild retry for up to two minutes while the state is still locked.
- **`Agent exec isolation unavailable` at every start is expected**: OpenClaw caps the CPU and disk use of the commands its agents run through a cgroup systemd delegates to it, which a container does not have ([openclaw#215292](https://github.com/openclaw/openclaw/issues/215292)). `exec` is denied here, so there is no command to cap, and `mem_limit` bounds the whole container.
- **Going back a version**: a release can migrate the state to a schema the previous image refuses, and its bump merges without a warning. Rolling back then means pinning the old image and restoring `openclaw_state` from Backrest's last nightly snapshot ([Backup](BACKUP.md#taking-one-volume-back)); conversations and memory written since are lost. For a copy taken right before an upgrade, stop `openclaw` and copy the volume.

## How Open WebUI is wired

Most settings come from the variables of the `open-webui` service. They are *PersistentConfig*: Open WebUI stores each at a fresh instance's first start and follows its database from then on, so a later change is made in **Admin Settings**, and stays. `scripts/open-webui-bootstrap.sh`, a post-start hook, writes into that database what no variable can, and restarts open-webui only when it changed something. Each of its groups but the connections is seeded once, behind its own marker row in the `config` table, so anything changed afterwards stays changed.

| Setting | Set by | Value |
|---------|--------|-------|
| Connections | The hook, at every run, matched by URL: a rotated key has to reach an existing database | `http://agentgateway:4000/v1`, and `/openrouter/v1` as a separate connection with the `prefix_id` `openrouter`, both with Open WebUI's gateway key. A connection switched off in Admin Settings stays off; a deleted one comes back |
| Built-in tools | `DEFAULT_MODEL_METADATA` | Every category off but `web_search` (below) |
| Title, tag, follow-up and query generation | `ENABLE_*_GENERATION` | Off (below) |
| Speech | `AUDIO_TTS_*`, `AUDIO_STT_*` | [Piper](#text-to-speech-piper) and [Parakeet](#speech-to-text-parakeet) |
| Web search | `ENABLE_WEB_SEARCH`, `WEB_SEARCH_*`, `SEARXNG_*` | [SearXNG](#web-search-searxng) |
| Interface language | `DEFAULT_LOCALE`, the one read at every start | [`DEFAULT_LANGUAGE`](#language) |
| Status tool | `TOOL_SERVER_CONNECTIONS`, then the hook (`pi-pcloud.system_tools`) | Registers `system-tools`, then attaches it to `gemma-4-e2b-it` |
| Access | `DEFAULT_USER_ROLE`, `TOOL_SERVER_CONNECTIONS`, then the hook (`pi-pcloud.open_access`) | [Who may use it](#who-may-use-it) |
| Suggestions | The hook (`pi-pcloud.prompt_suggestions`) | [The new-chat tiles](#the-new-chat-suggestions) |

The steps that write the model's workspace row — the status tool, the suggestions — need an admin account to own the row, which exists only after the first SSO sign-in. On a fresh install they are skipped and applied by the next run; run `sh scripts/open-webui-bootstrap.sh` by hand after the first sign-in, or after a database restore.

**The connections carry no `model_ids` filter**: naming models there would be the hardcoded list the path route exists to avoid, so OpenRouter's whole catalogue arrives. Filter in **Admin Settings → Connections**. The path route uses Open WebUI's own key rather than the agent key, so revoking the latter does not 401 the chat. A model without a workspace row is shown to admins only: users see none of the OpenRouter catalogue until an admin grants a model in **Admin Settings → Models**.

**Every model shows as External**, the local one included: Open WebUI gives a model the type of its connection, and `/v1` serves cloud models too. The model's name says where a chat goes: `gemma-4-e2b-it` stays on the Pi, and [`local`](#what-must-stay-home-local) at home.

**Title, tag, follow-up and query generation** is off ([why](#why-the-defaults-look-aggressive)) through the `ENABLE_*_GENERATION` variables alone: on an existing database, the switches are in **Admin Settings → System Model**. Both system models there stay unset, so one switched back on uses the chat's own model. **Local System Model** would change nothing for the gateway's models, all typed External. **External System Model** applies to every one of them: the local model there would take OpenRouter's requests onto the Pi, and a cloud model would receive what is said to the local one.

**Built-in tools** are turned off in `DEFAULT_MODEL_METADATA`, which applies to every model without a workspace row of its own and so covers the path route's catalogue as it changes. Not through the master switch, which would take web search down with it: `capabilities.builtin_tools` stays `true`, upstream's default, and `builtinTools` turns off every category but `web_search`. A category left out is on, so CI compares that list with the image's code, and fails on a release that adds one. On an existing database, turn it off under **Builtin Tools** in **Admin Settings → Models**. Open WebUI reads none of the capability metadata providers publish, so `vision` does not switch itself on for models that have it.

### Who may use it

Authelia already decides who reaches `ai.<HOST_NAME>`, so Open WebUI's `pending` role would only park every SSO sign-in behind an approval screen: `DEFAULT_USER_ROLE=user`, and the hook releases accounts already parked. Two other things default to admin-only, and both get a wildcard public read (`('user', '*', 'read')`), the model from the hook and the tool server in `TOOL_SERVER_CONNECTIONS`:

- a model with a workspace row is shown only to its owner, the admin, or those granted access, which would leave everyone else an empty picker;
- a tool server without `access_grants` is private to admins, so a user would get an invented answer with no tool call.

Both stay visible and revocable in **Admin Settings** and **Workspace → Models**, and narrowing either by hand is never undone.

## Web search (SearXNG)

The chat composer's **Web Search** toggle queries `searxng`, the stack's own metasearch engine, also behind Homepage's search box and the family assistant ([Architecture](ARCHITECTURE.md)): only the query leaves, from the Pi rather than the browser, and there is no API key. It starts with the `open-webui` and `openclaw` profiles too.

- **The toggle needs the `web_search` built-in tool.** Open WebUI acts on it either by offering the model the `search_web` and `fetch_url` tools, or, only when the model's params carry `function_calling: legacy`, by running a RAG search itself. With native function calling, the default, and built-in tools off, the toggle silently searches nothing — hence `web_search` staying on. Gemma 4 E2B does call `search_web` when offered it, and the two schemas are injected only while the toggle is on.
- **`search.formats` must list `json`** in `config/searxng/settings.yml`: Open WebUI asks for `format=json`, and SearXNG otherwise answers 403 with an HTML page, which shows in the chat as an empty result.
- **`general.contact_url` must be set**: the wikipedia, wikidata and openstreetmap engines refuse to load without a contact for their User-Agent, logging only `can't register engine` at start. It holds the project's repository URL, the same on every install.
- **`server.limiter: false`**, upstream's default spelled out: the limiter protects public instances, and here could only throttle Open WebUI.

On the `open-webui` service: `ENABLE_WEB_SEARCH=true`, `WEB_SEARCH_ENGINE=searxng`, `SEARXNG_QUERY_URL=http://searxng:8080/search` (no `?q=` placeholder: the client builds its own query string), `SEARXNG_LANGUAGE=all` (SearXNG wants its own locale names, not a BCP 47 tag), `WEB_SEARCH_RESULT_COUNT=5` and `WEB_SEARCH_CONCURRENT_REQUESTS=2`. Each result is a page Open WebUI fetches, without a headless browser, and embeds locally on the cores the model uses, hence five results, two at a time; upstream's `0` means unlimited.

## Asking the assistant about the server

`system-tools` (built from `config/system-tools/`) is an OpenAPI tool server: Open WebUI hands its operation to the model as a function, so the model measures the machine instead of guessing. It is attached to `gemma-4-e2b-it` in the workspace; untick it under the model in **Workspace → Models** to turn it off. The family assistant reaches it through [its own plugin](#the-servers-status).

One operation, `get_system_status(topic)`:

| Topic | Answers with |
|-------|--------------|
| `overview` | One line each of uptime, CPU, RAM, `/`, containers |
| `anomalies` | Only the readings outside their threshold — or that none are |
| `disk` | Free space on `/`, `/mnt/usbdrive` and `/mnt/sdcard` |
| `cpu` | Usage overall and per core, load average, temperature, clock |
| `memory` | RAM, swap, the zswap absorption ratio and memory pressure |
| `uptime` | Uptime, boot time, host clock |
| `services` | Container count, and which ones are not running or not healthy |
| `restarts` | What restarted, how often, and with which exit code |
| `errors` | The last three log lines of up to three failing containers |
| `backups` | Last backup per plan, whether it worked, when the next one runs |
| `devices` | Tailnet devices, their owner, which are online, when the rest were last seen |

**`make doctor`** prints the `anomalies` topic from the same endpoint, so the terminal and the chat cannot disagree; it skips that block while `system-tools` is disabled. `/health/backups`, kept out of the OpenAPI schema, serves the backup verdict as JSON (`ok`, `stale`, `failed` or `unknown`) to Uptime Kuma's `backup freshness` monitor ([Monitoring](MONITORING.md#what-is-actually-checked)).

### Reporting versus judging

Every topic but `anomalies` hands the model a measurement and leaves the conclusion to it, which a 4B model gets wrong often enough to matter. `anomalies` decides in code and returns only what is off, or one line naming everything it checked. Its thresholds, at the top of `config/system-tools/app.py`:

| Reading | Abnormal when | Why |
|---------|---------------|-----|
| Disk | `DISK_PCT`: 85% used | What Beszel's alerts are created with, so the chat agrees with ntfy unless [an alert kept another value](MONITORING.md#beszel--the-hardware) |
| RAM | `MEMORY_PCT`: 90% used | Same |
| Temperature | `TEMP_C`: 70 °C, or `BESZEL_TEMP_ALERT_VALUE` | Same |
| Memory pressure | `PSI_MEM_FULL_PCT`: `full avg300` at 5% | Time every task lost stalled on memory; the finding names the worst containers |
| Swap, on a kernel without PSI | `SWAP_PCT` 50% **and** `RAM_PRESSURE_PCT` 80% | Fallback between `make install` and the reboot that enables PSI |
| Load | 5-minute average above the core count | Sustained saturation |
| Containers | Any not running or unhealthy | |
| Restarts | `RESTART_LOOP`: 3 within one run of the stack | `docker compose up` zeroes the counter |
| Backups | A failed last run, or a plan silent for 30 h (`BACKUP_MAX_AGE_HOURS`) | |

**Memory is judged on stall time, not fill levels.** Swap that is merely full is not a fault: a service that loads a model and goes idle — `parakeet`, `llama-cpp`, `immich-machine-learning` — has its cold pages evicted once and never faults them back, and the fill level cannot tell that from a machine fighting for RAM. PSI's `full avg300` measures time the machine actually lost ([Monitoring → Memory pressure](MONITORING.md#memory-pressure-psi)); `some` is unused, since it fires whenever one container reclaims within its own `mem_limit`. Swap and RAM come along in the finding as context, never as the trigger.

### Why one operation and not ten

Tool schemas go into every prompt, and at ~40 tok/s they are the latency budget. One operation with a topic enum costs about 170 tokens, which llama-server then caches for the conversation; each extra topic costs about 14, a second operation about 72. So a new capability becomes a topic. Replies are digested for the same reason, since each one is re-processed on every later turn: nothing returns raw command output.

### Topic selection is testable, so test it

What limits growth is whether a 4B model still picks the right topic. Test it with one prompt per topic, sent to `llama-server` with the schema attached, and check which topic each call names. Phrasing breaks it, not the number of topics:

- **The singular**: "is a container stopped?" makes the model ask which one instead of calling anything; "are all services running?" calls `services`.
- **Negation**: "since when is X no longer online?" gets no answer at all; stated positively, it calls `devices`.

Re-run the check when adding a topic or a suggestion tile. A vague "is everything okay?" routes to `overview` rather than `anomalies`, so the tile names anomalies outright.

### What it can reach

- **`/`, read-only at `/hostfs`**, because `statvfs` measures only a filesystem the process can see; `/proc` and `/sys` report the host anyway.
- **The Docker socket, mounted `:ro`**, which protects the socket's inode, not the API: anything holding it could create a container and get host root. What constrains this server is its code: it only issues `GET`s, no endpoint takes a command, a path or a pattern, and the model picks a topic from a closed list, so a prompt injection has nothing to steer. The container is `read_only`. Containers are filtered on `com.docker.compose.project` (`COMPOSE_PROJECT_NAME`, default `pi-web`), and `errors` reads only the log tail of those already found failing.
- **Backrest's operation log**, `${DATA_LOCATION}/backrest/data/oplog.sqlite`, opened read-only through a bind mount of its directory; a WAL that needs replaying shows as `backup log unreadable`.
- **Headscale's node API**, the only reason for `frontend`, with the key Homepage's widget holds (`config/homepage/secrets/headscale_api_key`), which `scripts/homepage-widgets-bootstrap.sh` renews on the first stack start within 30 days of its expiry: if it cannot, `devices` and the widget break together when the key expires. Past `DEVICE_LINES` (25), the offline devices are trimmed oldest first.

There is no `network` topic: routes and link speeds are static, and traffic is already graphed by Beszel and Homepage.

### Extending it

- **Another model, same capability**: add `server:pi-system` to its `toolIds` in **Workspace → Models**.
- **A new topic**: extend `TOPICS` and the `Topic` literal in `config/system-tools/app.py`, and sort it into `TOPICS`, `ADMIN_TOPICS` or `WITHHELD` in `config/openclaw/plugins/system-status/index.js`; `make openclaw-check` fails until you do.
- **Another drive**: add its mount point to `FILESYSTEMS` in `app.py`; one that is not mounted is skipped.

Then `docker compose up -d --build system-tools`.

## The new-chat suggestions

The hook replaces Open WebUI's general-knowledge suggestions with nine tiles that each map to a topic, in French when `DEFAULT_LANGUAGE` starts with `fr` and in English otherwise: free disk space, anomalies, general status, CPU temperature and load, uptime, who is online on the tailnet, last night's backup, recent restarts, and the errors of failing services. They go on the model (`suggestion_prompts`), which the frontend reads before the global `ui.prompt_suggestions`, because they assume the status tool attached to it.

Edit them in **Workspace → Models → gemma-4-e2b-it**, or in `suggestions_fr`/`suggestions_en` in `scripts/open-webui-bootstrap.sh`. A UI edit is never overwritten unless `SUGGESTIONS_VERSION` is bumped, which re-seeds once. Check new wording against the model first: [a prompt that reads well is not necessarily one it turns into a call](#topic-selection-is-testable-so-test-it).

## Language

One `.env` variable, `DEFAULT_LANGUAGE`, sets the language of everything in the stack that has to choose one, as a BCP 47 tag. It defaults to `en-US`.

| It drives | How |
|-----------|-----|
| Open WebUI's interface | `DEFAULT_LOCALE`, for users who have not picked a language themselves |
| Which Piper voice reads answers aloud | Matched against the voices baked into the image |
| The new-chat suggestion tiles | Written in that language by `scripts/open-webui-bootstrap.sh` |
| The assistant's [morning photos](#photos-from-a-year-ago) | The caption's words (French, else English) and the date, by `config/openclaw/plugins/immich` |
| Paperless-ngx's OCR | That language plus English, by `scripts/paperless-pre-start.py`; the image ships English, French, German, Italian and Spanish only, and anything else OCRs in English |

`fr-FR` and `en-US` are the tags with voices shipped. Any other still works: the interface has its own translations, and Piper picks the closest voice it has (`fr-BE` finds `fr_FR-siwis-medium`; `de-DE` warns in the log and reads in English until a German voice is added to `VOICES` in `config/piper/Dockerfile`). Changing it later is the variable and `make restart`: the interface and Piper read it at each start, and the tiles' marker carries the language, so they re-seed once. A voice picked in Admin Settings stays picked.

## Text-to-speech (Piper)

The read-aloud button and the [assistant's spoken answers](#voice-notes) go through `piper`, built from `config/piper/` on [OHF-Voice/piper1-gpl](https://github.com/OHF-Voice/piper1-gpl). Upstream publishes no image and its HTTP server speaks its own protocol, so `config/piper/openai_api.py` serves the OpenAI shape (`/v1/audio/speech`, `/v1/audio/voices`, `/v1/audio/models`), answering in WAV or, when asked for `opus`, in Ogg Opus via `opusenc`. About **five seconds of speech per second of CPU, ~215 MB resident**.

| Voice | |
|-------|---|
| `fr_FR-siwis-medium` | French, female — the default for French |
| `fr_FR-tom-medium` | French, male |
| `fr_FR-upmc-medium` | French, female, another timbre |
| `en_US-lessac-medium` | English, so English text is not read with a French phonemiser |

Clients ask for OpenAI's voice names, none of which exist here, so Piper answers in the voice matching [`DEFAULT_LANGUAGE`](#language), or the one `PIPER_DEFAULT_VOICE` names when set on the service. **Admin Settings → Audio** therefore shows Open WebUI's default name, `alloy`, not the voice that answers. Each user can pick another in **Settings → Audio**. To add voices, extend `VOICES` in `config/piper/Dockerfile` ([catalogue](https://huggingface.co/rhasspy/piper-voices)) and `docker compose up -d --build piper`. Setting the TTS engine to Web API in Admin Settings switches back to the browser's voices for good.

## Speech-to-text (Parakeet)

The microphone button and the assistant's [voice notes](#voice-notes) go through `parakeet`, built from `config/parakeet/`: NVIDIA's [Parakeet TDT 0.6B v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3), int8, run as ONNX via [onnx-asr](https://github.com/istupakov/onnx-asr) behind `config/parakeet/openai_api.py` (`POST /v1/audio/transcriptions`), since upstream publishes no image and onnx-asr has no server. The weights are baked into the image, so the container needs no network. The microphone is on for every role.

Parakeet has no language setting: trained on 25 European languages, it picks one acoustically, so switching the dictation language needs nothing. The facade ignores the `language` field Open WebUI sends.

### Why not Open WebUI's built-in whisper

It runs inside the `open-webui` container, where torch and the embedding model already hold ~640 MB of its `1536m` limit, so only whisper `base` fits, and `base` gets dictated French wrong. On read French speech, on the Pi's three AI cores:

| Engine | WER | Speed | Resident |
|--------|-----|-------|----------|
| faster-whisper `base` (Open WebUI's default) | 20.2% | 0.95× realtime | ~630 MB |
| faster-whisper `small` | 12.5% | 1.25× realtime | ~1.0 GB |
| faster-whisper `medium` | 4.9% | 3.99× realtime | ~2.7 GB |
| **Parakeet TDT v3, int8 (in use)** | **8.7%** | **0.17× realtime** | **~1.2 GB** |
| Parakeet TDT v3, fp32 | 4.5% | 0.30× realtime | ~2.3 GB |

Parakeet comes close to whisper `medium` at a fraction of the cost: a dictated sentence comes back in well under a second, punctuated. To go back to the built-in whisper, set the STT engine to Whisper (Local) in **Admin Settings → Audio**; nothing re-imposes Parakeet.

### More accuracy, at twice the memory

fp32 gives 4.5% WER, still about three times faster than realtime, at ~2.3 GB resident and a ~2.5 GB model in the image:

```bash
docker compose build --build-arg PARAKEET_QUANTIZATION= parakeet
```

Then set `PARAKEET_QUANTIZATION=` (empty) on the service in `compose/compose-ai.yaml`, so the weights loaded are the ones baked in, and raise `mem_limit` to `3584m`.

### Long recordings are chunked

Uploads are transcribed in 20-second windows (`PARAKEET_CHUNK_SECONDS`): on a long window the ONNX export stops transcribing part of the speech — at 60 s, about half the words go missing — and a single long pass also takes the container past 2 GB. Window boundaries move to the quietest nearby frame, because a window that opens mid-word can come back in the wrong language. Dictation fits in one window. Keep `PARAKEET_CHUNK_SECONDS` well under 60.
