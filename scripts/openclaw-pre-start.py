#!/usr/bin/env python3
"""Pre-start for OpenClaw, the family assistant: its env_file and its whole config.

OpenClaw reads one JSON config, mounted read-only (OPENCLAW_CONFIG_READONLY in
compose), so everything the gateway does is decided here and nothing a model
says can change it. The policy below is the security boundary of this service:
OpenClaw's sandbox needs a container-engine socket or an SSH target, so instead
the agent is given no tool that executes, browses or fetches a URL, and the
container no route out (compose.yaml, the `assistant` network). Its windows on
the web are web_search through the stack's SearXNG, which returns snippets, not
pages, and maigret_search, which sends a username to maigret's fixed list of
sites and returns site names and links. system_status reads the host through
system-tools, which takes a topic and nothing else, the Immich tools read
a person's own photos with an API key of theirs, the Paperless tools a
person's documents with their own token, and the Yuvomi tools the household's
lists, which everyone in it shares.

One agent per person. The upstream trust model treats everyone allowed to DM a
gateway as able to steer it, and a shared agent injects the same MEMORY.md into
every DM session - measured: one person's notes were in another's context. So
each member of the household gets an agent of its own, with its own workspace, bound to
that person's Matrix ID, and `ownership: explicit` makes anything unbound fail
closed rather than land on a default agent.

Plus one shared agent for the family room openclaw-bootstrap.py creates: what
is said there is shared by nature, so its workspace is the family's memory. It
answers only when mentioned, and only the household.

The people list is not read here: at pre-start LLDAP is not running yet. It is
cached in DATA_LOCATION/openclaw/people.json by scripts/openclaw-bootstrap.py,
which re-runs this and restarts the gateway when the list changes. Before the
first bootstrap the list is empty, and the bot answers nobody.

A pre-start hook (scripts/run-hooks.sh), after agentgateway-pre-start.sh, which
generates the key this hands over. Idempotent.
"""

import json
import secrets

from openclaw_lib import (
    ADMINS_FILE,
    ASSISTANT_BOT_LOCALPART,
    CONFIG_FILE,
    FAMILY_AGENT,
    FAMILY_NEXTCLOUD_ACCOUNT,
    FAMILY_ROOM_FILE,
    FAMILY_TASKS_URI,
    MATRIX_PASSWORD,
    OPENCLAW_ENV_FILE,
    OPENCLAW_STATE_DIR,
    PER_PERSON_DIRS,
    assistant_data_dir,
    assistant_people,
    hand_to_gateway,
)
from pilib import (
    die,
    fix_ownership,
    gateway_key,
    get_env_value,
    log,
    read_env_value_from_file,
    read_if_exists,
    read_json,
    safe_chmod,
    service_enabled,
    write_file_atomic,
)

# config/openclaw/plugins, and the Nextcloud app passwords, Immich API keys and
# Paperless and Yuvomi tokens openclaw-bootstrap.py, immich-server-bootstrap.py,
# paperless-bootstrap.py and yuvomi-bootstrap.py hand over, as
# compose/compose-ai.yaml mounts them.
HOUSEHOLD_PLUGINS = "/opt/household-plugins"
NEXTCLOUD_TOKENS = "/run/nextcloud-tokens"
IMMICH_KEYS = "/run/immich-keys"
PAPERLESS_TOKENS = "/run/paperless-tokens"
YUVOMI_TOKENS = "/run/yuvomi-tokens"
FAMILY_WORKSPACE = f"{OPENCLAW_STATE_DIR}/workspaces/{FAMILY_AGENT}"
# A message that starts with the bot's name wakes it, besides Element's
# mention pill: OpenClaw would otherwise derive a pattern from the agent's
# name and wake on the word anywhere in a sentence.
FAMILY_MENTION_PATTERNS = [r"^\s*@?assistant\b"]
# How long a thread keeps its conversation, and in the family room the
# assistant's attention, after its last message.
THREAD_IDLE_MINUTES = 7 * 24 * 60
FAMILY_ROOM_PROMPT = (
    "This is the family's shared room. Several family members write here, and each message says who "
    "sent it: answer that person, by name. Everything said here is seen by every member of the room. "
    "You receive the messages that mention you, and then all those of the thread your answer opened. In "
    "that thread nobody mentions you again: a message that answers your question, corrects you or adds "
    "something is for you, so act on it. Stay silent only when people there talk to each other. "
    "Your workspace is the family's shared memory. Keep lasting facts about the family - who is who, "
    "birthdays, preferences, decisions - in USER.md, not MEMORY.md: in this room USER.md is part of your "
    "context and MEMORY.md is not. Other notes go in memory/. Before answering about something said or "
    "decided earlier, search your memory. You never see anyone's private "
    "conversations with their own assistant, so never claim to know what someone said elsewhere. "
    "Keep replies short: this is a group chat."
)

# The CLI's credential inside the container: trusted-proxy mode refuses a
# gateway token and takes a password for callers that bypass the proxy.
GATEWAY_PASSWORD = "OPENCLAW_GATEWAY_PASSWORD"
LLM_KEY = "OPENCLAW_LLM_KEY"
# Traefik's static address on openclaw_web (compose.yaml), the only proxy whose
# identity headers the gateway believes.
TRAEFIK_IP = "172.30.16.250"


def secret_ref(name):
    return {"source": "env", "provider": "pi", "id": name}


def ensure_env_file():
    """The gateway password and the bot's Matrix password are minted once and kept;
    the LLM key is copied from agentgateway's on every run, so a rotation there
    reaches the assistant at the next `up -d` (env_file values are frozen at
    container creation)."""
    # First: it refuses a file whose passwords would read back as missing.
    current = read_if_exists(OPENCLAW_ENV_FILE)
    values = {
        GATEWAY_PASSWORD: read_env_value_from_file(OPENCLAW_ENV_FILE, GATEWAY_PASSWORD) or secrets.token_hex(32),
        MATRIX_PASSWORD: read_env_value_from_file(OPENCLAW_ENV_FILE, MATRIX_PASSWORD) or secrets.token_hex(32),
        LLM_KEY: gateway_key("openclaw"),
    }
    rendered = "".join(f"{name}={value}\n" for name, value in values.items())
    if rendered != current:
        OPENCLAW_ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
        write_file_atomic(OPENCLAW_ENV_FILE, rendered)
        log(f"Wrote {OPENCLAW_ENV_FILE.name}")
    safe_chmod(0o600, OPENCLAW_ENV_FILE)
    fix_ownership(OPENCLAW_ENV_FILE)


def read_admins(data_dir):
    """Who the Control UI admits: none before the bootstrap's first run."""
    path = data_dir / ADMINS_FILE
    admins = read_json(path, [])
    if not all(isinstance(uid, str) for uid in admins):
        die(f"{path} is not a list of uids")
    return admins


def agents_for(people, server_name, family_room):
    """One agent and one binding per person, plus the family room's. `id` is
    the LLDAP uid, which is also the Matrix localpart (tuwunel takes
    preferred_username); `agent` is the same name reduced to what an OpenClaw
    agent id accepts."""
    if not people:
        return {}, []
    # Each person's agent may search what the family agent remembers - read
    # only: outside its workspace, where the file tools cannot write. Never
    # the other way round: no DM reaches the family agent.
    family_paths = [f"{FAMILY_WORKSPACE}/{name}" for name in ("MEMORY.md", "USER.md", "memory")]
    family_memory = {"memory": {"search": {"extraPaths": family_paths}}} if family_room else {}
    entries = {
        person["agent"]: {
            "name": person.get("name") or person["id"],
            "workspace": f"{OPENCLAW_STATE_DIR}/workspaces/{person['agent']}",
            **family_memory,
        }
        for person in people
    }
    bindings = [
        {
            "type": "route",
            "agentId": person["agent"],
            "match": {"channel": "matrix", "peer": {"kind": "direct", "id": f"@{person['id']}:{server_name}"}},
        }
        for person in people
    ]
    if family_room:
        entries[FAMILY_AGENT] = {
            "name": "Family",
            "workspace": FAMILY_WORKSPACE,
            "groupChat": {"mentionPatterns": FAMILY_MENTION_PATTERNS},
        }
        bindings.append(
            {
                "type": "route",
                "agentId": FAMILY_AGENT,
                "match": {"channel": "matrix", "peer": {"kind": "channel", "id": family_room}},
            }
        )
    return entries, bindings


def matrix_id(person, server_name):
    return f"@{person['id']}:{server_name}"


def matrix_ids(people, server_name):
    return [matrix_id(person, server_name) for person in people]


def rooms_for(people, server_name, family_room):
    """The family room is the only room answered. Listing its people is what
    lets them run commands there (//new): with no list, anyone in the room
    could talk to the agent and nobody could reset it."""
    if not (family_room and people):
        return {"groupPolicy": "disabled"}
    return {
        "groupPolicy": "allowlist",
        "groups": {
            family_room: {
                "users": matrix_ids(people, server_name),
                # Every accepted message gets a reply: room-threads filters them.
                "requireMention": False,
                "systemPrompt": FAMILY_ROOM_PROMPT,
            }
        },
        # An answer opens a thread on the message it answers.
        "threadReplies": "always",
        # room-threads carries the messages before a mention: OpenClaw drops
        # from its own history those a plugin stopped.
        "historyLimit": 0,
    }


def room_threads_plugin(family_room):
    """Which family room messages get an answer: a mention, and what follows in
    the thread it opens until that thread has been quiet for a while."""
    return {
        "enabled": True,
        # Gives the model the messages that came before the mention.
        "hooks": {"allowConversationAccess": True},
        "config": {"room": family_room, "idleMinutes": THREAD_IDLE_MINUTES},
    }


def maigret_plugin(people):
    """maigret_search for every person's agent, not the family room's, whose
    replies the whole room reads."""
    return {
        "enabled": True,
        "config": {
            # By container name, on the internal `assistant` network.
            "maigretUrl": "http://maigret:5000",
            "agents": [person["agent"] for person in people],
        },
    }


def system_status_plugin(people, family_room):
    """system_status for everyone, the family room included; its diagnostic
    topics only for the admins' own agents (config/openclaw/plugins/system-status)."""
    agents = [person["agent"] for person in people] + ([FAMILY_AGENT] if family_room else [])
    return {
        "enabled": True,
        "config": {
            # By container name, on the internal `ai` network.
            "url": "http://system-tools:8000",
            "agents": agents,
            "adminAgents": [person["agent"] for person in people if person.get("admin")],
        },
    }


def nextcloud_plugin(people, timezone, family_room):
    """The files, calendars and contacts of every person's agent that has an app
    password, and the calendar tools alone for the family room's, on an account
    of its own. With Nextcloud off it lists nobody."""
    return {
        "enabled": True,
        "config": {
            # By container name, on the internal `assistant` network.
            "baseUrl": "http://nextcloud",
            "tokenDir": NEXTCLOUD_TOKENS,
            "timezone": timezone,
            "accounts": {person["agent"]: person["email"] for person in people if person.get("email")},
            "calendarAccounts": {FAMILY_AGENT: FAMILY_NEXTCLOUD_ACCOUNT} if people and family_room else {},
        },
    }


def immich_plugin(people, timezone, locale, host_name):
    """immich_search and immich_on_this_day for every person's agent that has an API key, and the
    hook that answers their morning job; never the family room's: the photos
    are one person's own. With Immich off it lists nobody, and stays loaded:
    the morning jobs outlive it, and its hook keeps them silent rather than
    handing their marker to the model."""
    return {
        "enabled": True,
        # The hook reads the morning job's message to recognise it.
        "hooks": {"allowConversationAccess": True},
        "config": {
            # By container name, on the internal `assistant` network.
            "baseUrl": "http://immich-server:2283",
            "keyDir": IMMICH_KEYS,
            "timezone": timezone,
            "locale": locale,
            # Where a person opens Immich, for the links the tools and the morning photos give.
            "webUrl": f"https://immich.{host_name}",
            "agents": [person["agent"] for person in people],
        },
    }


def paperless_plugin(people, host_name):
    """paperless_search and paperless_document for every person's agent that has
    a token, which carries their Paperless permissions; never the family room's,
    whose replies the whole room reads."""
    return {
        "enabled": True,
        "config": {
            # By container name, on the internal `assistant` network.
            "baseUrl": "http://paperless:8000",
            "tokenDir": PAPERLESS_TOKENS,
            # Where a person opens a document, for the links the tools give.
            "webUrl": f"https://docs.{host_name}",
            "agents": [person["agent"] for person in people],
        },
    }


def yuvomi_plugin(people, host_name, family_room):
    """The household's lists, for everyone's agent and the family room's: Yuvomi
    shares them with the whole household, so one token, of an account of the
    assistant's own, does for all."""
    return {
        "enabled": True,
        "config": {
            # By container name, on the internal `assistant` network.
            "baseUrl": "http://yuvomi:3000",
            "tokenFile": f"{YUVOMI_TOKENS}/{FAMILY_AGENT}",
            "webUrl": f"https://family.{host_name}",
            # Where Yuvomi's list of the family's tasks ends, whatever comes before.
            "taskList": f"/{FAMILY_NEXTCLOUD_ACCOUNT}/{FAMILY_TASKS_URI}/",
            "agents": [*(person["agent"] for person in people), *([FAMILY_AGENT] if people and family_room else [])],
        },
    }


def reminder_guard_plugin(people, server_name, timezone):
    """Who may be reminded from someone else's conversation, the name the
    reminder says it comes from, and the time zone a time without an offset
    is read in."""
    return {
        "enabled": True,
        "config": {
            "timezone": timezone,
            "people": [
                {
                    "agent": person["agent"],
                    "name": person.get("name") or person["id"],
                    "matrixId": matrix_id(person, server_name),
                }
                for person in people
            ],
        },
    }


def voice_notes():
    """Voice notes transcribed by the stack's Parakeet, on the `ai` network,
    before the agent and the room's mention check see them. A command rather
    than OpenClaw's openai provider, whose custom base URL needs an API-key
    auth profile stored in the state, outside this read-only config. No shell:
    each argument is passed as is, the attachment path quoted for curl's -F,
    which would otherwise split it on a comma or a semicolon."""
    return {
        "audio": {"enabled": True},
        "models": [
            {
                "type": "cli",
                "command": "curl",
                "args": [
                    "--silent",
                    "--show-error",
                    "--fail",
                    "--form",
                    'file=@"{{AttachmentPath}}"',
                    "--form",
                    "response_format=text",
                    "http://parakeet:8000/v1/audio/transcriptions",
                ],
                "capabilities": ["audio"],
                # Parakeet takes about 19 s for two minutes of speech on the Pi.
                "timeoutSeconds": 120,
            }
        ],
    }


def voice_replies():
    """A voice note's reply is spoken as well as written, by the stack's Piper
    on the `ai` network. Opus, because the Matrix plugin sends Ogg Opus as a
    voice message, and WAV - Piper's own format - as a file."""
    return {
        "auto": "inbound",
        "provider": "openai",
        # Piper ignores the key, which OpenClaw requires.
        "providers": {"openai": {"baseUrl": "http://piper:8000/v1", "apiKey": "piper", "responseFormat": "opus"}},
        # Piper took 22 s on an idle Pi for 1,500 characters, the length above
        # which OpenClaw summarizes the reply first: the 30 s default leaves a
        # busy Pi no margin.
        "timeoutMs": 90000,
        # Piper picks the voice from DEFAULT_LANGUAGE: no [[tts:...]] syntax in
        # the prompt, nor in a reply.
        "modelOverrides": {"enabled": False},
    }


def tts_prefs_path(agent_id):
    """`//tts on|off` writes this file. Shared by default, so one person's
    `//tts on` would speak every reply of every agent; each agent gets its
    own, and the family room's agent the room's."""
    return f"{OPENCLAW_STATE_DIR}/settings/tts-{agent_id}.json"


def metrics_export():
    """Pushed to Prometheus's OTLP receiver rather than scraped: the gateway's
    own Prometheus endpoint answers only a holder of the gateway password. Metrics
    only: no trace backend runs, and the logs are journald's."""
    return {
        "otel": {
            "enabled": True,
            "metricsEndpoint": "http://prometheus:9090/api/v1/otlp/v1/metrics",
            "traces": False,
        }
    }


def gateway(admins, host_name):
    """The Control UI at openclaw.<host>, for LLDAP's admin group: Authelia
    signs them in with two factors and Traefik hands their uid over in
    Remote-User. Until the bootstrap has listed an admin the gateway stays on
    loopback: an empty allowUsers admits anyone the proxy vouches for, and in
    plain password mode the password is good from any address."""
    password = secret_ref(GATEWAY_PASSWORD)
    if not admins:
        return {
            "mode": "local",
            "bind": "loopback",
            "auth": {"mode": "password", "password": password},
            "controlUi": {"enabled": False},
            "terminal": {"enabled": False},
        }
    return {
        "mode": "local",
        # Traefik comes in over openclaw_web, the CLI over loopback. The members
        # of ai and assistant reach the port too, but identity headers count
        # from Traefik's address alone and the password over loopback alone.
        "bind": "lan",
        "publicOrigin": f"https://openclaw.{host_name}",
        "trustedProxies": [TRAEFIK_IP],
        "auth": {
            "mode": "trusted-proxy",
            "password": password,
            # Admin for the session only: the devices paired below keep
            # upstream's non-admin scopes, so a stolen session cookie cannot
            # enroll a lasting administrator.
            "identityScopes": {uid: ["operator.admin"] for uid in admins},
            "trustedProxy": {
                "userHeader": "remote-user",
                "allowUsers": list(admins),
                # Past Authelia's admin rule and two factors, a browser pairs
                # without a manual `devices approve`.
                "deviceAutoApprove": {"enabled": True},
            },
        },
        "terminal": {"enabled": False},
    }


def render_config(
    people,
    host_name,
    timezone,
    family_room,
    admins=(),
    maigret=False,
    parakeet=False,
    piper=False,
    system_tools=False,
    immich=False,
    paperless=False,
    yuvomi=False,
    prometheus=False,
    nextcloud=False,
    locale="en-US",
):
    server_name = f"chat.{host_name}"
    room_threads = room_threads_plugin(family_room) if people and family_room else None
    household_plugins = [
        "nextcloud",
        "agentgateway",
        "reminder-guard",
        *(["room-threads"] if room_threads else []),
        *(["maigret"] if maigret else []),
        *(["system-status"] if system_tools else []),
        "immich",
        *(["paperless"] if paperless else []),
        *(["yuvomi"] if yuvomi else []),
    ]
    entries, bindings = agents_for(people, server_name, family_room)
    if piper:
        for agent_id, entry in entries.items():
            entry["tts"] = {"prefsPath": tts_prefs_path(agent_id)}
    agents = {
        "defaults": {
            "model": {"primary": "agentgateway/assistant"},
            "sandbox": {"mode": "off"},
            "userTimezone": timezone,
        },
    }
    if entries:
        agents["entries"] = entries
        agents["ownership"] = "explicit"

    return {
        # Without this marker OpenClaw takes the skill-workshop entry below for
        # policy written while Skill Workshop was built into core and ignores
        # it, so background learning runs. Nothing reports that: the gateway
        # starts, and only `doctor --fix` would drop the entry.
        "meta": {"migrations": {"skillWorkshopPlugin": True}},
        "gateway": gateway(admins, host_name),
        "update": {"checkOnStart": False},
        **({"diagnostics": metrics_export()} if prometheus else {}),
        # An explicit allowlist: the provider resolves these three and no other
        # variable of the container's environment.
        "secrets": {"providers": {"pi": {"source": "env", "allowlist": [GATEWAY_PASSWORD, MATRIX_PASSWORD, LLM_KEY]}}},
        "models": {
            "mode": "replace",
            "catalogRefresh": {"enabled": False},
            "providers": {
                "agentgateway": {
                    # A route of its own (config/agentgateway/config.yaml): the
                    # model behind `assistant` is chosen there, not here.
                    "baseUrl": "http://agentgateway:4000/assistant/v1",
                    "api": "openai-completions",
                    "apiKey": secret_ref(LLM_KEY),
                    "timeoutSeconds": 300,
                    "models": [
                        {
                            "id": "assistant",
                            "name": "assistant",
                            # Photos and scanned pages go to Gemini as images
                            # (agentgateway translates OpenAI's image_url,
                            # measured); about 1,100 input tokens each.
                            "input": ["text", "image"],
                            "reasoning": False,
                            # Compaction keeps a session under 3/4 of this
                            # (OpenClaw caps its reserve at 25%), which bounds
                            # every request: five at 48k fit Flash-Lite's 250k
                            # tokens a minute. Smaller, and a session measured
                            # at 22k after a few searches would compact - a
                            # request each time - every few turns.
                            "contextWindow": 65536,
                            "maxTokens": 8192,
                        }
                    ],
                }
            },
        },
        "agents": agents,
        **({"bindings": bindings} if bindings else {}),
        # After a quiet hour the next message is nearly always a new subject, and a
        # long-lived session resends its history with every request.
        "session": {
            "dmScope": "per-channel-peer",
            "reset": {"mode": "idle", "idleMinutes": 60},
            # A thread is one subject, picked up again the next day.
            "resetByType": {"thread": {"mode": "idle", "idleMinutes": THREAD_IDLE_MINUTES}},
        },
        "hooks": {
            "internal": {
                "entries": {
                    # Injects the household rules into every agent's prompt. The
                    # hook only reads inside a workspace, so openclaw-bootstrap.py
                    # puts a read-only copy of config/openclaw/household/AGENTS.md
                    # at this path in each one.
                    "bootstrap-extra-files": {"enabled": True, "paths": [".household/AGENTS.md"]},
                    # On //new or an idle reset, the last exchanges of the
                    # conversation it ends go to a dated note in memory/, so
                    # starting over loses nothing memory_search cannot find again.
                    "session-memory": {"enabled": True},
                },
            }
        },
        "memory": {
            "search": {
                # Keyword search, deliberately: the gateway has no route to an
                # embeddings API, and unset means OpenAI - unreachable, so the
                # index stalls on a provider mismatch and stops taking new notes
                # (measured: the family memory never reached a private agent).
                "provider": "none",
                # Recall across conversations is exactly the cross-person leak
                # the per-person agents exist to prevent.
                "rememberAcrossConversations": False,
                # The curated knowledge base, checked out read-only by
                # scripts/openclaw-sync.py. Outside every workspace, so the
                # file tools (workspaceOnly) cannot write it.
                "extraPaths": [f"{OPENCLAW_STATE_DIR}/knowledge"],
            }
        },
        "skills": {
            # No bundled skill: they mostly drive tools this agent does not
            # have, and each one listed costs prompt tokens.
            "allowBundled": [],
            # config/openclaw/skills, as compose mounts it. A skill of the same
            # name that an agent writes into its workspace or saves with
            # skill_workshop takes precedence over these, so they teach
            # procedures and hold no rule: rules go in
            # config/openclaw/household/AGENTS.md.
            "load": {"extraDirs": ["/opt/household-skills"]},
        },
        # Inbound photos and documents are pruned after a week, so the family's
        # papers do not pile up in the state volume - and in every Backrest
        # snapshot of it. This covers OpenClaw's own copy only; the one it puts
        # in the agent's workspace is pruned by scripts/openclaw-sync.py.
        "attachments": {"ttlHours": 168},
        **({"tts": voice_replies()} if piper else {}),
        # Reminders a person asks for, and no other background work: no
        # dreaming (plugins), no heartbeat - an automation job only an
        # interactive setup provisions, which never runs here - and no
        # triggers, which run scripts, watch streams and admit events.
        # config/openclaw/plugins/reminder-guard keeps each job in the
        # conversation that created it, or a family member's DM.
        "cron": {"enabled": True, "triggers": {"enabled": False}},
        # OpenClaw lets only command owners use `automations`, whatever the tool
        # policy says, so everyone the bot answers is one. That also lets each
        # agent manage the others' reminders; restart: false keeps /restart and
        # /update out of the chat, and the other owner commands are off by
        # default.
        "commands": {
            "restart": False,
            "ownerAllowFrom": [f"matrix:{owner}" for owner in matrix_ids(people, server_name)],
        },
        "browser": {"enabled": False},
        "tools": {
            # The groups that execute, browse or fetch, and the tools that
            # reconfigure. What is left is the workspace files, memory,
            # web_search, reminders and the reply itself. Not group:web whole:
            # web_fetch reads any URL - a page of untrusted text, and a request
            # that can carry private data out in its query string - where
            # web_search returns titles and snippets from SearXNG, wrapped as
            # untrusted by OpenClaw's core.
            "deny": [
                "group:runtime",
                "group:ui",
                "group:nodes",
                # group:automation but `automations`, the reminders: a group
                # deny would win over any allow.
                "gateway",
                "plugins",
                "openclaw",
                "web_fetch",
                "x_search",
                "sessions_spawn",
                # A visible sessions_spawn under another name, agentId included.
                "sessions_create",
                "sessions_send",
                # Tools that do nothing here but cost prompt tokens: conversation
                # addresses are scoped to this agent's own DM, spawning is denied
                # above so there are no subagents to wait on, and presence needs
                # Gateway operator access. agents_list would name the other
                # family members' accounts, which this agent has no use for.
                "conversations_list",
                "conversations_send",
                "conversations_turn",
                "subagents",
                "agents_wait",
                "sessions_yield",
                "presence",
                "agents_list",
                "session_project",
                # Spoken replies follow tts.auto alone (voice_replies); the
                # model took this tool for transcription when sent a voice note.
                "tts",
                # Registered once the model takes images. Both fetch any http(s)
                # URL they are given, and both declare `exclusiveMinimum`, which
                # Gemini refuses with a 400 on every request. A photo or PDF
                # sent in the conversation is still read without them.
                "view_image",
                "pdf",
                # Not offered as things stand, for want of a provider, a GitHub
                # identity or a client that asks: denied so that no release
                # turns one on. tests/openclaw-config-contract.py fails on a
                # tool neither denied here nor accepted there.
                "group:github",
                "suggest_task",
                "dismiss_task",
                "decision_evaluate",
                "skill_library",
                "image_generate",
                "music_generate",
                "video_generate",
            ],
            # "auto" when unset: a model its provider catalog flags would run
            # the tools from JavaScript in node:vm, which is no isolation.
            "codeMode": False,
            "web": {"search": {"provider": "searxng"}},
            **({"media": voice_notes()} if parakeet else {}),
            # Both default to true: an instruction planted in a search result
            # could otherwise have one person's agent post into another family
            # member's conversation. Replies stay in the conversation they
            # answer.
            "message": {"crossContext": {"allowWithinProvider": False, "allowAcrossProviders": False}},
            "fs": {"workspaceOnly": True},
            "exec": {"mode": "deny"},
            "elevated": {"enabled": False},
            "sessions": {"visibility": "agent"},
            "agentToAgent": {"enabled": False},
        },
        "plugins": {
            # Fifteen bundled plugins load otherwise. searxng is not in the
            # image: scripts/openclaw-bootstrap.py installs it, as it does matrix.
            # document-extract is what reads a PDF, sent in a chat or through
            # the pdf tool: the extractor lookup is filtered by this list, so
            # without it a PDF reaches the model as an unreadable attachment.
            # skill-workshop provides skill_workshop, which keeps a procedure
            # the person teaches as a skill.
            # agentgateway is this stack's own
            # (config/openclaw/plugins/agentgateway): without it OpenClaw cuts
            # the Gemini thought signature out of every tool-call id, and every
            # tool loop fails on its second request. reminder-guard, ours as
            # well, keeps every reminder in its conversation or a family
            # member's DM. maigret, system-status, paperless and yuvomi, this
            # stack's own too, only while their services run; nextcloud and
            # immich always, but for nobody while their service is off.
            # openai, bundled, holds the speech provider voice_replies() points
            # at Piper. The `tts` block enables it even when unlisted.
            # diagnostics-otel, in the image too, while Prometheus runs to
            # receive what it exports.
            "allow": [
                "matrix",
                "memory-core",
                "searxng",
                "document-extract",
                "skill-workshop",
                *(["openai"] if piper else []),
                *household_plugins,
                *(["diagnostics-otel"] if prometheus else []),
            ],
            "load": {"paths": [f"{HOUSEHOLD_PLUGINS}/{name}" for name in household_plugins]},
            "entries": {
                **({"maigret": maigret_plugin(people)} if maigret else {}),
                **({"system-status": system_status_plugin(people, family_room)} if system_tools else {}),
                "immich": immich_plugin(people if immich else [], timezone, locale, host_name),
                **({"paperless": paperless_plugin(people, host_name)} if paperless else {}),
                **({"yuvomi": yuvomi_plugin(people, host_name, family_room)} if yuvomi else {}),
                "nextcloud": nextcloud_plugin(people if nextcloud else [], timezone, family_room),
                "agentgateway": {"enabled": True},
                "reminder-guard": reminder_guard_plugin(people, server_name, timezone),
                **({"room-threads": room_threads} if room_threads else {}),
                "matrix": {"enabled": True},
                "memory-core": {"config": {"dreaming": {"enabled": False}}},
                # Skills are saved when asked, never by a background review of
                # the conversation.
                "skill-workshop": {"config": {"autonomous": {"mode": "off"}}},
                # By container name on the internal `ai` network: SearXNG makes
                # the outbound requests, the gateway still has no route out.
                "searxng": {"enabled": True, "config": {"webSearch": {"baseUrl": "http://searxng:8080"}}},
                **({"diagnostics-otel": {"enabled": True}} if prometheus else {}),
            },
        },
        "channels": {
            "matrix": {
                "enabled": True,
                # By container name on the internal `assistant` network; the
                # plugin refuses a private address unless told otherwise.
                "homeserver": "http://tuwunel:8008",
                "network": {"dangerouslyAllowPrivateNetwork": True},
                "userId": f"@{ASSISTANT_BOT_LOCALPART}:{server_name}",
                "password": secret_ref(MATRIX_PASSWORD),
                "deviceName": "Assistant",
                "encryption": True,
                # Every invite, because a DM cannot be told from a room at
                # invite time and autoJoinAllowlist takes room IDs only; the
                # policies below then drop whatever is not an allowed DM or
                # the family room.
                "autoJoin": "always",
                "joinIntro": False,
                # Both default to on: the bot's name and avatar are the whole
                # family's, and only the bootstrap verifies its device.
                "actions": {"profile": False, "verification": False},
                **rooms_for(people, server_name, family_room),
                "dm": {
                    "policy": "allowlist",
                    "allowFrom": matrix_ids(people, server_name),
                    # Answered in the conversation itself, unlike the room.
                    "threadReplies": "inbound",
                },
            }
        },
    }


def main():
    host_name = get_env_value("HOST_NAME") or "pi.lan"
    timezone = get_env_value("TIMEZONE") or "Europe/Paris"
    data_dir = assistant_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)

    ensure_env_file()

    people = assistant_people()
    config_file = data_dir / CONFIG_FILE
    family_room = read_json(data_dir / FAMILY_ROOM_FILE, {}).get("room_id", "")
    config = render_config(
        people,
        host_name,
        timezone,
        family_room,
        admins=read_admins(data_dir),
        maigret=service_enabled("maigret"),
        parakeet=service_enabled("parakeet"),
        piper=service_enabled("piper"),
        system_tools=service_enabled("system-tools"),
        immich=service_enabled("immich-server"),
        paperless=service_enabled("paperless"),
        yuvomi=service_enabled("yuvomi"),
        prometheus=service_enabled("prometheus"),
        nextcloud=service_enabled("nextcloud"),
        locale=get_env_value("DEFAULT_LANGUAGE") or "en-US",
    )
    rendered = json.dumps(config, indent=2) + "\n"
    try:
        unchanged = config_file.read_text(encoding="utf-8") == rendered
    except OSError:
        unchanged = False
    if not unchanged:
        write_file_atomic(config_file, rendered)
        log(f"Rendered OpenClaw's config for {len(people)} people")
    safe_chmod(0o644, config_file)
    # The whole directory, not only the file: the bootstrap writes its markers
    # and the people list here, and a root-run boot would otherwise leave it
    # root-owned for the next non-root run.
    fix_ownership(data_dir)
    for name in PER_PERSON_DIRS:
        ensure_plugin_dir(data_dir, name)


def ensure_plugin_dir(data_dir, name):
    """Created before compose mounts it - Docker would create a missing source
    as root - and handed to the container's uid after fix_ownership, which
    gives everything here to the project's owner."""
    token_dir = data_dir / "secrets" / name
    token_dir.mkdir(parents=True, exist_ok=True)
    safe_chmod(0o700, token_dir.parent)
    safe_chmod(0o700, token_dir)
    try:
        tokens = list(token_dir.iterdir())
    except PermissionError:
        # Already handed to the container's uid by an earlier root run.
        return
    for path in [token_dir, *tokens]:
        if not hand_to_gateway(path, str(path)):
            return


if __name__ == "__main__":
    main()
