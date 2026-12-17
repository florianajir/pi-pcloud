# Architecture

One Raspberry Pi, one Docker Compose file, one systemd unit. Traefik is the only way in from the internet; everything else is reachable only from the LAN, the tailnet, or another container.

## The shape of it

```mermaid
flowchart LR
  Internet((Internet))
  Cloudflare[Cloudflare DNS]
  LAN[Home LAN clients]
  VPN[VPN clients]

  subgraph Pi["Raspberry Pi — Docker Compose"]
    DDNS[ddns-updater]
    Traefik[traefik]
    Tailscale[tailscale]
    Headscale[headscale]

    subgraph Apps["Routed services"]
      A1["nextcloud · immich · vaultwarden\nn8n · ntfy · kavita"]
      A2["prowlarr · lidarr\nqbittorrent · kapowarr (via gluetun)"]
      A3["open-webui · agentgateway\nbeszel · uptime-kuma · grafana\nhomepage · dockhand · backrest"]
      Authelia[authelia]
    end

    subgraph Internal["Not routed"]
      Postgres[(postgres)]
      Redis[(redis)]
      LLDAP[(lldap)]
      PiholeDNS[(pihole + unbound)]
      AI["llama-cpp · piper\nparakeet · system-tools"]
      Prometheus[(prometheus)]
    end
  end

  Internet -->|HTTPS 443| Traefik
  Cloudflare <-->|record updates| DDNS
  Traefik --> A1 & A2 & A3
  Traefik -->|forward-auth| Authelia
  A1 & A3 -->|OIDC| Authelia
  Authelia --> LLDAP & Postgres & Redis
  A1 & A3 --> Postgres & Redis
  A3 --> AI
  Prometheus -.->|scrapes /metrics| A1 & A3 & Traefik & Authelia & AI
  LAN -->|DNS 53| PiholeDNS
  VPN <-->|WireGuard| Tailscale
  Tailscale <--> Headscale
```

Every routed service follows the same path: TLS at Traefik, then the `lan` IP allowlist, then either forward-auth to Authelia or the service's own OIDC login. The rules per service are in [Security](SECURITY.md#per-service-protection).

## What each service is for

| Service | Purpose | Reached by |
|---------|---------|------------|
| **Traefik** | Reverse proxy, TLS termination, middleware chains | the internet, on 443 |
| **ddns-updater** | Keeps the Cloudflare records pointed at your public IP | Cloudflare API |
| **socket-proxy** | Read-only filter in front of the Docker API: container lists, inspects and events, nothing else — see [Security](SECURITY.md#the-docker-socket) | Traefik, Homepage, Uptime Kuma |
| **Authelia** | SSO portal, OIDC provider, forward-auth backend | all users |
| **LLDAP** | The user and group directory — one source of truth | Authelia, Nextcloud, Dockhand |
| **PostgreSQL** | Database for Nextcloud, Immich, Authelia, LLDAP, Vaultwarden, Open WebUI, FreshRSS, Forgejo, Paperless-ngx | app containers |
| **Redis (Valkey)** | Session store and cache, password-protected — see [Security](SECURITY.md#the-shared-redis-is-authenticated) | Authelia, Immich, Nextcloud, AIOMetadata, Paperless-ngx |
| **Pi-hole** | Ad blocking, local DNS for `*.<HOST_NAME>` | LAN and VPN clients |
| **Unbound** | Recursive resolver — walks the delegation tree itself | Pi-hole only |
| **Headscale** | Self-hosted Tailscale control plane | VPN clients, from anywhere |
| **Headplane** | Web UI for Headscale | admins, LAN-only + 2FA |
| **Tailscale** | The Pi's own VPN node; advertises the LAN and an exit node | your devices |
| **Nextcloud** | Files, sharing, collaboration | users |
| **Immich** | Photo and video library with ML tagging | users |
| **Paperless-ngx** | Document archive: OCRs what it imports (French and English by default), indexes the text for full-text search and files each original as `<year>/<correspondent>/<title>`. Webserver, consumer, task worker and scheduler in one container; Celery's broker on Redis database 2 | users, its mobile apps and the assistant's document search through the API |
| **immich-machine-learning** | Immich's ML worker: face recognition, text recognition (OCR) and multilingual CLIP search (`ViT-B-16-SigLIP2__webli`, set in `config/immich/config.yaml`) | Immich only |
| **Vaultwarden** | Bitwarden-compatible password manager | Bitwarden clients |
| **n8n** | Workflow automation | users |
| **n8n-runners** | Isolated task runner that executes n8n Code nodes | n8n only |
| **ntfy** | Push notifications | the other services |
| **Kavita** | Comics, manga and ebook reader | users, and OPDS clients |
| **Gluetun** | VPN gateway; owns the network namespace for qBittorrent and Kapowarr | those two |
| **qBittorrent** | Torrent client, all traffic through Gluetun | users |
| **Prowlarr** | Indexer manager | users |
| **Kapowarr** | Comics and manga manager; feeds the Kavita libraries | users |
| **Shelfmark** | Book and audiobook search; files what it downloads into the Kavita Books library | users |
| **Audiobookshelf** | Audiobook player for `download/audiobooks/`, with Audible metadata matching and progress sync | users |
| **Lidarr** | Music manager: follows artists, searches the indexers Prowlarr syncs to it for their albums, new releases included, and imports what qBittorrent downloads into `download/music/` | users |
| **Navidrome** | Music server for `download/music/` and `download/youtube-music/`: web player, per-account playlists, favourites and play counts, and the Subsonic API the mobile apps speak | users, and Subsonic clients |
| **Trackhop** | Playlist sync: copies each person's streaming playlists (YouTube Music and others) into their Navidrome account on a schedule, and lists the songs the library lacks, for Lidarr | users, one Trackhop each |
| **yubal** | YouTube Music downloader: follows playlists and downloads their new songs every night, one file per song, into `download/youtube-music/` | users |
| **FreshRSS** | RSS/Atom reader; per-account subscriptions and read state in Postgres, refreshed by its own cron | users, and Google Reader API clients |
| **SearXNG** | Metasearch: forwards a query to many upstream search engines and merges the answers; keeps no index and no accounts | users (browser and Homepage), and Open WebUI's web search |
| **Maigret** | Username search: checks which of thousands of sites hold an account under a name, and reports the profiles it finds as a graph and as HTML, PDF, CSV and JSON files. Searches, reports and saved settings live on a tmpfs and are gone after a restart. A weekly check sends each chat user the breaches and accounts found for their email address ([details](AI.md#the-weekly-check)) | admins (LAN-only + 2FA), and the assistant's `maigret_search` |
| **Trilium** | Personal knowledge base: a single-owner note tree in SQLite, edited in the browser | the owner, plus the Web Clipper and ETAPI scripts |
| **Forgejo** | Git forge: repositories, issues, pull requests and releases. Repositories and LFS objects on disk, everything else in Postgres. Clones and pushes over **HTTPS only** — git-over-SSH is off, because it would need a published host port and `:22` is the Pi's own sshd | users, in a browser and over `git`/`/api/v1` with a personal access token |
| **Tuwunel** | Matrix homeserver for the family chat, on an embedded RocksDB — no Postgres, no Redis. Federation off: nobody outside this server can join a room or send to one. Accounts come from LLDAP through Authelia on the first sign-in, and the first one becomes the server admin. Also the OAuth server Element X signs in through (next-gen auth), which it brokers to Authelia | Element Web and Element X, over `chat.<HOST_NAME>/_matrix` |
| **Element Web** | Browser client for Tuwunel, served from `chat.<HOST_NAME>`. Static files and a `config.json` rendered by `scripts/element-pre-start.sh`: integration managers, identity server, guests and account deactivation off; calls through its built-in Element Call only | users, in a browser |
| **LiveKit** | The SFU that relays call audio and video (MatrixRTC, the Element Call built into Element X and Element Web). Tuwunel issues its tokens (native mode, no lk-jwt-service) and receives its webhooks; it keeps no state | Element X and Element Web, signalling over `livekit.<HOST_NAME>` and media on `7881/tcp` and `7882/udp` |
| **changedetection.io** | Watches web pages and notifies on what changed; keeps its own compressed snapshot history and publishes an RSS feed of the diffs | users, and the ntfy `watches` topic |
| **AIOStreams** | Stremio super-addon: fans a title out to upstream addons and the debrid service, then filters and ranks the results (its "SEL" expressions). Streams only — it serves no catalogue. `scripts/aiostreams-pre-start.sh` points its built-in Prowlarr scraper at the stack's own Prowlarr, so whatever indexers you add there reach Stremio's result lists, including ones no public addon covers | users, through Stremio |
| **AIOMetadata** | The other half: catalogs and metadata for Stremio (TMDB/TVDB/MAL/MDBList), with its own artwork proxy and disk cache. Installed alongside AIOStreams, not inside it | users, through Stremio |
| **StremThru** | Two features only. **SideKick** edits the Stremio addon collection — reorder, enable or disable part of an addon — which Stremio's own UI cannot do, and which is what puts AIOMetadata in front of Cinemeta. **Torz** is a stream source for AIOStreams, contributing the DebridMediaManager hashlists and the torrent database shared between StremThru instances — neither of which AIOStreams' other scrapers nor the stack's Prowlarr indexes. Every other feature is off: `STREMTHRU_FEATURE` is an allowlist | the owner in a browser, and AIOStreams server-side |
| **Open WebUI** | AI chat frontend, on the local model by default — see [AI](AI.md) | users |
| **Agentgateway** | LLM and MCP gateway in front of llama.cpp and the cloud providers (Gemini, Groq, OpenRouter): one OpenAI-compatible endpoint, one MCP endpoint, virtual keys and token rate limits | Open WebUI, and any API or MCP client |
| **OpenClaw** | The family assistant, `@assistant` in the Matrix chat: one agent per LLDAP account plus a shared agent in a family room, thinking through agentgateway's `/assistant/v1` route. No tool that executes, browses or fetches, and no network that leads out; it searches through SearXNG, sets reminders, works in each person's own Nextcloud files, calendars and contacts, finds their photos in Immich and sends them their photos of a year ago, searches their Paperless-ngx documents, reads the server's status from system-tools, hears voice notes through Parakeet and answers them aloud through Piper — see [AI](AI.md#the-family-assistant-openclaw) | family members, in an encrypted DM or the family room; admins (LAN-only + 2FA) in its Control UI |
| **llama.cpp / Piper / Parakeet / system-tools** | Inference, TTS, STT and the host-status tool | Agentgateway, Open WebUI, and OpenClaw for system-tools, Parakeet and Piper |
| **Homepage** | Dashboard with live widgets | users |
| **Beszel** | Hardware metrics and threshold alerts | admins |
| **beszel-agent** | Host-side collector, opens a WebSocket *to* the Beszel hub through Traefik | Beszel only |
| **Uptime Kuma** | Service and route monitoring | admins |
| **Prometheus** | Scrapes the /metrics endpoints the stack already serves, receives the metrics OpenClaw pushes, and keeps 90 days of them. No UI and no Traefik router — Grafana is the only reader | Grafana, OpenClaw |
| **Grafana** | The dashboards over Prometheus, and over the APIs of Headscale, Immich, Kavita, Audiobookshelf, Paperless-ngx and AIOStreams: LLM spend and tokens, Traefik request rates, Authelia outcomes, service queues, tailnet nodes, library sizes | admins, 2FA |
| **Dockhand** | Container management UI | admins, 2FA |
| **Backrest** | Nightly restic backups | S3 |

## Network isolation

Containers only share a network when they have to talk:

```mermaid
flowchart TB
    subgraph ingress6_net["ingress6 — 172.30.15.0/24 + fd00:30:15::/64"]
        TraefikV6["traefik (::250) — the only IPv6 address in the stack"]
    end
    subgraph frontend["frontend — 172.30.11.0/24, IPv4 only"]
        Traefik["traefik (.250)"]
        Services["every routed service"]
        Gluetun["gluetun + qbittorrent,\nkapowarr\n(shared namespace)"]
    end
    subgraph auth["auth — internal"]
        AutheliaB[authelia] --- LLDAP[lldap]
        AutheliaB --- PG_Auth[(postgres)]
        AutheliaB --- Redis_Auth[(redis)]
    end
    subgraph app["nextcloud · immich · ai · vault · rss · ntfy — internal"]
        App["each app + only its own backends"]
    end
    subgraph dns["dns_internal — 172.30.53.0/24, no gateway"]
        PH[pihole] --> UB[unbound]
    end
    subgraph lan_net["lan — macvlan on the physical LAN"]
        PH_LAN["pihole's own LAN IP"]
    end

    TraefikV6 -.->|same container| Traefik
    Traefik --> Services
    Traefik -->|forward-auth| AutheliaB
    Services --> App
```

The effect: a compromised app container cannot query Unbound directly, cannot reach LLDAP, and cannot see another app's database traffic. `frontend` stays IPv4-only for a related reason: an IPv6 subnet there would give gluetun a global-egress address, and the two containers sharing its namespace would leave the tunnel — so Traefik carries the stack's only IPv6 address, on a network of its own. The full table of networks, subnets and members is in [Networking](NETWORKING.md#network-isolation).

## Where the data is

```
pi-pcloud/
├── .env                # your configuration and secrets
├── compose.yaml        # include:, plus every network and volume
├── compose/            # the services, one file per domain
├── Makefile            # the commands
├── scripts/            # pre-start, bootstrap and OIDC-wiring hooks
├── config/             # per-service configuration templates
└── docs/
```

`compose.yaml` declares no service of its own: it `include:`s the eight domain files under `compose/` — `compose-core.yaml`, `compose-identity.yaml`, `compose-network.yaml`, `compose-cloud.yaml`, `compose-media.yaml`, `compose-knowledge.yaml`, `compose-ai.yaml`, `compose-monitoring.yaml`. Every command runs against the project root; a file under `compose/` is not startable on its own. Networks, volumes and the `x-cpu-prio-*` / `x-oom-score-*` / `x-healthcheck-*` tiers are defined in the root file. YAML anchors do not cross files, so each domain file repeats the tiers it uses. Every healthcheck tier shares one start window, `x-healthcheck-start-period` (300 s), sized to the slowest service of a cold boot of the whole stack on the Pi (about 4 min): Docker probes every 5 s inside it but only every `interval` after it, and Traefik routes to a container only once it is healthy. The first passing probe closes the window, and `tests/compose-invariants.py` refuses a shorter one.

Traefik is the exception to `config/` — it has no config directory, being driven entirely by CLI flags and Docker labels in `compose/compose-core.yaml`.

Persistent state is split deliberately:

| Where | What | Why |
|-------|------|-----|
| `${DATA_LOCATION}` (default `./data`) | `nextcloud`, `immich`, `authelia-config`, `lldap`, `vaultwarden`, `uptime-kuma`, `backrest`, `download`, `comics`, `manga`, `n8n`, `open-webui`, `agentgateway`, … | Anything you would miss, sized for media. Backrest mounts most of it read-only |
| `${POSTGRES_DATA_LOCATION}` (defaults to `${DATA_LOCATION}`) | `postgres18` — the cluster shared by Immich, Nextcloud, Authelia, lldap, Open WebUI, Vaultwarden, FreshRSS, Forgejo and Paperless-ngx | **Point this at solid-state storage.** ~1 GB, and the only thing here that suffers from sharing a spindle with media I/O. See below |
| Named Docker volumes | Pi-hole, Redis, Headscale, Beszel, ntfy, Kavita config, Tuwunel (database, media, backups), OpenClaw state, llama.cpp weights, Prometheus TSDB, Grafana, … | Smaller state, and the write-heavy or regenerable state that belongs on the fast root filesystem rather than in backups |

`DATA_LOCATION` is usually the largest disk available, which on a Pi is usually an external USB one. That is the right home for originals and downloads and the wrong home for a database: a rotational disk serves random reads at tens of IOPS, and consumer USB-SATA bridges commonly acknowledge a flush before the data reaches the platter, which is a corrupt cluster after a power cut rather than a slow one. `POSTGRES_DATA_LOCATION` exists so the cluster can sit on the root NVMe while the media stays on the big disk. Postgres writes a few hundred MB a day there, so the flash wear it adds is immaterial.

The `ghcr.io/immich-app/postgres` image also ships two tuning profiles selected by `DB_STORAGE_TYPE`, and it **defaults to `SSD`** — which sets `effective_io_concurrency=200` and `random_page_cost=1.2`. If you leave the cluster on a rotational `DATA_LOCATION`, set `DB_STORAGE_TYPE: HDD` on the postgres service in `compose/compose-core.yaml`; the defaults model a random read as ~90x cheaper than that disk can deliver.

### The reading libraries

Two readers, split by medium: Kavita for anything paged, Audiobookshelf for anything
listened to. Kavita has no audiobook library type at all, and Audiobookshelf reads only
audio — so neither is a subset of the other and both point at their own folders.

Kavita gets one library per kind of content, because the library *type* decides how it
parses filenames and how it reads: right-to-left for manga, a comic parser for issues,
a text reader for epub/pdf. Each library therefore needs its own folder.

| Kavita library | Type | Reads | Filled by |
|----------------|------|-------|-----------|
| Comics | ComicVine | `comics/` + `download/comics/` | Kapowarr (root folder) and the `comics` qBittorrent category |
| Manga | Manga | `manga/` + `download/manga/` | Kapowarr (second root folder) and the `manga` qBittorrent category |
| Books | Book | `download/books/` | the `books` qBittorrent category, and Shelfmark's imports |
| Magazines | Comic | `download/magazines/` | the `magazines` qBittorrent category |

Comics and Manga each pair a Kapowarr root folder with a `download/` one because
Kapowarr *owns* its roots: it moves files inside them with copy-then-delete, which
races a torrent seeding from the same tree. A hand-grabbed issue therefore goes to
`download/comics/`, which Kapowarr never touches, and Kavita reads both folders as one
library — so the parser, the metadata provider and the OIDC library grant are shared.

Magazines is a Comic library because Kavita has no magazine type, and the comic parser
groups issues by the `<title> <number>` in their filename. An issue must therefore be
named `<Series> <NNN>.pdf` to join its series; the folder name is not used. Embedded
metadata is switched off for this library only: a PDF's `/Title` would otherwise beat the
filename, and repackaged issues carry a layout file name, a URL or "Untitled" there.
Details in `scripts/kavita-library-bootstrap.sh`.

Everything else under `download/` stays invisible to Kavita, which matters because
Kavita indexes *every* subfolder of a folder it is given — point it at the download
root and a software torrent's installer tree becomes a list of series.

| Path | Written by | Read by Kavita |
|------|-----------|----------------|
| `download/manga/`, `download/comics/`, `download/books/`, `download/magazines/` | the matching qBittorrent category | yes |
| `download/audiobooks/` | the `audiobooks` qBittorrent category, and Shelfmark (`DESTINATION_AUDIOBOOK`); read by **Audiobookshelf**, not Kavita | no |
| `download/shelfmark/` | qBittorrent's `shelfmark` and `shelfmark-audiobooks` categories, where Shelfmark's own grabs land before import | no |
| `download/music/` | Lidarr's imports; read by **Navidrome**, not Kavita | no |
| `download/youtube-music/` | yubal; read by **Navidrome**, not Kavita | no |
| `download/lidarr/` | qBittorrent's `lidarr` category, where Lidarr's grabs land before import | no |
| `download/prowlarr/` | qBittorrent's `prowlarr` category (Prowlarr's default) | no |
| `download/incomplete/` | qBittorrent's temp path | no |
| `download/` (root) | torrents added by hand with no category — nothing indexes it | no |

### qBittorrent categories

The category is the whole routing decision: its save path is the destination, so it is
also what to pick when adding a torrent by hand. `LIBRARY_CATEGORIES` in
`scripts/qbittorrent-bootstrap.sh` owns the list, `QB_CATEGORY_MAP` in
`scripts/prowlarr-bootstrap.sh` the category ids Prowlarr maps onto it. The mapped rows
are in the map's order, which matters (below).

| Category | Save path | Destination | Prowlarr ids |
|----------|-----------|-------------|--------------|
| `comics` | `download/comics/` | Kavita, **Comics** | tracker-specific ids only |
| `manga` | `download/manga/` | Kavita, **Manga** | 7030 + tracker-specific ids |
| `audiobooks` | `download/audiobooks/` | **Audiobookshelf** | 3030 + tracker-specific ids |
| `magazines` | `download/magazines/` | Kavita, **Magazines** | 7010 + tracker-specific ids |
| `books` | `download/books/` | Kavita, **Books** | 7000, 7020, 7040, 7050, 7060 |
| `shelfmark` | `download/shelfmark/` | staging — Shelfmark imports it | — |
| `shelfmark-audiobooks` | `download/shelfmark/` | staging, same folder; a label so the list distinguishes the two | — |
| `lidarr` | `download/lidarr/` | staging — Lidarr imports it into `download/music/` | — (Lidarr sets it on its own grabs) |
| `prowlarr` | `download/prowlarr/` | nothing; Prowlarr's fallback for unmapped ids | — |

Prowlarr picks the client category from the release's category ids, and a release that
matches no mapping falls through to `prowlarr`. **newznab has no manga category**: manga
and comics both ship as 7030 `Books/Comics`, so 7030 goes to `manga` and an ambiguous
comic lands there too. 7010 `Books/Mags` gets its own destination and the remaining Books
subcategories go to `books`. Audiobooks are 3030 `Audio/Audiobook`, a sibling of the
music ids rather than a Books subcategory, so 3010 MP3 and 3040 Lossless still fall
through. Some indexers also send their own tracker category ids next to the newznab
ones; where those tell comics, manga or audiobooks apart better than the newznab id
does, they are mapped too — see `QB_CATEGORY_MAP`.

`books` also claims **7000**, the bare Books parent, which says nothing about *which*
kind of book. It has to: some indexers declare no Books subcategory at all, and without
it their book grabs would land in the `prowlarr` folder nothing indexes. Wrong library
beats invisible.

**The order of the mappings is load-bearing, and `books` must stay last.** Prowlarr
takes the first mapping in list order whose ids intersect the release's, not the most
specific one. A release can carry the 7000 parent beside its specific id, so anything
listed below `books` would never be reached.

Two more rules:

- **`comics` has no newznab id.** It shares 7030 with manga, so only an indexer's own
  comic id routes there; otherwise the category is hand-pick only — which is its
  purpose, as the fallback for issues Kapowarr cannot find. `magazines` is in a similar
  position: only releases an indexer tags as 7010 reach it automatically.
- **The staging categories are not destinations.** Shelfmark post-processes only
  torrents belonging to one of its own tasks, so a torrent added there by hand
  downloads and then sits forever. Shelfmark routes by the task's content type, not by
  category, which is why the two staging categories can share one folder.

A grab that lands in the wrong category is recoverable rather than lost: qBittorrent has
`category_changed_tmm_enabled` on, so changing a torrent's category relocates its files
to the new save path — provided the torrent is in Automatic Torrent Management mode,
which Prowlarr's grabs are and Shelfmark's are not (it passes an explicit save path,
which forces Manual).

These paths are set in several places that must agree, all provisioned by the stack: the
`kavita` volumes in `compose/compose-media.yaml`, `DESIRED_LIBRARIES` in
`scripts/kavita-library-bootstrap.sh`, `LIBRARY_CATEGORIES` in
`scripts/qbittorrent-bootstrap.sh`, `QB_CATEGORY_MAP` in
`scripts/prowlarr-bootstrap.sh`, `ROOT_FOLDERS` in `scripts/kapowarr-bootstrap.py`,
`INGEST_DIR` and `DESTINATION_AUDIOBOOK` on the `shelfmark` service,
`LIBRARY_PATH` in `scripts/audiobookshelf-bootstrap.sh`, and `ROOT_FOLDER` in
`scripts/lidarr-bootstrap.py` with the `navidrome` volumes.

### Shelfmark

Shelfmark is the manual half of that: you search, it fetches. Torrents go out through
the same qBittorrent instance (so through the VPN) under its own `shelfmark` category,
and Shelfmark then files the finished book as `download/books/<Author>/<Title> (<Year>)`,
where Kavita already looks — always in a subfolder, since Kavita skips a file loose at
its library root. Its grabs are saved outside that folder so Kavita indexes the
imported book and not the torrent's directory tree.

Each import then runs `config/shelfmark/epub-metadata-hook.py` (Shelfmark's
`CUSTOM_SCRIPT`, fed the task as JSON), which rewrites the EPUB's metadata into the shape
Kavita's Book library reads. Kavita groups books only on `calibre:series` +
`calibre:series_index` (or the EPUB 3 collection pair), and treats every comma in
`dc:creator` as a separator between two people, so a pack whose tomes each spell the
series differently, or name the author "Last, First", lands as a pile of one-book series
and phantom authors. The hook:

- gives every book of a pack the series spelling most of them declare, with the index
  each one declares or carries in its title (`Series T2 - …`, `Series (Tome 12)`) or, failing
  that, in its file name inside the torrent;
- strips that series prefix from the title;
- turns `Last, First` into the author Shelfmark downloaded, adds a missing author, and swaps a
  title and author that are the wrong way round.

It uses nothing but the download itself and the book picked in Shelfmark: the metadata
providers Shelfmark ships answer French titles with English series names, or another book
entirely. When the evidence does not agree (a pack of unrelated books, two tomes claiming
one index) it leaves the file alone. It never touches a hardlinked file, which is the
seeding torrent's own data, and it always exits 0, since a failing hook fails the whole
download. Its output is in Shelfmark's debug log, prefixed `epub-metadata:`.

Shelfmark sits on `frontend`, not in gluetun's namespace, so it does not join the set of
routers that disappear when gluetun goes unhealthy. Its outbound traffic still egresses
through the tunnel, via gluetun's internal HTTP proxy (`HTTPPROXY=on`, port `8888`), set
in Shelfmark's `plugins/network.json` (Settings → Network). Shelfmark applies that proxy
to everything it sends: metadata lookups, the bypasser and the direct downloads. Docker
service names (Prowlarr, ntfy, qBittorrent) go direct, and so does every
host in its No Proxy list. `auth.<HOST_NAME>` is listed there by name, so the OIDC login
reaches Authelia directly. A `*.<HOST_NAME>` pattern would not cover it: Shelfmark saves
it back as `.<HOST_NAME>`, which its own matcher no longer applies to subdomains. A
gluetun outage therefore costs you book search and direct downloads, but not login.
The proxy is addressed as `gluetun.docker`, an
alias `compose/compose-media.yaml` adds because Shelfmark's bundled bypasser rejects a
proxy host with no dot in it.

The dependency is soft: Shelfmark is **not** in gluetun's profile list, so enabling it
does not force a VPN container on an install that only wants Prowlarr-backed search.
`scripts/shelfmark-settings-bootstrap.sh` configures the proxy only when gluetun is part
of the current selection (`docker compose config --services`, not whether it is
running); otherwise it unwinds its own proxy setting and says so in the start log. A
proxy set by hand is left alone.

### Audiobookshelf

Audiobookshelf mounts `download/audiobooks/` read-only as `/audiobooks` — the folder
Shelfmark files audiobooks into — and adds the listening half: progress sync across
devices, and Audible metadata matching, the only source in the stack carrying narrator,
runtime and chapters. The Audible storefront is regional, so
`scripts/audiobookshelf-bootstrap.sh` picks the provider from `DEFAULT_LANGUAGE`.

None of its configuration can come from the environment or a config file — server
settings live only in its SQLite database — so that bootstrap drives the admin API
instead, and creates the root account first to have anything to authenticate with.
Three consequences:

- **The root account *is* the SSO account.** The bootstrap gives it `EMAIL` and sets
  `authOpenIDMatchExistingBy: email`, so signing in through Authelia lands on the admin
  rather than on a second, plain-user account.
- **Local login is off** (`authActiveAuthMethods: ["openid"]`), so the shared `PASSWORD`
  is not a second door into a service that holds everyone's listening history — the
  same stance as Shelfmark, Dockhand and Beszel. It is gated on the bootstrap first
  minting itself an API key, stored at
  `${DATA_LOCATION}/audiobookshelf/config/pi-web-api-key`, because with `local` disabled
  `/login` stops answering altogether (500, not 401) and the API is the only way back
  in. `audiobookshelf-bootstrap.sh`, `homepage-widgets-bootstrap.sh` and
  `rotate-password.sh` all use that key, and it sits inside the `/config` directory
  Backrest snapshots. Every client can do OIDC, which is why this is safe here and
  would not be for Kavita's OPDS readers: the mobile apps get their own redirect URI
  (`/auth/openid/mobile-redirect`), which Audiobookshelf bounces to
  `audiobookshelf://oauth` itself.
- **The client asks for no `groups` scope.** Audiobookshelf reads the group claim as a
  *role* and denies any login whose groups contain none of `admin`/`user`/`guest`.

Podcasts are deliberately not offered. Audiobookshelf downloads episodes *into* the
library folder, and its own mount of that folder is `:ro`, so a podcast library would
fail with `EROFS` on its first fetch. It would need a writable mount of its own, which
nothing in the download chain feeds.

### Music: Lidarr and Navidrome

Lidarr fetches, Navidrome plays. Lidarr follows artists and searches for their albums,
then for each new release, unless an artist's "Monitor New Albums" is turned off.
`scripts/lidarr-bootstrap.py` registers it in Prowlarr, which then syncs it every
indexer, and gives it the stack's qBittorrent, so its torrents go through the VPN under
the `lidarr` category. Its root folder, `download/music/`, sits on the same `/downloads`
mount as that category's folder, so an import hardlinks a file the torrent still seeds
instead of copying it.

- **Lidarr has no login of its own.** `LIDARR__AUTH__METHOD=External` leaves sign-in to
  Authelia at Traefik, as for Prowlarr and Kapowarr. Its API key comes in through
  `LIDARR__AUTH__APIKEY`, which `scripts/lidarr-pre-start.sh` generates into an env
  file under `config/lidarr/`, so the bootstrap, the Homepage widget and Prowlarr all
  have it before Lidarr first starts.
- **Every artist search and album list comes from Lidarr's metadata server**, which
  the Lidarr project runs. While it is down, adding an artist fails; the library and
  Navidrome are unaffected.
- **Navidrome keeps its own accounts.** It has no OIDC, and the Subsonic apps sign in
  with a username and a password or an OpenSubsonic API key, which no portal can stand
  in front of, so its router carries `lan@docker` only. Reverse-proxy authentication
  (`ExtAuth`) stays off: Traefik forwards a client's own `Remote-User` header, and
  Navidrome would trust it from the proxy's address.
- **The first admin is `ADMIN_USER` with `PASSWORD`**, created by
  `scripts/navidrome-bootstrap.py` on the first start; `make rotate-password-full` keeps
  it in step. Navidrome is routed before that post-start hook runs: if someone on the
  LAN claims the first-run page in between, the hook fails because `ADMIN_USER` cannot
  sign in. Family members get accounts from that admin, in the UI.
- **Navidrome reads `download/music/` and `download/youtube-music/` read-only**, as
  `/music/lidarr` and `/music/youtube`, and picks each new file up through its file
  watcher, with no scheduled scan. It imports no M3U file: Trackhop makes each person's
  playlists, and yubal's would come back as duplicates owned by the admin.

The music itself is not backed up. Backrest keeps Lidarr's database (the artists
followed and their albums, from which Lidarr can fetch the library again),
Navidrome's (accounts, playlists, favourites, play counts), Trackhop's data and the
playlists yubal follows, from which it downloads the songs again.

### Playlist sync: Trackhop

Trackhop copies a streaming playlist into a Navidrome account on a schedule. A song the
library lacks goes on its "missing" list; it joins the playlist at the first sync after
yubal downloads it or Lidarr imports its album.

- **One Trackhop per person.** With `SONGPORT_MULTIUSER=true`, the admin (`ADMIN_USER`
  with `PASSWORD`) adds the others from its Users page, and each person connects their
  own streaming and Navidrome accounts and sees only their own syncs. It has no OIDC,
  so its router carries `lan@docker` only. `make rotate-password-full` recreates it for
  the admin's new password; the others choose theirs.
- **Each person chooses what goes to Lidarr**, from the missing list: automatic sending
  stays off, because Lidarr fetches whole albums. Trackhop looks each song up on
  MusicBrainz and asks Lidarr for the single or the album that holds it, not the artist's
  discography, and adds an artist Lidarr lacks with "Monitor New Albums" off. Lidarr's
  Standard metadata profile has no singles, so it is the album.
- **`scripts/trackhop-bootstrap.py` links each person's Trackhop to Lidarr**, and turns off
  the update check. It reads their settings with the `trackhop` command, and saves the
  Lidarr key through the API from inside the container, with curl's options on stdin:
  the command takes values as arguments, which Docker's events repeat. Neither that
  command nor the API lists the people, so the hook reads their folders under
  `data/trackhop/users/`: someone added later is linked at the next start, or by
  `make enable trackhop`. A person whose "API and command line" permission is unticked
  is skipped with a warning. Trackhop sends a saved Lidarr key only to the address it
  was saved with, and never shows it again.
- **YouTube Music goes through Google's YouTube Data API**, with a Google OAuth client
  each person creates for their own account. Trackhop's cookie-based connectors also
  reach it, but those cookies give full access to the Google account.

### Song downloads: yubal

yubal follows YouTube Music playlists and, every night at midnight, downloads the songs
added since, one file per song, tagged with YouTube Music's artist, album and year, into
`download/youtube-music/`. Navidrome picks them up, and Trackhop's next sync puts them in
each person's playlist. Lidarr, which fetches whole albums, is for the albums wanted complete.

- **Out of Lidarr's root folder.** Lidarr rescans `download/music/` every day and claims
  the files it recognises as its own; Navidrome mounts the two folders side by side
  instead.
- **Lossy, from YouTube**: Opus at about 128 kbps, some 3 MB a song, stored once however
  many playlists hold it. Plain YouTube videos in a playlist (live sets, clips, uploads)
  are downloaded too, into `_Unofficial/`.
- **No cookies.** Without a Google sign-in, yubal reads public and unlisted playlists
  only: neither private ones nor Liked Music. Cookies would open the whole Google account
  to it, and Google may block an account used that way.
- **No accounts of its own**: anyone who passes Authelia (`one_factor`) can follow or drop
  a playlist, and every playlist fills the shared library.
- **A download job stops after 30 minutes**, about 140 songs; the next night resumes where
  it stopped, so a large playlist's first download spreads over several nights.

### Kapowarr folder naming

Kapowarr's `volume_folder_naming` is deliberately flat (`{series_name} ({year})`, no
volume subfolder): Kavita's ComicVine parser takes the series name from the deepest
folder below the scan root, so any intermediate folder makes every series come out
named `Volume 01`.

### Nextcloud's configuration

`config/nextcloud/custom.config.php` is bind-mounted into Nextcloud's config directory,
which makes that directory non-empty before the image's entrypoint looks at it, so the
image no longer seeds its own `*.config.php` files there (Redis with its password, the
`custom_apps` path, SMTP). The *pre-installation* hook
`config/nextcloud/hooks/pre-installation/10-seed-config.sh` copies the ones missing, on a
fresh install only.

### The libraries in Nextcloud

The libraries are also mounted into Nextcloud as `files_external` mounts (`Comics`,
`Manga`, `Books` and `Audiobooks`, alongside `Downloads`), so any file can get a public
share link the way Immich does for photos — and so Nextcloud is where the tree gets
**organised**: renamed, moved between libraries, deleted. Audiobooks are in both places
on purpose: Nextcloud shares the file, Audiobookshelf plays it and keeps your position.
The mounts are created by `config/nextcloud/hooks/post-installation/20-external-storage.sh`,
a *post-installation* hook, so it does not fire again on an existing Nextcloud when a
mount is added to its list. It is idempotent and can be re-run by hand:

```bash
docker exec -u www-data pi-nextcloud sh /docker-entrypoint-hooks.d/post-installation/20-external-storage.sh
```

### Paperless documents in Nextcloud

The same hook adds two mounts for Paperless-ngx, for the `admin` group like the others:

| Mount | Path | Access |
|-------|------|--------|
| `Paperless` | `paperless/media/documents/originals` | read-only, in the bind and as a mount option |
| `Paperless inbox` | `paperless/consume` | read-write, through the same uid 33 ACL as the libraries |

Paperless owns its originals: it renames and moves one when its title, correspondent or
date changes, so Nextcloud only reads them. A file dropped in `Paperless inbox` is
imported, OCR'd, then deleted from there and shows up under `Paperless`. Subfolders are
read too, left behind empty, and each folder name becomes a tag: Paperless keeps a file's name but not its
path, and files its originals as `<year>/<correspondent>/<title>`. A folder tree copied
rather than moved into the inbox therefore stays as it was in Nextcloud. Paperless rejects a
file whose content it already holds (`PAPERLESS_CONSUMER_DELETE_DUPLICATES`): a duplicate dropped
in the inbox is deleted from there without being imported again. Both mounts exist even when the `paperless` profile is off, and
stay empty.

The bind mounts are read-write, but Nextcloud's PHP runs as uid 33 while the tree
belongs to uid/gid 1000 in mode 0755, so `scripts/nextcloud-pre-start.sh` grants uid 33
write access with a POSIX ACL, including a *default* ACL that new files and directories
inherit. Two tempting alternatives do not work:

- **`group_add: "1000"`.** Apache calls `initgroups()` when it drops to `www-data`, which
  discards the supplementary gid compose added. The group *does* show up in a
  `docker exec`, so it passes a hand test and then fails every real request.
- **`chmod -R g+w`.** qBittorrent, Kapowarr and Shelfmark all run with umask 022, so
  every directory they create afterwards comes back `0755` and Nextcloud loses access to
  exactly the new downloads. A default ACL is inherited whatever the umask.

The same ACL grants the tree's owner (uid 1000) access to what Nextcloud creates, since a
folder made in the Files app is uid 33's in mode `0755`. Without it, Paperless could not
delete a file it imported from a subfolder of its inbox.

The trade-off is deliberate: `Downloads` is writable too, and qBittorrent seeds from
there, so deleting a file in Nextcloud can break the torrent still serving it. Kapowarr's
moves are copy-then-delete, so avoid reorganising `Comics`/`Manga` while it has a task
running.

### Google Drive folders into Paperless

`config/n8n/google-drive-to-paperless.json` is an n8n workflow that imports the files dropped in
chosen Google Drive folders into Paperless-ngx, from where they show up under Nextcloud's
`Paperless` folder. It is a template: imported once, then edited in n8n, where the folder list and
the schedule live. It needs `paperless`, `n8n` and `n8n-runners`, which runs its Code step.

Each entry of its **Folders** node names a Drive folder by ID, the end of the folder's URL, with:

- **`mode`** — `move` treats the folder as an inbox: a file goes to the Drive trash once its content
  is in a document the token's account sees, imported now or earlier. `keep` leaves the file in
  Drive, and an edit to it
  becomes a new version of the same document, which keeps its title, tags and correspondent.
- **`backfill`** — `true` imports the files already in the folder; `false` leaves out those the
  first poll finds there, which the workflow remembers in its static data.

Every 15 minutes it lists each folder and reads from Paperless the checksum of every document
version, plus the `Google Drive file ID` custom field it sets on what it imports. Drive reports the
same SHA-256 for each file, so a file is downloaded only when Paperless lacks its content, and a poll
with nothing new downloads nothing. Paperless's duplicate check also covers its trash and every
account's documents, which the token's account may not see: a file whose content sits there is
downloaded at every poll, then refused as a duplicate. A run starts no file after 10 minutes and
leaves the rest to the next poll, so the runs of a long backfill do not pile up. The workflow waits
for Paperless to finish each file before touching it in Drive.

A file stays in Drive and fails the execution, once the other files are done and at every poll
until someone acts, when:

- Paperless refuses it for any reason but a duplicate (a damaged PDF, for instance);
- Drive will not hand it over or trash it (a file in a shared folder that the account does not own);
- its content is in a document of another account that the token's account cannot see: the owner
  can share that document, or a Paperless workflow can share every new document with a group;
- it sits in a `move` folder and its content in the Paperless trash: restore the document, or
  delete it for good to import the file again. A `keep` file in that case is skipped.

Successful executions are not saved, so the polls do not fill n8n's database.

Only PDFs, images (JPEG, PNG, TIFF, GIF, WebP, BMP, HEIC) and plain text or CSV files are
imported: Paperless needs Tika and Gotenberg, which the stack does not run, to read e-mails and
Office documents, and the list in the workflow's `Plan` node grows if they are added. Also left
out: subfolders, which do not become tags as in the inbox; Google Docs, Sheets and Slides
(download one as a PDF to import it); and files Drive has not checksummed yet, until the next poll.
A document deleted in Paperless while its file stays in a `keep` folder comes back once Paperless
empties its trash: remove the file from the folder too.

**Setup, once:**

1. **Google Cloud console.** Create a project, enable the Google Drive API, set the OAuth consent
   screen to *External* with the scope `https://www.googleapis.com/auth/drive`, and create an OAuth
   client of type *Web application* with the redirect URI
   `https://n8n.<HOST_NAME>/rest/oauth2-credential/callback`. Then **Publish app**: in *Testing*,
   Google expires the grant after seven days
   ([publishing status](https://support.google.com/cloud/answer/15549945#publishing-status)).
   Publishing may ask for a home page and a privacy policy URL, and sign-in then shows Google's
   unverified-app warning, which you continue past. The full `drive` scope is needed because
   `drive.file` only reaches files the app created or was handed
   ([Drive scopes](https://developers.google.com/workspace/drive/api/guides/api-specific-auth)).
2. **Paperless.** Create a custom field named `Google Drive file ID`, of type *Text*. Copy the API
   token of the account the imported documents should belong to, from its profile (*My Profile →
   API Auth Token*); Paperless's permissions decide who else sees them. Regenerating that token
   there breaks the account's other clients until they get the new one.
3. **n8n credentials**, named exactly as here so the import links them:
   `Google Drive` (*Google Drive OAuth2 API*: the client ID and secret, then **Sign in with
   Google**, as in [n8n's guide](https://docs.n8n.io/integrations/builtin/credentials/google/oauth-single-service/))
   and `Paperless API token` (*Header Auth*: name `Authorization`, value `Token <the token>`).
4. **Import**, on the Pi, from the project directory. Each run adds a new copy and never overwrites
   one:

   ```bash
   docker compose exec -T n8n n8n import:workflow --input=/dev/stdin < config/n8n/google-drive-to-paperless.json
   ```

5. **In n8n**, open *Google Drive to Paperless*, fill in **Folders**, and publish it.

Once the app is published, the grant has no fixed lifetime. Google withdraws it when access is
revoked from the Google account, or after six months without use, which happens only if the workflow
stays unpublished that long
([refresh token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)).
Executions then fail on Drive: open the `Google Drive` credential and click **Sign in with Google**
again, from the LAN or the tailnet, since n8n's router is LAN-only.

**Another person's Drive.** n8n binds one credential to each node, so each person gets their own
copy of the workflow, with their Paperless account and their Google sign-in on the same Google Cloud
app. Their Paperless account, created without permissions at their first sign-in, needs view, add
and change on *Document*, and view on *Custom Field* and *PaperlessTask*. Name their credentials
with a suffix, `Google Drive (Alice)` signed in with their Google account and
`Paperless API token (Alice)` with their token, then import a copy renamed to match:

```bash
jq --arg who Alice '.name += " (" + $who + ")" | (.nodes[].credentials | objects | .[]).name += " (" + $who + ")"' \
  config/n8n/google-drive-to-paperless.json | docker compose exec -T n8n n8n import:workflow --input=/dev/stdin
```

Their documents then belong to their Paperless account and do not show in Nextcloud, whose
`Paperless` folder is mounted for the `admin` group only.

### Feeds

FreshRSS has no file library at all. Subscriptions, articles and per-account read state
live in the shared PostgreSQL (database and role `freshrss`), reached over its own
`internal: true` `rss` segment; `${DATA_LOCATION}/freshrss` holds only `data/config.php`,
the per-user `config.php` files, and caches. It is on `frontend` as well, and not just
for Traefik — fetching arbitrary feeds *is* the job, so an internal-only placement would
break it.

Refreshing is the image's own cron, enabled by `CRON_MIN` (twice an hour here). Left
unset, the image installs no crontab at all and feeds only update when a browser asks.
Push through WebSub is switched off by `scripts/freshrss-bootstrap.sh`: the installer
enables it for any public base URL, but a hub's callback cannot pass `lan@docker`, so
each subscription would fail after giving the hub the callback URL.

The SSO wiring is why the **Debian** image is pinned rather than `-alpine`: the OIDC flow
runs in Apache through `mod_auth_openidc`, which only that variant ships. Apache passes
the `preferred_username` claim down as `REMOTE_USER`; FreshRSS is installed with
`--auth-type http_auth`, trusts it, and auto-registers an account on first sign-in, so
every LLDAP account gets its own reading list. `/api/greader.php` stays outside that gate
for feed-reader apps and checks the account's own API password, which is `PASSWORD`. The
access rules are in [Security](SECURITY.md#per-service-protection).

That password lands in two places a rotation has to reach together — the `freshrss`
Postgres role and `data/config.php`, written once at install — so `rotate-password.sh`
rewrites the file first (`cli/reconfigure.php`) and runs `ALTER ROLE` second, the same
order it uses for Nextcloud's `dbpassword`.

### Pages that publish no feed

changedetection.io covers the other half of the same need: a price, a stock status, a
page that changes without ever announcing it. It has no database — the watch list, the
settings and the brotli-compressed snapshot history are plain files under
`${DATA_LOCATION}/changedetection`, so Backrest's read-only mount of that directory is
the whole backup and there is no `db-backup.sh` hook for it.

It sits on `frontend`, like FreshRSS and SearXNG, because fetching arbitrary hosts *is*
the job. `ALLOW_IANA_RESTRICTED_ADDRESSES=false` refuses a watch URL whose hostname
resolves to a private, loopback or link-local address, so a watch cannot be aimed at a
neighbouring container or the router's admin page; it is upstream's default, pinned
explicitly. The narrow exception that lets it reach ntfy is described in
[Security](SECURITY.md#changedetectionio-fetches-whatever-it-is-told-to).

Notifications go to the ntfy `watches` topic. The Apprise URL is seeded as the *system
default* by `scripts/changedetection-bootstrap.sh` — the list is a datastore setting
with no environment equivalent, so it can only be written through the API, with the
token the datastore mints on its first start. A per-watch URL still overrides it, and
the hook only ever appends, so a list edited by hand keeps its entries.

**One real limit:** only the plain-HTTP fetcher is available. The image carries the
Playwright *client*, but the browser itself is a second container (`sockpuppetbrowser`,
Chrome) that is not deployed here, to save the RAM a headless Chrome per check would
take. Pages that render their content in JavaScript therefore cannot be watched, and the
browser-step and visual-selector features are inert.

## Rationing CPU and memory

On the 16 GB reference host, four cores and the RAM are shared by ~40 containers
including a local LLM. The sum of the `mem_limit`s is close to twice the RAM, which is
deliberate — they are ceilings on a service that misbehaves, not an allocation. What
matters is who gives way first when the machine is actually short, and that is
expressed in three separate knobs, none of which substitutes for another. The picker
behind `make config` adds the ceilings up for the selection being made, graded against
the RAM of the host it runs on
([Choosing which services run](CONFIGURATION.md#choosing-which-services-run)).

That sum is a worst case, not a forecast: per-container peaks rarely coincide, and the
stack holds a fraction of its ceilings at idle. `make doctor` reports the measured
side — what each container holds, the most it ever held, and how often it reached its
ceiling and had to reclaim to stay under it
([Ceilings, and what PSI cannot see](MONITORING.md#ceilings-and-what-psi-cannot-see)).

### CPU

`cpuset` is the isolation, `cpu_shares` is the priority.

| Cores | Who | Why |
|---|---|---|
| `0` | Traefik, Headscale | The reverse proxy and the VPN control plane, kept off the cores the AI stack saturates |
| `0-1` | Pi-hole | Also `FTLCONF_misc_check_load: "false"` — FTL reads the *host* loadavg and compares it to the cores it can see |
| `1-3` | llama.cpp, Piper, Parakeet, Immich (server), Nextcloud | The compute set, pinned away from core 0 |
| `2-3` | immich-machine-learning | Narrower still; `MACHINE_LEARNING_*_THREADS` are matched to it |
| unpinned | everything else, Postgres and Unbound included | Free to land anywhere, arbitrated by shares |

Postgres is deliberately unpinned: `1-3` are exactly the cores llama.cpp and Parakeet
saturate, and every other service waits on the database.

`cpu_shares` (`x-cpu-prio-*` in `compose.yaml`, copied into every `compose/*.yaml`) has
four tiers — 4096 critical, 1024 normal, 256 batch, 128 idle — and orders them by
**who waits on whom**, not by appetite. The model services want the most CPU and get
the least: a DNS answer or a healthcheck blocked behind an inference is what actually
breaks the stack, and an inference that finishes a second later breaks nothing. It
costs nothing on an idle box — cgroup weights are only consulted under contention.

### Memory

`mem_limit` is the ceiling and counts page cache and shared memory, not just anonymous
pages — which is why a tight limit on an I/O-heavy service buys nothing and costs
re-reads. `oom_score_adj` only speaks at kill time. Neither says *don't page this out*,
so:

- **`mem_reservation`** (cgroup v2 `memory.low`) on a short list, mostly the
  latency-critical set: DNS, proxy, auth, Postgres, Redis, the VPN daemons. The kernel
  reclaims from cgroups over their reservation before touching one under it. The total
  stays a small fraction of RAM on purpose — the protection is proportional, so
  reserving everywhere protects nothing. The model services have none: they are the
  pages this is meant to evict first.
- **`memswap_limit`** on the services that measurably swap or carry a limit big enough
  to take the whole swap file. Left unset, Docker gives every container a swap
  allowance equal to its `mem_limit`, so a single idle model server can fill the file.
  `memswap_limit` is memory *plus* swap, so the ceiling is the difference:
  `mem_limit: 6g` with `memswap_limit: 8g` is a 2 GB swap ceiling. Sized against
  `SWAP_SIZE_MB` ([Configuration](CONFIGURATION.md#host-swap)), not against RAM.

`mem_swappiness` is not used and cannot be: cgroup v2 has no per-cgroup swappiness,
and Docker discards it with a warning. The global `vm.swappiness = 10` in
`config/sysctl.d/pi-pcloud.conf` is the only lever.

### Swap, and zswap in front of it

`/var/swap` is a file on the NVMe, sized by `SWAP_SIZE_MB` — why a full one is expected
here is in [Configuration](CONFIGURATION.md#host-swap).

`scripts/configure-kernel-params.sh` puts **zswap** in front of it: an evicted page
is compressed and kept in RAM, and only reaches the NVMe once the pool (20% of RAM)
is full. The kernel is built `CONFIG_ZSWAP=y` without
`CONFIG_ZSWAP_DEFAULT_ON`, so zswap is compiled in and idle until `zswap.enabled=1` is
on the boot line. Two details are not obvious:

- **The compressor stays at the built-in `lzo`.** `CRYPTO_ZSTD` and `CRYPTO_LZ4` are
  modules on this kernel while zswap is built in, so `zswap.compressor=zstd` on the
  boot line is read before the module exists and silently falls back to lzo. Moving
  to zstd means loading the module and writing
  `/sys/module/zswap/parameters/compressor` after boot, not a boot parameter.
- **`zswap.shrinker_enabled=1` is not the default and matters more than the pool
  size.** Without the shrinker a full pool simply stops accepting new pages, and it
  fills with whichever arrived first — typically the cold model weights nobody is
  going to ask for. The shrinker writes those back to disk and keeps the pool for
  pages with a future.

zswap can be tried without a reboot before committing to the boot line:

```bash
cat /sys/module/zswap/parameters/enabled          # N until the next reboot
echo Y | sudo tee /sys/module/zswap/parameters/enabled
cat /sys/fs/cgroup/memory.zswap.current           # bytes held compressed
echo N | sudo tee /sys/module/zswap/parameters/enabled   # back off, no reboot
```

## Backups

Two independent layers: Backrest takes the nightly full backup of application data plus database dumps, and Beszel snapshots its own metrics database. Schedules, retention and how failures are noticed: [Backups](BACKUP.md#what-is-backed-up).

## Deliberate limits

This is a **single-instance design**: one Pi, no clustering, no replication, no failover. Resilience comes from backups, not redundancy — a dead Pi is restored onto a new one from the S3 repository, not failed over to. If uptime matters more than simplicity for you, this is the trade-off to know about up front.
