---
name: add-service
description: Vet a candidate upstream project (still maintained, arm64, resource footprint, open-source alternatives) and add it to the pi-pcloud docker compose stack, wiring the standard integrations (Traefik, Authelia OIDC, Postgres, Redis, ntfy, Uptime Kuma, Backrest, Homepage, systemd bootstrap). Use whenever a new container is added to compose/, when wiring one of these integrations (Authelia OIDC, for instance) into an existing service, or when auditing an existing service for missing integrations.
---

# Adding a service to the stack

Step 0 comes first and is never skipped. After it, copy the closest existing
service in `compose/` as a template, then work through every integration below
and skip only the ones that genuinely do not apply. Say explicitly which ones you
skipped and why.

## 0. Vet the candidate first

Before writing a line of compose, answer these five, with evidence, in your
response. A "no" is a reason to stop and come back to the user, not something to
work around quietly.

**Is the project alive?** Read the upstream repo, not the Docker Hub page: date
of the latest release, commits over the last six months, whether issues get
answered. Red flags are an archived or read-only repo, no tagged release in over
a year (which also means step 1 has no stable tag to pin), a lone maintainer with
no merged outside contributions, and an open unpatched advisory. Check the
licence in the same pass — source-available (BUSL, SSPL, Elastic) is not open
source and can be relicensed out from under a self-hoster.

**Does it run on arm64?** `docker buildx imagetools inspect <image>:<tag>` must
list `linux/arm64`. Necessary, not sufficient: multi-arch images regularly ship
x86-64 helpers inside — Kapowarr's bundled `rar`, the browsers a scraper drives.
If the service shells out to a bundled binary, downloads a platform-specific
plugin at runtime, or wants a GPU, verify that path specifically. Never paper
over a gap with `platform: linux/amd64`; qemu emulation on this Pi is slow enough
to be useless.

**What does it cost to run?** The host is a 16 GB Pi 5 already running ~46
containers with ~9 GB in use, so a newcomer competes for what is left. Start the
image once and read `docker stats` at idle and under one realistic action, then
set `mem_limit` from that with headroom — most services here live in 128m–512m.
Anything above ~1 GB idle, or that keeps a core busy on a background job, needs a
stated reason it is worth the slot. Things to spot before measuring: a JVM or
Electron runtime, a bundled Elasticsearch/Mongo/Chromium, its own Postgres or
Redis where steps 4 and 5 would share ours, and a model download on first boot.

**Is an open-source competitor a better fit?** Name at least one and say why this
one wins, on the axes that decide it here: arm64 support, idle footprint, OIDC
(no SSO means one more password — see step 3), reuse of the shared Postgres and
Redis, and whether it duplicates something the stack already runs. Favour a
project the stack already depends on over a new one. If the alternative wins,
propose it instead of implementing this one.

**What will it cost to integrate and keep upgraded?** Read its configuration
reference, not its feature list. A service configured through environment
variables or a config file, with native OIDC and a documented API for whatever a
bootstrap must set, costs little beyond its compose entry. One whose settings
live only in its web UI or its database needs a bootstrap on private endpoints
and a contract test, re-checked on every bump (AGENTS.md, "Depend only on what
upstream supports"). Count that against it, as well as a release history that
changes configuration without a changelog entry.

Put the verdict in the PR body. It is what gets re-read the day the service is
replaced, and it is the only place these trade-offs are recorded.

## 1. Compose basics

- if the service builds from a Dockerfile rather than pulling an image, add its
  directory to the `docker` update in `.github/dependabot.yml`. Nothing else
  reminds you, and without it the base image is never bumped;
  `tests/compose-invariants.py` fails the build until you do.
- put it in the `compose/compose-<domain>.yaml` it belongs to — `core`, `identity`,
  `network`, `cloud`, `media`, `knowledge`, `ai`, `monitoring`. The root
  `compose.yaml` declares no service; it holds `include:`, the networks, the
  volumes and the canonical `x-` tier anchors, and a new *network* or *volume*
  goes there, not in the domain file. A new domain file needs an `include:`
  entry carrying both `project_directory: .` and `env_file: /dev/null`, and the
  `compose-` prefix is mandatory: Dependabot's fetcher never opens a basename
  without it, so a `core.yaml` silently stops every image-bump PR.

- `<<: *service-defaults` (journald logging, `restart: unless-stopped`, `no-new-privileges`)
- pinned image tag — look up the newest **stable** release upstream before writing it
  (`docker buildx imagetools inspect <image>:latest`, the registry's tag list, or the
  project's GitHub releases page); never `latest`, never a tag guessed from another
  service. Skip rc/beta/nightly tags unless the feature we need only exists there, and
  say so if you do. Add a digest for anything security-sensitive.
- `container_name: pi-<service>`
- usage statistics and update checks off, if the service has any: read its
  configuration reference, since both are often on by default
- anything the service reads from the host goes in `config/<service>/`, and any
  script of its own is `scripts/<service>-*.sh` or `.py` — that naming is what tells
  `make update` to recreate this container alone instead of the whole stack
  (step 10)
- `expose`, not `ports` — everything reaches the LAN through Traefik
- healthcheck built on an `x-healthcheck-*` anchor, keeping its start window;
  check which tools the image actually ships first (curl/wget/bash/nc/python3
  vary widely, and `CMD-SHELL` runs `/bin/sh`, so `/dev/tcp` needs
  `["CMD", "bash", "-c", ...]`)
- `mem_limit` from the step 0 measurement, `cpu_shares: *cpu-prio-<tier>` and
  `oom_score_adj: *oom-score-<tier>`; never a `deploy:` block, which compose
  ignores outside swarm
- state under `${DATA_LOCATION:-./data}/<service>`. No hook creates it:
  `scripts/bind-sources.py` creates every missing bind source before the start,
  owned by the `user:` (else `PUID`/`PGID`) the services writing into it
  declare, else by the project owner. A file a hook renders is bound as
  `- <<: *generated-file` with `source:` and `target:`, so `up` refuses to
  start without it rather than mounting a directory there; the BIND check of
  `tests/compose-invariants.py` fails on an untracked bind that looks like one
  (under `config/`, a `/run/secrets/` target, an extension). A directory that
  only looks like a file goes in its `BIND_DIRECTORIES`, with the reason
- `depends_on` with `condition: service_healthy` only against services that
  really do declare a healthcheck

## 2. Traefik

Pick `<sub>` by who calls it: a service the household uses gets a **function**
name (`ai`, `vault`, `audiobooks`, `uptime`), an admin-only or infrastructure one
gets the **product** name (`traefik`, `backrest`, `lldap`, `beszel`). Single label
only - the certificate is `*.${HOST_NAME}`, so `a.b.${HOST_NAME}` needs its own
SANs entry. **`chat.` is reserved** for a future human-to-human messaging service;
do not spend it on anything else (see docs/AI.md).

Join `frontend` and add:

```yaml
- "traefik.enable=true"
- "traefik.docker.network=frontend"
- "traefik.http.routers.<svc>.rule=Host(`<sub>.${HOST_NAME:-pi.lan}`)"
- "traefik.http.routers.<svc>.entrypoints=websecure"
- "traefik.http.routers.<svc>.middlewares=lan@docker,authelia@docker"
- "traefik.http.routers.<svc>.tls=true"
- "traefik.http.services.<svc>.loadbalancer.server.port=<port>"
```

Behind `authelia@docker`, add the host to a rule of `access_control` in
`config/authelia/configuration.yml.template`: the one of the `household` group, or
the one of `admin` for an admin tool. No rule means a bare 403.

Services with their own account system (Immich, Paperless-ngx) use `lan@docker` alone —
do not stack forward-auth on top.

Opening a service without the VPN is the maintainer's decision, for one that works
whole in a browser. Copy Kavita: `authelia@docker` in place of `lan@docker`, a
`bypass` rule for the `inside` network, then a rule for its `app-` group alone, a
policy of its own for its OIDC client, and `without_vpn` in `config/hub/services.json`.

`tls=true` is not optional: `websecure` sets `http.tls.certresolver=cloudflare`,
which Traefik applies only to routers declaring no TLS config of their own. Omit
the label and the router inherits the resolver and orders a certificate for its
own domain instead of being served from the stack's wildcard.
`tests/compose-invariants.py` fails the build if a public router has no `tls`.

## 3. OIDC (Authelia)

If the service speaks OIDC, wire it; if it does not, `authelia@docker` forward-auth
(step 2) is its access control. Authelia's `data/authelia-config/configuration.yml`
is rendered from `config/authelia/configuration.yml.template` by
`scripts/authelia-pre-start.sh` on every start: edit the template, never the
render, and never build a custom image for it.

1. Declare the client in the template by copying an existing stanza: `__HOST_NAME__`,
   `{{ secret "/config/secrets/oidc_<id>_secret_hash" }}` and the service's real
   redirect URI. Its `authorization_policy` is `household`, or `admin_only` for an
   admin tool, which then joins `ADMIN_CLIENTS` in `tests/authelia-contract.py`
   (`ADMIN_HOSTS` behind forward-auth). Never `one_factor` or `two_factor`: they
   let in every account, and `tests/compose-invariants.py` refuses them.
2. `scripts/authelia-pre-start.sh` reads that `client_secret` line and mints the
   plaintext secret and its PBKDF2 hash. If a non-root uid in the container reads
   the plaintext (Grafana's `$__file{}`), add the id to `WORLD_READABLE_CLIENTS`
   there. Add the client to `docs/SECURITY.md`'s client table too: `make lint`
   fails until you do.
3. Mount `${DATA_LOCATION:-./data}/authelia-config/secrets/oidc_<id>_secret.txt`
   read-only at `/run/secrets/oidc_<id>_secret` and hand it over in the first way
   the service supports:
   - a setting that reads a file (`*_FILE`, `*_PATH`, Grafana's `$__file{}`);
   - an environment variable, exported from that file by a one-line `entrypoint:`
     that `exec`s the image's own start command;
   - its API, then its config file (`docker exec` + `jq`), its database last, from
     `scripts/<service>-oidc-bootstrap.sh` (or `.py`) built on lib.sh
     `ensure_authelia_oidc_materials`, `get_oidc_secret`, `wait_for_container` and
     `wait_for_http_endpoint`, and wired as in step 10.
4. On `frontend`, `auth.<HOST_NAME>` already resolves to Traefik. A service kept off
   it needs the same alias on Traefik's entry for its own network, in
   `compose/compose-core.yaml`. One that reads Authelia's discovery document at
   startup waits for both `authelia` and `traefik` to be healthy.

## 4. Postgres

Prefer the shared `postgres` over a per-service database container: add the service
to `SERVICES` in `config/postgres/init-databases.sh` (a role and a database of its
name, and its Backrest dump, step 8), join the matching internal network, and depend
on `postgres` being healthy. An extension only a superuser can create goes in
`SUPERUSER_EXTENSIONS` there; `scripts/postgres-bootstrap.sh` keeps it updated.

Password rotation must follow the role, or `make rotate-password-full` leaves the
service on the old password: add it to `rotate_postgres_roles()` in
`scripts/rotate-password.sh` with its own `*_ROLE_OK` flag, gate the container
restart on that flag, and list the role in the stale-dump warning after
`recreate backrest`.

A database no other container should be able to open (Vaultwarden's, Authelia's, LLDAP's) takes a
password of its own instead: list the role in `OWN_PASSWORD_SERVICES` as well, hand
the service its file from `postgres_role_password_dir` (that one file mounted alone, a
`*_FILE` variable, or a URL its pre-start hook renders), and keep the role out of
`rotate-password.sh`: `make rotate-secret TARGET=postgres-roles` rotates it.
`db-backup.sh` finds the role's file by itself.

## 5. Redis

Reuse the shared `redis` (valkey) for cache/sessions instead of a new container.
Point the service at host `redis` and make sure both containers share an internal
network — add it to `redis`'s `networks` list if none matches. Depend on `redis`
being healthy: `make rotate-secret TARGET=redis-auth` recreates the services that do.
A pre-start hook that copies the password carries `@redis-auth` (step 10).

## Language models (agentgateway)

A service that calls a model goes through agentgateway, never to a provider
directly: base URL `http://agentgateway:4000/v1` on the `ai` network, model `auto`
([docs/AI.md](../../../docs/AI.md#one-name-for-every-client-auto)), or `local` when
what it sends must not reach a cloud provider, [as long as the admin's own model
entries keep it home](../../../docs/AI.md#what-must-stay-home-local). Give it a key of its own:
generate it in `scripts/agentgateway-pre-start.sh` and accept it, with a `user`,
under `llm.policies.apiKey.keys` in `config/agentgateway/config.yaml`.

## 6. ntfy

For services that can push notifications, add one line to `NTFY_PUBLISHERS` in
`scripts/ntfy-pre-start.sh`: the account, the topic matching the alert class
(monitoring / downloads / security / watches), and a token label if the service
signs in with a token rather than a password. That line is the account and its
access rule; a new topic also goes in `config/hub/topics.json`. A hook that hands
the credential over carries `@ntfy` (step 10) and reads
`NTFY_<SERVICE>_PASSWORD` (or `_TOKEN`) and `NTFY_<SERVICE>_TOPIC` from
`config/ntfy/ntfy.env`; a service that takes them from its environment instead
loads the file whole:

```yaml
networks: [..., ntfy]
env_file:
  - path: ./config/ntfy/ntfy.env
    required: false
extra_hosts:
  - "ntfy.${HOST_NAME:-pi.lan}:172.30.11.250"
```

## 7. Uptime Kuma

Add the container name to the right group in `GROUPS` in
`scripts/uptime-kuma-bootstrap.py`; the group decides the alert tier and interval.

## 8. Backrest

If the service holds state worth keeping, mount its data read-only into backrest as
`/userdata/<service>` in `compose/compose-monitoring.yaml`; if a restore does without it,
list it in `NOT_BACKED_UP` (`tests/compose-invariants.py`) with the reason. `make test`
fails on data in neither. Databases are dumped instead: `scripts/backrest-pre-start.sh`
adds a `db-backup.sh` hook for every service in `SERVICES` (step 4), which writes to
`/userdata/<service>/backups`, so mount `${DATA_LOCATION}/<service>/backups` there
writable. A live SQLite database goes in `DATABASES` in `scripts/sqlite-backup.sh`: CI's
`tests/backup-restore.py` fails on one that is in the snapshot without a copy. Add large
regenerable data (thumbnails, transcodes, model caches) to the plan `excludes`.

## 9. Homepage

Add `homepage.group` / `name` / `icon` / `href` / `description` labels, plus a
`homepage.widget.*` block when a widget exists for the service — API keys are wired
by `scripts/homepage-widgets-bootstrap.sh`.

An optional service also needs its greyed "(disabled)" tile in
`config/homepage/services.yaml`: `tests/compose-test.sh` fails without it and
prints the line to add. A new group goes in that file as well as in
`settings.yaml`'s layout, at the same place.

A service people use day to day also gets an entry in `config/hub/services.json`,
in both languages, and its name in the `pi-pcloud.reconfigure-on` label of `hub`.
Its `icon`, a [Lucide](https://lucide.dev/icons) name, is for its quick link in
Yuvomi, whose hook adds one for each entry.

`homepage.group` doubles as the section the service is listed under in
`make config`, and `homepage.description` is the line shown beside it there. If
the service is pointless on its own (an addon, a worker, a sidecar), also add
`pi-pcloud.companion-of=<service>` so the picker nests it under the one it
belongs to and toggles the two together. Give it a description too, but as
`pi-pcloud.description`, which the picker reads the same way. Without a
dashboard tile it carries no `homepage.*` label at all: Homepage logs an error
on every page load for a container whose `homepage.*` labels lack a name and a
group, and `tests/compose-test.sh` fails on one.

## 10. First-run setup

First make sure environment variables or a config file cannot do it. What remains
goes in `scripts/<service>-pre-start.sh` (files and secrets the container needs
before it starts) or `scripts/<service>-bootstrap.sh` (API calls once it is
healthy), `.py` instead under AGENTS.md's language rule, and follows AGENTS.md's
hook rules: idempotent, compared by meaning, non-zero only when an instance the
stack owns could not be configured. Wire it into `PRE_START_HOOKS` /
`POST_START_HOOKS` in `scripts/run-hooks.sh` as `<service>:<script>` (the prefix
gates it on `COMPOSE_PROFILES`; drop it for a core service). That one list is
what the systemd unit, `make update` and CI run, and `make enable`, `make
disable` and `make config` run its entries gated on the services they toggle,
in the same order. A core service's hook that writes something for every
optional service carries `@enable` in its gate when an enabled service reads it
at start (an OIDC client secret), `@change` when it follows any enable or
disable (a widget key, a monitor). One that reads LLDAP's accounts or groups
carries `@people` beside its service, and `make people` runs it. A hook that copies a credential
`make rotate-secret` rotates, to where a service reads it, carries `@<target>`
beside its service (`shelfmark,@ntfy,@qbittorrent:shelfmark-pre-start.sh`): the
rotation re-runs it, then recreates the services loading an env file that changed.
`tests/compose-invariants.py` reports a missing mark; for a credential new to
rotation, add how a hook names it to `MARKED_READS` there.

The `<service>-` prefix (`<service>_` for a Python module) is not cosmetic:
`scripts/changed-services.sh` reads it to decide which containers `make update`
has to recreate when a pull rewrites the script. Same for the config tree — call it `config/<service>/`. Another
service tied to it by a bind mount or `network_mode: service:` is recreated with
it, read off the compose render; one that loads its `env_file` is recreated by
`up -d` when a value changes; a coupling compose cannot show goes in
`ALSO_RECREATE` there. A file matching neither is answered
with "recreate everything", a full-stack down/up on every update that touches
it, and `tests/compose-invariants.py` fails the build rather than let that ship.
If what a hook writes depends on whether another optional service runs (OpenClaw
renders maigret's tool only while maigret does), label the service
`pi-pcloud.reconfigure-on=<other>`: `make enable` and `make disable` on the
other one then re-run this one's hooks and recreate it if its env file changed,
instead of leaving it stale until the next start. Name the service that starts,
not the profile, and ask with `service_selected`, which also sees a service
another profile starts; never ask the container alone, still up when a disable
runs the hooks. `tests/compose-invariants.py` reports a hook that does, or that
asks without the label.

No extra container just to run a script, and no new `.env` key unless the
operator must supply the value — reuse `ADMIN_USER` / `PASSWORD` and the
per-service config files.

If all the hook does is put one or more generated secrets in an env file, do not
write it — call lib.sh `ensure_env_secrets <file> <KEY>...`. It keeps values that
are already there, mints only the missing ones, repairs the directory a bind
mount leaves behind, writes 0600 and hands the file back to the project owner.
See `scripts/n8n-pre-start.sh` for the whole shape. A secret mounted as a file of
its own goes through `ensure_secret_file <file> <label> [mode [generator...]]`,
which does the same for one file, bound with `<<: *generated-file` (step 1).

A file the hook reads back before writing it again must not pass for missing when
it cannot be read: its secrets would be minted again, its other settings dropped.
Call `refuse_unreadable <file>` first in a shell hook, read it with pilib.py's
`read_if_exists` or `read_json` in a Python one, and with `container_json` when it
is a service's own JSON, inside its container.

Anything the hook generates on the host has to end with lib.sh `fix_ownership`:
the unit runs it as root, and a root-owned `0600` file is one the next non-root
`make update` cannot read and `docker compose up` cannot load as an `env_file`.
`tests/stack-up-test.sh` enforces it.

## 11. Docs

Every place a service is enumerated, in the same change — these tables are where
past services silently fell out of the docs:

- `README.md` — Stack Overview table
- `docs/ARCHITECTURE.md` — Service Roles table
- `docs/SECURITY.md` — Per-Service Protection table (matching the *actual* Traefik
  middlewares), and the OIDC client + secrets lists if step 3 added a client
- `docs/MONITORING.md` — monitor group table if step 7 changed `GROUPS`
- The topical page (`NETWORKING.md`, `EMAIL.md`, …) if the service touches DNS,
  ports, mail or VPN
- `README.md` — a row in "What leaves your network" if the service sends user data
  to a third party (a cloud API, a hosted model, a debrid or search provider)

State the URL, auth path and any deliberate exception (e.g. "no forward-auth
because clients are programmatic") — the *why* is what the compose file can't say.
The vetting from step 0 (footprint measured, alternatives weighed) goes in the PR
body, not the docs; a download service's docs never name a tracker or shadow library.

## 12. Verify

`docker compose config -q`, then bring the service up and check it actually reaches
healthy and answers through Traefik before declaring it done.
