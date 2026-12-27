# Monitoring & Alerts

Six things watch the stack, each covering what the others cannot see:

| Watcher | Covers | Notifies |
|---------|--------|----------|
| **Beszel** | The hardware: CPU, RAM, swap, disk, temperature, network | ntfy + email, after 5 minutes over a threshold |
| **Uptime Kuma** | The services, *and the request path through Traefik* | ntfy, priority by blast radius |
| **Prometheus + Grafana** | What the services were *doing*: request rates, latencies, token use, queue depths, auth outcomes, over 90 days | nothing: it is asked, it does not tell |
| **Dockhand** | Container OOM kills | ntfy |
| **Backrest** | Backups that fail — see [Backups & restore](BACKUP.md) | ntfy |
| **Authelia log watcher** | Failed logins, unknown users, regulation bans, rejected OIDC grants | ntfy |

Everything that alerts converges on ntfy, so a phone is the only dashboard you need to *watch*; Grafana is the one you open once a push has told you something is wrong.

## ntfy topics

One topic per reading mode, so each can be muted, scheduled or exempted from do-not-disturb on its own:

| Topic | Publishers | What lands there |
|-------|------------|------------------|
| `monitoring` | uptime-kuma, beszel, dockhand, backrest, update-check, n8n | Outages, thresholds, OOM kills, failed backups, a release to update to, a [bank import](ARCHITECTURE.md#bank-transactions-into-yuvomi) that failed |
| `downloads` | shelfmark, qbittorrent, prowlarr | Requested and completed downloads; Prowlarr's health issues and updates (not its grabs) |
| `security` | authelia | Failed logins, unknown-user attempts, regulation bans, rejected OIDC grants |
| `watches` | changedetection | A watched web page changed |

**Subscribe to all four on your phone**; they are independent subscriptions. The [hub](ARCHITECTURE.md#the-hub) gives the steps to the `admin` group, with a link per topic on Android. The Homepage ntfy widget reads `monitoring`. `watches` is kept apart from `monitoring` because a price drop at 03:00 is not a service that broke, and only a separate subscription can get its own do-not-disturb rule.

`scripts/ntfy-pre-start.sh` generates the users, topics and ACLs into `config/ntfy/ntfy.env` from its `NTFY_PUBLISHERS` table, one line per publisher: each service account gets `rw` on its own topic and nothing else, so a compromised download client cannot publish fake outage or security alerts. Only `ADMIN_USER` reads them all.

**An iPhone can get an alert hours late.** iOS lets no app listen in the background, so instant alerts need ntfy's `upstream-base-url`, which announces each message to `ntfy.sh`; the stack leaves it unset. The Android app keeps its own connection to the Pi.

## Beszel — the hardware

`https://beszel.<HOST_NAME>`, LAN-only, Authelia SSO only (password login is disabled), for the `admin` group with two factors. The agent runs on the host network and opens a WebSocket *to* the hub through Traefik; an `extra_hosts` entry pins `beszel.<HOST_NAME>` to `HOST_LAN_IP`, so it connects from the host's own LAN address and clears the `lan` allowlist.

`scripts/beszel-agent-bootstrap.py` configures the hub from `.env` on every start: SMTP, S3 storage and backups, the trusted proxy header, the Authelia OIDC client, the ntfy webhook and these alerts:

| Alert | Threshold | Fires after |
|-------|-----------|-------------|
| Temperature | `BESZEL_TEMP_ALERT_VALUE`, default 70 °C | `BESZEL_TEMP_ALERT_MIN`, default 5 min |
| CPU | 90% | 5 min |
| Memory | 90% | 5 min |
| Disk | 85% | 5 min |

Only the temperature alert is set from `.env`; the other three are constants in the script. An alert already in Beszel keeps its values, even when `.env` changes, unless `BESZEL_TEMP_ALERT_OVERWRITE=true`; one switched off in the UI comes back at the next start, so raise its threshold instead. `make doctor` and the `anomalies` chat topic judge disk, memory and temperature against the same thresholds (`config/system-tools/app.py`) without asking Beszel, so the terminal and the phone agree unless an alert kept another value.

The webhook and the alerts go to the accounts whose role in Beszel is `admin`, the only ones it lets notify an internal address. The account created from `EMAIL` has that role; one created by signing in does not, until it is given at `https://beszel.<HOST_NAME>/_/`, PocketBase's console, which opens with `EMAIL` and `PASSWORD` rather than through Authelia.

A system that stops reporting is caught by Uptime Kuma's `beszel-agent` monitor, not by a Beszel alert. Beszel's own database is in the `beszel_data` volume, covered by Backrest and by its own PocketBase snapshots ([Backups](BACKUP.md#beszel-pocketbase-snapshots)).

### Memory pressure (PSI)

`scripts/configure-kernel-params.sh` adds `psi=1` to the kernel command line at install, effective on the next reboot: the Raspberry Pi kernel ships PSI compiled in but disabled. PSI gives memory pressure as a rate, where `/proc/vmstat` only has counters since boot:

```bash
cat /proc/pressure/memory                        # host, 10s/60s/300s averages
cat /sys/fs/cgroup/system.slice/docker-$(docker inspect -f '{{.Id}}' pi-postgres).scope/memory.pressure
```

`some` is the share of time at least one task stalled waiting on memory; `full` is the share where every task did. `make doctor` and the `anomalies` chat topic flag `full avg300` at 5% or more (`PSI_MEM_FULL_PCT`) and name the container doing the stalling; a full swap alone is not a fault ([AI → Reporting versus judging](AI.md#reporting-versus-judging)). Beszel has no PSI collector, so this signal reaches the terminal and the chat, not the phone.

### Ceilings, and what PSI cannot see

A container that keeps hitting its `mem_limit` and drops page cache to stay under it stalls nobody, so it never shows in PSI. `make doctor` prints a **Memory ceilings** block from `scripts/ram-usage.sh`, read from each container's cgroup:

| Reading | Answers |
|---|---|
| `memory.current` | what it holds now, page cache and shared memory included |
| `memory.peak` | the most it has held since the container started |
| `memory.events` `max` | how many times it reached its ceiling and had to reclaim: whether the ceiling is binding |
| `memory.swap.current` | what that reclaim cost in swapped anonymous memory |

**A hit count is not an alarm.** A hit is often page cache pressing on the ceiling; read the swap column beside it for the cost, and the OOM kills, listed separately, which are always a fault. A ceiling counts as unused only after a day of uptime. `make doctor`, `make services`, `make enable` and `make disable` also record the peaks into `.ram-observed` beside `.env` (gitignored, specific to the host), which is what puts a measured figure beside a service in `make config`. Why the ceilings add up to more than the RAM: [Rationing CPU and memory](ARCHITECTURE.md#rationing-cpu-and-memory).

## Uptime Kuma — the services

`https://uptime.<HOST_NAME>`, LAN-only + SSO.

`scripts/uptime-kuma-bootstrap.sh` creates and converges every monitor, group and notification on each start; to reshape the instance, edit `scripts/uptime-kuma-bootstrap.py` and re-run it. Monitors of a service disabled in `COMPOSE_PROFILES` are paused, not deleted, and resumed when it is enabled again; a monitor paused by hand is resumed on the next start while its service is enabled. The script runs in a throwaway `pi-uptime-kuma-bootstrap:local` container built from `config/uptime-kuma/`, because Uptime Kuma takes its settings over Socket.IO only.

Uptime Kuma's own sign-in is off, since Authelia guards the route. On a fresh instance the bootstrap creates the `ADMIN_USER` account with `UPTIME_KUMA_ADMIN_PASSWORD` from `config/ntfy/ntfy.env`, then turns the sign-in off; Kuma checks that password only while its sign-in is on. If the sign-in has been turned back on and refuses it, the bootstrap stops and names the two ways out: `npm run reset-password` in the container, or *Settings → Security → Disable Auth*.

The image is the `-slim` variant (SQLite, no Chromium): a *Real Browser* monitor added by hand needs a remote browser configured in the UI.

### Groups are blast radius, not theme

The group sets the check interval, the retry budget, the ntfy priority and whether an ongoing outage repeats:

| Group | Contents | Interval | Retries | Priority | Alerts from | Repeats |
|-------|----------|----------|---------|----------|-------------|---------|
| **Core** | traefik, socket-proxy, authelia, lldap, postgres, redis, unbound, pihole, ntfy | 60 s | 3 × 30 s | 5 | each monitor | every 30 min |
| **Remote Access** | headscale, headplane, tailscale | 60 s | 3 × 60 s | 4 | each monitor | every 30 min |
| **Internet** | internet, ddns-updater, gluetun, dns resolution, vpn public ip | 60 s | 3 × 30 s | 4 | the group | never |
| **External Chain** | route checks, TLS certificate | 120 s | 3 × 60 s | 4 | each monitor | every 30 min |
| **Personal Data** | immich, immich-machine-learning, nextcloud, vaultwarden, kavita, audiobookshelf, navidrome, freshrss, trilium, yuvomi, forgejo, paperless, tuwunel, element, livekit, changedetection, backrest, backup freshness | 120 s | 3 × 60 s | 3 | each monitor | every 30 min |
| **Media & Downloads** | qbittorrent, aiostreams, aiometadata, stremthru, prowlarr, kapowarr, lidarr, trackhop, yubal, digarr, shelfmark, route qbittorrent | 300 s | 2 × 120 s | 2 | the group | never |
| **Tools & Observability** | homepage, hub, beszel, beszel-agent, dockhand, prometheus, grafana, maigret, system-tools | 300 s | 2 × 120 s | 2 | the group | never |
| **Automation & AI** | n8n, n8n-runners, open-webui, llama-cpp, piper, parakeet, searxng, agentgateway, openclaw, route llm | 300 s | 2 × 120 s | 2 | the group | never |

All notifications publish to `monitoring` and differ only by priority, which drives do-not-disturb on the phone. A container in `compose/*.yaml` but in no list above is monitored under **Tools & Observability**. `ntfy` sits in **Core** because it delivers every other alert.

**Where the notification is attached matters as much as the priority.** A Kuma group is a worst-of-children aggregate whose down message names the failing children. Groups that alert from *the group* keep their children silent, so a gluetun outage is one `Child monitors down: qbittorrent, prowlarr, …` push instead of six; groups that alert from *each monitor* say exactly which component broke.

**Internet holds everything whose health depends on the uplink**, so a WAN cut is one push. The `internet` probe asks `1.1.1.1`, `9.9.9.9` and `8.8.8.8` in turn for `a.root-servers.net` and has no retries, so it fails first (after about 70 s of silence from all three) and leads the group's message; one recovery push follows once everything is back. Unbound stays in Core because its healthcheck resolves a local zone and does not need the uplink; recursion is checked by `dns resolution`, which sits in Internet because Pi-hole serves stale answers for up to an hour and so fails on any longer cut. As a result, `dns resolution` and `ddns-updater` page at priority 4 even when they break on their own.

`agentgateway`'s image is distroless, with no healthcheck, so its container monitor only proves the process exists; `route llm` (a 302 from its own OIDC redirect) is its readiness check.

### What is actually checked

Docker monitors only prove a container is running. These cover what they cannot see:

| Monitor | Type | What it catches |
|---------|------|-----------------|
| `route <sub>` (auth, immich, nextcloud, vault, kavita, ntfy, homepage, qbittorrent, llm) | HTTP | Traefik router dropped (404), middleware or backend broken (5xx), with a healthy container |
| `internet` | DNS | The uplink itself: at least one of `1.1.1.1`, `9.9.9.9`, `8.8.8.8` answering |
| `dns resolution` | DNS | Pi-hole up, forwarding to Unbound, and Unbound still reaching the internet |
| `vpn public ip` | JSON query | gluetun running *and* egress going through the tunnel |
| `TLS certificate` | HTTP | Wildcard certificate expiry, checked daily on `auth.<HOST_NAME>`, which containers resolve to Traefik |
| `backup freshness` | JSON query | A backup plan that never *started*, checked hourly |

**Route checks talk to the Traefik container with a `Host` header**, not to the public URL: the public name resolves to the WAN address, and the hairpinned request would hit the `lan` allowlist with an outside source IP (403). They skip TLS verification, which is why expiry has its own monitor. A `302` towards the Authelia portal counts as healthy: these checks validate the routing chain, and the app's own container monitor covers the app.

**`backup freshness` is the one that fills a real hole.** Backrest pushes when a run fails, but a plan that never started sends nothing and the `backrest` monitor stays green. The monitor reads `http://pi-system-tools:8000/health/backups`, which answers `ok` only while the last run of each plan (`s3-backup` and `usb-env`) finished inside `BACKUP_MAX_AGE_HOURS` (default 30: a daily schedule plus six hours of slack); otherwise `stale`, `failed` or `unknown` (log unreadable). A fresh install is **down** here until its first backup completes, and the monitor goes down with `system-tools`, whose own container monitor tells the two apart. A plan on another schedule needs `BACKUP_MAX_AGE_HOURS` set on the `system-tools` service.

### Homepage widget and retention

The `uptimekuma` widget reads the public `homepage` status page, which lists the eight group monitors, so it reads `8 up` or `7 up 1 down` and tells you which side of the stack broke.

Heartbeats are kept 90 days (`keepDataPeriodDays`). SQLite does not hand freed pages back to the filesystem, so the file plateaus rather than shrinks; reclaim once with **Settings → Monitor History → Shrink Database**. If it keeps growing, the nightly prune is failing: see [Troubleshooting](TROUBLESHOOTING.md#uptime-kuma-database-keeps-growing).

### Who watches Uptime Kuma

A wedged Kuma does not alert, it goes quiet, and quiet reads as all green. `pi-pcloud-kuma-watchdog.timer` runs `scripts/uptime-kuma-watchdog.sh` every five minutes from the host: it pushes once (priority 4, as Kuma's ntfy user, to `monitoring`) when Docker reports `pi-uptime-kuma` unhealthy, restarting, or still `starting` on two runs in a row, and once when it is healthy again. Expect about ten minutes from failure to push: five failed healthchecks a minute apart, plus up to five minutes of timer. An absent or stopped container stays silent (the stack is down or updating), and the unit is skipped while the `uptime-kuma` profile is off. `make install-system` installs the units.

### Update notifications

`pi-pcloud-update-check.timer` runs `scripts/update-check.py` once a day from the host (09:00 UTC, up to an hour later, or at boot after a missed run). It compares the checkout's `HEAD` with the repository's latest [release](https://github.com/florianajir/pi-pcloud/releases), which marks `main` only while its CI is green, and pushes once per release to `monitoring` as the `update-check` ntfy user: how many changes and image updates `make update` would bring, the first ten changes, and the compare page on a tap. A pull request labelled `upgrade-action` among them is listed first and raises the push to priority 4: do that step before `make update`. A checkout whose `origin` is not on GitHub, or whose `HEAD` GitHub does not know, gets no push.

### Known blind spot

A whole-Pi outage (power, kernel, disk) is invisible to Uptime Kuma and its watchdog alike, and so is ntfy being down, since every alert goes through it. Covering that needs an external heartbeat service.

## Prometheus — the numbers

`prometheus` and `grafana` are optional services (profiles `["<name>", "all"]`). The three watchers answer different questions:

| | Beszel | Uptime Kuma | Prometheus |
|---|---|---|---|
| Question | is the **hardware** healthy? | is the **service** answering? | what was it **doing**, and how much? |
| Shape | a level against a threshold | up or down | a time series sliced by router, model, caller, queue |
| Horizon | aggregated, grows slowly | 90 days | 90 days, capped at 8 GiB |
| Pushes to ntfy | yes | yes | **no** |

Beszel already covers the host, so **cAdvisor and node_exporter are not in the stack**: they would be a second, disagreeing source for numbers a phone alert already carries. Prometheus has **no Alertmanager**, so there is one place to silence an alert, not two.

### Prometheus has no URL, on purpose

There is no `prometheus.<HOST_NAME>`: no router, no `expose`, no OIDC client. Its query API is unauthenticated, and everything it holds is on a Grafana dashboard that has access control. Only containers on `frontend` and `ai` reach `:9090` (Prometheus needs both to reach its targets, and OpenClaw pushes over `ai`); Grafana reads over `frontend`, and is deliberately not on `ai`, where system-tools holds the Docker socket. For the targets page, the one thing Grafana cannot show:

```bash
docker exec pi-prometheus wget -qO- 'http://localhost:9090/api/v1/targets?state=active' \
  | python3 -m json.tool | grep -E '"(job|health|lastError)"'
```

### Grafana

`https://grafana.<HOST_NAME>`, LAN-only + Authelia forward-auth + Authelia OIDC, `admin` group and 2FA on both gates. The login form and HTTP basic auth are both off (the API accepts the built-in admin's basic auth regardless of the form), so the built-in admin is inert and no `PASSWORD` is injected. `GF_AUTH_GENERIC_OAUTH_AUTO_LOGIN=true` sends `/login` straight into the OIDC flow; `GF_AUTH_SIGNOUT_REDIRECT_URL` therefore returns to `/login?disableAutoLogin`, or signing out would sign straight back in. More in [Security](SECURITY.md#per-service-protection).

If OIDC breaks and locks you out:

```bash
# 1. Reach the login page without the auto-redirect:
#    https://grafana.<HOST_NAME>/login?disableAutoLogin
# 2. Add `- GF_AUTH_BASIC_ENABLED=true` to grafana's environment in
#    compose/compose-monitoring.yaml, then:
docker compose up -d grafana
docker exec pi-grafana grafana cli admin reset-admin-password '<new password>'
```

**Datasources and dashboards are provisioned from files** (`config/grafana/provisioning/`, `config/grafana/dashboards/*.json`), read-only, with `allowUiUpdates: false`: Grafana refuses to save a provisioned dashboard, so change the JSON file instead. Its database then holds only sessions, preferences and the downloaded plugin, which is why the `grafana_data` volume is not backed up.

### The dashboards

Five dashboards in the `pi-pcloud` folder, linked to each other from their headers:

| Dashboard | Rows | Reads |
|-----------|------|-------|
| **Overview** | Health: days left on the TLS certificate, Headscale nodes, monitors down, failed logins, 5xx answers, undelivered ntfy alerts. Availability: monitors not up, lowest 30-day availability, route response times. Activity: n8n executions, Immich job queues, ntfy messages | `traefik`, `headscale`, `uptime-kuma`, `authelia`, `ntfy`, `n8n`, `immich-microservices` |
| **Traffic** | Requests, 4xx/5xx share (without 499, a client hanging up first) and latency by router; bandwidth each way; errors by router; open connections by entrypoint; the Stremio add-ons' routers and AIOStreams' user count | `traefik`; AIOStreams API |
| **AI** | LLM spend, tokens/s, time to first token and duration by model and caller; gateway requests by caller and status; llama.cpp throughput and queue; the family assistant's turns by outcome, their duration, tool calls by tool, failures and warnings | `agentgateway`, `llama-cpp`, `openclaw` (pushed) |
| **Access** | Authelia attempts, attempts while banned, second factors by method, forward-auth decisions, refused OpenID Connect requests by endpoint; every tailnet node with its user, state, last contact, addresses, routes and tags | `authelia`; Headscale API |
| **Storage** | Nextcloud files, users and file types; Forgejo repositories, mirrors, accounts, issues, releases, attachments; Immich, Kavita, Audiobookshelf and Paperless-ngx library totals and breakdowns | `nextcloud`, `forgejo`; Immich, Kavita, Audiobookshelf and Paperless-ngx APIs |

Before reading them:

- **Counting panels count per graph interval, not per second.** Logins, n8n executions and ntfy publications are a handful a day, which `rate()` rounds to zero; those panels carry a 5-minute minimum interval, and without it they show "No data" while the counter moves.
- **The ban panel counts attempts made while banned**, not bans: read it as pressure.
- **The Stremio add-ons export no metrics**, so their row reads their Traefik routers, plus AIOStreams' stored-configuration count (`EXPOSE_USER_COUNT=true`).
- **The family assistant's row has no tokens or spend**: the gateway rows count those calls under OpenClaw's key, with the real model.
- **The llama.cpp row is empty while `llama-cpp` is disabled.** It overlaps the gateway's rows; it is where a slow generation is told apart from a slow queue.

### Panels that read a service's API

The Headscale, Immich, Kavita, Audiobookshelf, Paperless-ngx and AIOStreams panels have no `/metrics` to read, so they call each service's JSON API through the [Infinity](https://grafana.com/grafana/plugins/yesoreyeram-infinity-datasource/) datasource (`config/grafana/provisioning/datasources/infinity.yml`). Grafana installs the pinned plugin into its volume on the first start (`GF_PLUGINS_PREINSTALL_SYNC`) and exits until it can. These panels show the state at request time, with no history.

- **They use Homepage's widget keys**, mounted from `config/homepage/secrets/`, so one key per service serves both and both break together. Immich's opens `server.statistics` alone and is minted by `scripts/immich-server-bootstrap.py` once Immich's administrator has signed in; until then, and for a disabled service, the panel shows an authentication or connection error. Paperless-ngx's belongs to a `dashboards` account that `scripts/paperless-bootstrap.py` creates with no password and two permissions: `view_global_statistics`, and `view_group`, which lists the groups.
- **Grafana reads a key once, at start.** `scripts/grafana-bootstrap.sh`, the last post-start hook, restarts it when a mounted key is newer than the container.
- **Each key goes to its own service only**: one datasource per service, whose base URL refuses any other host.
- **Anyone signed in to Grafana can send that service any GET or POST through the datasource**: the Viewer role does not restrict datasource queries. The Headscale key can do anything to the tailnet, Kavita's is an admin's and Audiobookshelf's is the root account's, which is why Grafana keeps Headplane's `admin`-only gates.

### What is scraped, and why nothing needed an exporter

Every target serves `/metrics` natively or behind one flag; **no exporter sidecar runs**. Scrape interval 30 s.

| Job | Endpoint | What turns it on |
|-----|----------|------------------|
| `traefik` | `traefik:8080/metrics` | `--metrics.prometheus=true` and `--metrics.prometheus.addRoutersLabels=true` (per-router series) in `compose/compose-core.yaml`; served on the implicit `traefik` entrypoint, not `websecure` |
| `authelia` | `authelia:9959/metrics` | `telemetry.metrics` in `config/authelia/configuration.yml.template`, on its own listener |
| `headscale` | `headscale:9090/metrics` | `metrics_listen_addr` in `config/headscale/config.yaml.template` |
| `agentgateway` | `agentgateway:15020/metrics` | on by default |
| `llama-cpp` | `llama-cpp:8080/metrics` | `LLAMA_ARG_ENDPOINT_METRICS=1` |
| `n8n` | `n8n:5678/metrics` | `N8N_METRICS=true` |
| `immich-api`, `immich-microservices` | `immich-server:8081`, `:8082` | `IMMICH_TELEMETRY_INCLUDE=all`; one container, two workers, two ports |
| `ntfy` | `ntfy:9090/metrics` | `NTFY_METRICS_LISTEN_HTTP=:9090` |
| `uptime-kuma` | `uptime-kuma:3001/metrics` | on by default; no credential, as Kuma's own login is off behind forward-auth |
| `nextcloud` | `nextcloud:80/metrics` | native; `openmetrics_allowed_clients` in `config/nextcloud/custom.config.php` admits the `frontend` subnet. Every 2 minutes: each scrape is a PHP request |
| `forgejo` | `forgejo:3000/metrics` | `FORGEJO__metrics__ENABLED=true`, without a `TOKEN` |
| `prometheus`, `grafana` | themselves | on by default |

**OpenClaw pushes instead of being scraped**, because its gateway serves metrics only to a holder of the gateway password. While Prometheus is enabled, `scripts/openclaw-pre-start.py` turns on the image's `diagnostics-otel` plugin, which pushes metrics only, once a minute over `ai`, to Prometheus's OTLP receiver (`--web.enable-otlp-receiver`), under `job="openclaw"`. Names are translated (a counter gains `_total`, a millisecond histogram `_milliseconds`); the counters restart with the gateway and carry each person's agent id, never a message or conversation id. Enabling or disabling Prometheus re-renders OpenClaw's config (`pi-pcloud.reconfigure-on`).

**Targets are static**, because `docker_sd_configs` would need the Docker socket in a process whose job is to read counters. A disabled service therefore shows **DOWN** on the targets page; nothing alerts on it. A target whose service runs must answer: CI fails when one does not, or when OpenClaw's push stops arriving (`tests/prometheus-targets.py`).

### What enabling metrics exposes

| Endpoint | Who can read it | What it carries |
|----------|-----------------|-----------------|
| `n8n.<HOST_NAME>/metrics` | anyone past the `lan` allowlist: n8n has no separate listener and does not gate it | Node process counters and execution totals; every `N8N_METRICS_INCLUDE_*` stays off, so no workflow or node names |
| `git.<HOST_NAME>/metrics` (Forgejo) | anyone past `lan`, signed in or not; a `TOKEN` would gate it at the cost of a credential for Prometheus | instance-wide counts, no names |
| Nextcloud `/metrics` | containers on `frontend` only; through Traefik the forwarded client address is never in that subnet | files by type, accounts, active users, enabled apps and versions |
| Uptime Kuma `/metrics` | through Traefik, `lan` + forward-auth like the UI; from `frontend`, as open as the rest of `:3001` | monitor names and URLs, no credentials |
| `traefik:8080/metrics` | anything on `frontend`: `internalapi-allow` covers `api@internal`, not this entrypoint-level handler. The port is never published | router names and request counts. `--metrics.prometheus.manualrouting=true` would let you route and gate it |
| Prometheus `:9090` | any container on `frontend` or `ai`, for reading and for OTLP writes | everything scraped; a writer can push false series or strain the memory limit, and the 8 GiB cap bounds the disk |

ntfy uses `NTFY_METRICS_LISTEN_HTTP`, not `NTFY_ENABLE_METRICS`, which would add `/metrics` to its public port. Authelia, Headscale, agentgateway, Immich and ntfy export on a port no router fronts.

### LLM cost per caller

`config/agentgateway/config.yaml` adds a `user` label (`metrics.fields.add`) to every `gen_ai_*` series and the HTTP series beside them: the metadata of the API key that made the call, one of `open-webui`, `trilium`, `n8n`, `agent` or `openclaw`. An assistant request answered by [your own computer](AI.md#a-model-on-your-own-computer) passes through the gateway twice and appears a second time under `openclaw-my-computer`. A request for [`auto`](AI.md#one-name-for-every-client-auto) likewise appears under its client, then under `auto`, which alone carries its cost, and one for [`local`](AI.md#what-must-stay-home-local) under its client, `local` and `local-my-computer`: leave these four labels out of a total of requests or tokens, not of spend. Token use and latency are attributable per caller, and cardinality is bounded by the number of keys.

**The spend panel stays empty for `custom` providers** (the local model, the `/openrouter/v1` route, OpenRouter in the assistant's failover): agentgateway emits `agentgateway_gen_ai_client_cost_usd_total` only when its built-in catalog prices the call, and it looks prices up by provider name, which `custom` never matches. No prices are overlaid by hand (`providerOverride`, `config.modelCatalog`): they would be list prices, maintained with no source of truth in this repository.

### What is not scraped

PostgreSQL, Redis (Valkey) and Pi-hole expose no metrics of their own; each would need an exporter container for numbers nothing asks for yet. `postgres_exporter` (connections, slow queries) is the strongest candidate; Redis is capped at 384 MB (`maxmemory`) and its one interesting number, eviction, is in `valkey-cli info`; Pi-hole's API already feeds the Homepage widget.

Also absent: **logs** (journald is the interface, see [Logs](#logs)) and **tracing** (agentgateway emits OpenTelemetry GenAI spans natively, so a trace backend is an option, with its own storage budget).

### Retention, and what it costs

```
--storage.tsdb.retention.time=90d
--storage.tsdb.retention.size=8GiB
```

The time bound is the intent; the size bound, which counts the WAL and head block too, stops a cardinality mistake filling the root filesystem. Whichever trips first wins. The largest contributor is Immich's `repo` and `io` histograms: if the size cap starts truncating the window, set `IMMICH_TELEMETRY_EXCLUDE=repo,io` on `immich-server` (the dashboards read `host`, `api` and `job`). The TSDB lives in the `prometheus_data` volume on the root filesystem and is not backed up: losing it costs history, not state.

## Authelia log alerts

Authelia's notifier is SMTP-only, for user-facing mail; failed logins and rejected OIDC grants surface only in its log. `scripts/authelia-ntfy-watch.sh` follows `docker logs -f --tail 0 pi-authelia` and publishes matching lines to `security`. It runs on the host as `pi-pcloud-authelia-ntfy.service` (`Restart=always`), started and stopped with `pi-pcloud.service`; `--tail 0` means a restart never replays old attempts. The script matches the wording of Authelia's lines, so `make authelia-check` fails a login of each kind against the pinned image and expects its alert; CI runs it on every pull request.

| Event | Title | Priority | Tags |
|-------|-------|----------|------|
| Wrong password / failed 2FA | Authelia: failed login | default | `warning` |
| Regulation ban | Authelia: user banned | high | `lock,rotating_light` |
| Attempt on a nonexistent username | Authelia: unknown user login attempt | default | `warning,detective` |
| Rejected OIDC token grant | Authelia: OIDC grant rejected | default | `key,warning` |

Login messages carry the username, the client IP (`remote_ip`), the auth method, the endpoint and Authelia's timestamp; bans add the expiry. For a nonexistent account the alert takes the name from Authelia's "username input" line, since the failure line itself has an empty username.

**The OIDC row catches a client stuck on a dead refresh token**, which nothing else notices: the container stays healthy and its monitor green, and the only trace is a 400 on `/api/oidc/token` every few minutes. The alert carries the client IP, the endpoint and the reason, with the RFC 6749 preamble of `invalid_grant` stripped; there is no username, since Authelia resolves no subject for a rejected grant.

**Noise control.** Identical events inside a window collapse into one alert; suppressed events go to the journal. A failed publish is not remembered, so the next occurrence retries, and it holds off further publishes so a hanging ntfy does not stall the watcher. Override with `sudo systemctl edit pi-pcloud-authelia-ntfy.service` (`[Service] Environment=…`):

| Variable | Default | What it sets |
|----------|---------|--------------|
| `AUTHELIA_NTFY_DEDUPE_WINDOW` | 60 s | Window for login events, keyed on (kind, user, IP) |
| `AUTHELIA_NTFY_OIDC_DEDUPE_WINDOW` | 3600 s | Window for rejected grants, keyed on (IP, reason): a client on a dead token retries for days |
| `AUTHELIA_NTFY_SEEN_MAX` | 32 | Keys remembered per family, so two failing clients do not alternate and re-notify |
| `AUTHELIA_NTFY_PUBLISH_RETRY_DELAY` | 60 s | Hold-off after a failed publish |

**Credentials.** The `authelia` ntfy user has `rw` on `security` only. The watcher reads its password from `config/ntfy/ntfy.env` at publish time, so `make rotate-password` needs no restart, and passes it to curl on stdin, never on the command line.

## Dockhand container events

`scripts/dockhand-oidc-bootstrap.py` creates an Apprise channel, **Dockhand ntfy**, on the local Docker environment, publishing to `monitoring` as the `dockhand` ntfy user. It carries one event type, `container_oom`, which Uptime Kuma cannot see. `container_unhealthy` is left off: it would push per container on the first failed probe, outside Kuma's retries and grouping; Kuma itself is covered by [the watchdog](#who-watches-uptime-kuma).

Dockhand's daily image-update check skips the images built from a `config/*/Dockerfile` (`:local`), through a `dockhand.update=false` label, since no registry holds them; `tests/compose-invariants.py` fails a built service that lacks it.

## Backups

Backrest's plans, the database hooks, the recovery kit and the restore procedure: [Backups & restore](BACKUP.md).

## Logs

Container logs go to journald through the compose `logging` driver, tagged with the container name:

```bash
make logs                          # follow everything
docker compose logs -f <service>   # one service
journalctl -t pi-traefik           # same lines, survives container recreation
```

The journal is persistent and capped at 1 GB: `make install-system` installs `config/journald/pi-pcloud.conf` as `/etc/systemd/journald.conf.d/pi-pcloud.conf`, overriding Raspberry Pi OS's RAM-only default, which this stack fills in about a day and a half. Once the cap is reached the oldest entries go first; `journalctl --disk-usage` shows what is held. `docker logs` and `docker compose logs` read only the current container: after an update, the previous one's lines are under `journalctl -t`.

`socket-proxy` logs from `notice` up, so neither the requests it serves nor those it refuses are recorded: at its default level, Traefik re-inspecting every container on each start or stop writes half of the journal's lines.

Traefik also writes a JSON access log to the journal, one object per request with `ClientAddr`, `RequestHost`, `RouterName` and `DownstreamStatus`. It is the only record of a request a middleware rejected before any backend, which makes an allowlist 403 attributable ([Troubleshooting → Access](TROUBLESHOOTING.md#access)), and the chattiest log source if the cap starts biting:

```bash
journalctl -t pi-traefik -n 200 | grep '"DownstreamStatus":403'
```
