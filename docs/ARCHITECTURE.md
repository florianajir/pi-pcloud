# Architecture

One Raspberry Pi, one Docker Compose project, started by one systemd unit (`pi-pcloud.service`). Traefik is the only web entry point; the only other ports worth forwarding from the internet are the VPN's ([Networking → Ports](NETWORKING.md#ports)). But for [a few public routes](SECURITY.md#per-service-protection), everything is reachable only from the LAN, the tailnet, or another container.

## The shape of it

```mermaid
flowchart LR
  Internet((Internet))
  Cloudflare[Cloudflare DNS]
  LAN[LAN clients]
  VPN[Tailnet devices]

  subgraph Pi["Raspberry Pi — Docker Compose"]
    DDNS[ddns-updater]
    Traefik[traefik]
    Authelia[authelia]
    LLDAP[(lldap)]
    Tailscale[tailscale]
    Headscale[headscale]
    Pihole[pihole]
    Apps["routed apps\nnextcloud · immich · vaultwarden · paperless\nchat · media · AI · monitoring"]
    Gluetun["gluetun\nqbittorrent · kapowarr"]

    subgraph Internal["No router"]
      Postgres[(postgres)]
      Redis[(redis)]
      Unbound[(unbound)]
      AI["llama-cpp · piper\nparakeet · system-tools"]
      Prometheus[(prometheus)]
    end
  end

  Internet -->|HTTPS 443| Traefik
  DDNS -->|record updates| Cloudflare
  Traefik --> Apps & Gluetun
  Traefik -->|forward-auth| Authelia
  Apps -->|OIDC| Authelia
  Authelia --> LLDAP & Postgres & Redis
  Apps --> Postgres & Redis & AI
  Prometheus -.->|scrapes /metrics| Apps & Traefik & Authelia & AI
  LAN -->|DNS 53| Pihole --> Unbound
  VPN <-->|WireGuard| Tailscale
  Tailscale <--> Headscale
```

Every routed service gets TLS at Traefik and the `lan` IP allowlist, except for the public routers listed in Security (the Authelia portal, the hub, Headscale, Kavita, Audiobookshelf, share links, the Stremio addons). Behind that sits forward-auth to Authelia, the service's own OIDC login, or its own accounts where its clients cannot pass a portal. The rules per service are in [Security](SECURITY.md#per-service-protection).

## What each service is for

| Service | Purpose | Reached by |
|---------|---------|------------|
| **Traefik** | Reverse proxy, TLS termination, middleware chains | the internet on 443, the LAN and the tailnet |
| **ddns-updater** | Keeps the Cloudflare records pointed at the public IP | nothing; it calls the Cloudflare API |
| **socket-proxy** | Read-only filter in front of the Docker API: container lists, inspects and events only ([Security](SECURITY.md#the-docker-socket)) | Traefik, Homepage, Uptime Kuma |
| **Authelia** | SSO portal, OIDC provider, forward-auth backend | every user |
| **LLDAP** | The user and group directory, the one source of accounts | Authelia over LDAP; admins in its web UI |
| **PostgreSQL** | One cluster, one database and role per service: Nextcloud, Immich, Authelia, LLDAP, Vaultwarden, Open WebUI, FreshRSS, Forgejo, Paperless-ngx | those services |
| **Redis (Valkey)** | Shared cache and session store, password-protected ([Security](SECURITY.md#the-shared-redis-is-authenticated)) | Authelia, Immich, Nextcloud, AIOMetadata, Paperless-ngx |
| **Pi-hole** | Ad blocking, and local DNS for `*.<HOST_NAME>` | LAN and tailnet clients; admins in its web UI |
| **Unbound** | Recursive resolver: walks the delegation tree itself | Pi-hole only |
| **Headscale** | Self-hosted Tailscale control plane | tailnet devices, from anywhere |
| **Headplane** | Web UI for Headscale | admins |
| **Tailscale** | The Pi's own tailnet node; advertises the LAN and an exit node | tailnet devices |
| **Nextcloud** | Files, sharing, collaboration; also mounts the libraries ([below](#nextclouds-external-storage)) | users |
| **Yuvomi** | The household's organiser: shopping lists, meals, chores, budget, and a calendar in sync with Nextcloud's ([below](#the-household-organiser)) | users |
| **Immich** | Photo and video library | users |
| **immich-machine-learning** | Immich's ML worker: faces, OCR, multilingual CLIP search (`config/immich-server/config.yaml`) | Immich only |
| **Paperless-ngx** | Document archive: OCR in `DEFAULT_LANGUAGE` plus English, full-text search, originals filed as `<year>/<correspondent>/<title>`; Celery's broker on Redis database 2 | users, its mobile apps, the assistant |
| **Vaultwarden** | Bitwarden-compatible password manager | Bitwarden clients |
| **Forgejo** | Git forge: repositories and LFS objects on disk, the rest in Postgres. HTTPS only, since `:22` is the Pi's own sshd | users, in a browser and over `git` or `/api/v1` with a token |
| **Tuwunel** | Matrix homeserver for the family chat, on an embedded RocksDB, federation off. Accounts come from LLDAP through Authelia at the first sign-in | Element Web and Element X |
| **Element Web** | Browser client for Tuwunel, at `chat.<HOST_NAME>` | users |
| **LiveKit** | The SFU that relays call audio and video for Element Call; Tuwunel issues its tokens | Element clients; media on `7881/tcp` and `7882/udp` |
| **n8n** | Workflow automation | users |
| **n8n-runners** | Isolated runner for n8n's Code nodes | n8n only |
| **ntfy** | Push notifications | the other services, and ntfy clients |
| **Gluetun** | VPN gateway: owns the network namespace of qBittorrent and Kapowarr, and is Shelfmark's HTTP proxy into the tunnel | those three |
| **qBittorrent** | Torrent client, all traffic through Gluetun; its [categories](#qbittorrent-categories) route each grab to a library | users |
| **Prowlarr** | Indexer manager; Lidarr, Shelfmark and AIOStreams search through it | users |
| **Kapowarr** | Comics and manga manager; fills Kavita's Comics and Manga libraries | users |
| **Kavita** | Reader for comics, manga, books and magazines ([libraries](#the-reading-libraries)) | users, OPDS clients and Kobo e-readers |
| **Shelfmark** | Book and audiobook search and download, filed into the Books and audiobook folders | users |
| **Audiobookshelf** | Audiobook player for `download/audiobooks/`: Audible metadata, progress sync | users, and its mobile apps |
| **Lidarr** | Music manager: follows artists, grabs their albums, imports them into `download/music/` | users |
| **Navidrome** | Music server for `download/music/` and `download/youtube-music/`: web player, per-account playlists, the Subsonic API | users, and Subsonic apps |
| **Trackhop** | Syncs each person's streaming playlists into their Navidrome account, and sends missing songs to Lidarr | users, one account each |
| **yubal** | Downloads the songs of followed YouTube Music playlists into `download/youtube-music/`, one file per song | users |
| **digarr** | Suggests artists and albums from each person's listening, and sends what they approve to Lidarr | users, one account each |
| **AIOStreams** | Stremio addon: fans a title out to upstream addons, the debrid service and the stack's Prowlarr, then filters and ranks the streams. No catalogue | users, through Stremio |
| **AIOMetadata** | Catalogs and metadata for Stremio (TMDB, TVDB, MAL, MDBList) | users, through Stremio |
| **StremThru** | Two features, everything else off (`STREMTHRU_FEATURE` is an allowlist): SideKick edits the Stremio addon collection, which puts AIOMetadata in front of Cinemeta, and Torz adds a hash-list stream source to AIOStreams | the owner; AIOStreams |
| **FreshRSS** | RSS/Atom reader; per-account subscriptions and read state in Postgres | users, and Google Reader API apps |
| **SearXNG** | Metasearch: forwards a query to upstream engines and merges the answers; no index, no accounts | users, Homepage, Open WebUI, the assistant |
| **Trilium** | Personal knowledge base: a single-owner note tree in SQLite | the owner, the Web Clipper and ETAPI scripts |
| **changedetection.io** | Watches web pages and notifies the ntfy `watches` topic of changes; keeps a snapshot history and an RSS feed of the diffs | users |
| **Maigret** | Username search across thousands of sites; results live on a tmpfs, gone after a restart. Also a weekly check of each chat user's email address ([AI](AI.md#the-weekly-check)) | admins, and the assistant |
| **Open WebUI** | AI chat frontend, on the local model by default ([AI](AI.md)) | users |
| **Agentgateway** | LLM and MCP gateway in front of llama.cpp and the cloud providers (Gemini, OpenRouter): one OpenAI-compatible endpoint, virtual keys | Open WebUI, OpenClaw, n8n, API and MCP clients |
| **OpenClaw** | The family assistant, `@assistant` in the chat: one agent per member of the `household` group plus a family-room agent, through agentgateway's `/assistant/v1`. No tool that executes or fetches, no network out ([AI](AI.md#the-family-assistant-openclaw)) | family members; admins in its Control UI |
| **llama.cpp / Piper / Parakeet / system-tools** | Local inference, text-to-speech, speech-to-text, and the host-status tool | Agentgateway, Open WebUI, OpenClaw |
| **Homepage** | Dashboard with live widgets | users |
| **Hub** | The page each person starts from: their services, the apps, joining the VPN ([below](#the-hub)) | everyone with an account |
| **Beszel** | Hardware metrics and threshold alerts | admins |
| **beszel-agent** | Host-side collector; opens a WebSocket *to* the Beszel hub through Traefik | Beszel only |
| **Uptime Kuma** | Service and route monitoring | users |
| **Prometheus** | Scrapes the stack's `/metrics` endpoints and receives OpenClaw's pushes; 90 days, capped at 8 GiB. No router: Grafana is the only reader | Grafana, OpenClaw |
| **Grafana** | Dashboards over Prometheus and over the APIs of Headscale, Immich, Kavita, Audiobookshelf, Paperless-ngx and AIOStreams | admins |
| **Dockhand** | Container management UI | admins |
| **Backrest** | Nightly restic backups ([Backups](BACKUP.md)) | admins |

## Network isolation

Containers share a network only when they have to talk. Traefik and the routed services sit on `frontend`, which is flat: any member can open another member's exposed port. Behind it, each app reaches its own datastores over an `internal: true` network of its own (`nextcloud`, `immich`, `vault`, `paperless`, …), Authelia reaches LLDAP, Postgres and Redis over `auth`, and only Pi-hole can query Unbound. A service with no east-west consumer (Dockhand, Vaultwarden, Backrest, Shelfmark, OpenClaw's Control UI) gets a small segment with Traefik instead of a seat on `frontend`.

Traefik holds the stack's only IPv6 address, on a network of its own (`ingress6`): an IPv6 subnet on `frontend` would give gluetun a global address, and the containers sharing its namespace would leave outside the tunnel. Networks, subnets and members: [Networking](NETWORKING.md#network-isolation); the reasoning: [Security](SECURITY.md#network-segmentation).

## Where the data is

```
pi-pcloud/
├── .env                # your configuration and secrets
├── compose.yaml        # include:, networks, volumes and the x- anchors
├── compose/            # the services, one file per domain
├── config/             # per-service configuration and templates
├── scripts/            # the hooks, and what the Makefile runs
├── Makefile            # the commands
└── docs/
```

`compose.yaml` declares no service: it `include:`s the eight `compose/compose-<domain>.yaml` files with `project_directory: .`, so every command runs from the project root and a file under `compose/` is not startable on its own. The root file holds the networks, the volumes and the `x-` anchors; YAML anchors do not cross files, so each domain file carries a copy, and `tests/compose-invariants.py` fails when one drifts. Every healthcheck shares one start window, `x-healthcheck-start-period` (300 s), sized to a cold boot of the whole stack (up to about 4 min): Docker probes every `start_interval` inside it, and Traefik routes to a container only once it is healthy.

| Where | What | Why |
|-------|------|-----|
| `${DATA_LOCATION}` (default `./data`) | The media (`download/`, `comics/`, `manga/`); one directory per service for the state you would miss (`nextcloud`, `immich`, `paperless`, `vaultwarden`, `lldap`, `authelia-config`, `forgejo`, `trilium`, `lidarr`, `navidrome`, …); and the `*-secrets` directories the hooks generate | Sized for media. Backrest takes most of the service state, never the media ([Backups](BACKUP.md#what-is-backed-up)) |
| `${POSTGRES_DATA_LOCATION}` (defaults to `${DATA_LOCATION}`) | `postgres18`, the shared cluster, ~1 GB | **Point it at solid-state storage** (below) |
| Named Docker volumes, under Docker's data root | Small state: Pi-hole, Redis, Headscale, Headplane, Tailscale, Beszel, ntfy, n8n, Open WebUI, Kavita's config, Dockhand, SearXNG, ddns-updater, the Stremio addons, Nextcloud's code. Kept off a USB disk on purpose: Tuwunel's RocksDB, OpenClaw's SQLite state, llama.cpp's memory-mapped weights, Immich's model cache, Prometheus and Grafana | A USB bridge that acknowledges a flush early turns a power cut into a corrupt database. Prometheus, Grafana and the model caches are regenerable and not backed up |

`DATA_LOCATION` is usually the largest disk, often an external USB one: the right home for media, the wrong one for a database, which wants low seek latency and a truthful fsync. `POSTGRES_DATA_LOCATION` puts the cluster on the system NVMe instead. The Postgres image assumes solid state; if the cluster stays on a rotational disk, add `DB_STORAGE_TYPE: HDD` to the postgres service in `compose/compose-core.yaml`.

Docker creates a missing bind source as an empty `root:root` directory, which a container running as its own uid cannot write, so the first pre-start hook, `scripts/bind-sources.py`, creates every bind source under the project or `DATA_LOCATION` first. It hands each to the uid:gid its writers declare (`user:`, else `PUID`/`PGID`), unless a writer that declares none binds that directory itself (Backrest's dumps, Nextcloud's libraries), and changes only the directory itself, never its contents. Without such an owner, only a directory it creates goes to the project owner; an existing one is never touched. A file a hook renders is bound with `create_host_path: false` (the `x-generated-file` anchor), so `up` refuses to start without it rather than mounting a directory in its place.

### The reading libraries

Kavita reads anything paged, Audiobookshelf anything listened to. Kavita gets one library per kind of content, because the library type decides how it parses names and how it reads (right-to-left for manga, the comic parser for issues, the book reader for EPUB and PDF). `DESIRED_LIBRARIES` in `scripts/kavita-library-bootstrap.sh` creates them:

| Kavita library | Type | Reads | Filled by |
|----------------|------|-------|-----------|
| Comics | ComicVine | `comics/` + `download/comics/` | Kapowarr (root folder), the `comics` category |
| Manga | Manga | `manga/` + `download/manga/` | Kapowarr (second root folder), the `manga` category |
| Books | Book | `download/books/` | Shelfmark's imports, the `books` category |
| Magazines | Comic | `download/magazines/` | the `magazines` category |

- **Kapowarr owns its root folders** and moves files inside them with copy-then-delete, which races a seeding torrent. Hand-grabbed issues therefore go to `download/comics/` or `download/manga/`, which Kapowarr never touches, and Kavita reads both folders as one library. Do not reorganise `comics/` or `manga/` while Kapowarr runs a task.
- **Kapowarr's folder naming is flat** (`{series_name} ({year})`): Kavita's ComicVine parser names a series after the deepest folder, so a volume subfolder would make every series `Volume 01`.
- **Magazines is a Comic library** because Kavita has no magazine type. An issue must be named `<Series> <NNN>.pdf` to join its series, and embedded metadata is off for this library only: a repackaged PDF's `/Title` holds a layout file name, a URL or "Untitled".
- **Kavita is never given the download root**: it indexes every subfolder, so a software torrent's installer tree would become a list of series.

| Path | Written by | Read by |
|------|-----------|---------|
| `download/comics/`, `download/manga/`, `download/books/`, `download/magazines/` | the matching qBittorrent category; Shelfmark into `books/` | Kavita |
| `download/audiobooks/` | the `audiobooks` category; Shelfmark (`DESTINATION_AUDIOBOOK`) | Audiobookshelf |
| `download/music/` | Lidarr's imports | Navidrome |
| `download/youtube-music/` | yubal | Navidrome |
| `download/shelfmark/` | the `shelfmark` and `shelfmark-audiobooks` categories | Shelfmark, which imports from it |
| `download/lidarr/` | the `lidarr` category | Lidarr, which imports from it |
| `download/prowlarr/` | the `prowlarr` category, for unmapped ids | nothing |
| `download/incomplete/` | qBittorrent's temp path | nothing |
| `download/` (root) | torrents added with no category | nothing |

Nextcloud mounts these folders read-write for the `admin` group ([below](#nextclouds-external-storage)).

### qBittorrent categories

The category is the whole routing decision: its save path is the destination, and it is what to pick when adding a torrent by hand. `LIBRARY_CATEGORIES` in `scripts/qbittorrent-bootstrap.sh` owns the list, and `QB_CATEGORY_MAP` in `scripts/prowlarr-bootstrap.sh` the category ids Prowlarr maps onto it, in this order:

| Category | Save path | Destination | Prowlarr ids |
|----------|-----------|-------------|--------------|
| `comics` | `download/comics/` | Kavita, **Comics** | tracker-specific ids only |
| `manga` | `download/manga/` | Kavita, **Manga** | 7030 + tracker-specific ids |
| `audiobooks` | `download/audiobooks/` | **Audiobookshelf** | 3030 + tracker-specific ids |
| `magazines` | `download/magazines/` | Kavita, **Magazines** | 7010 + tracker-specific ids |
| `books` | `download/books/` | Kavita, **Books** | 7000, 7020, 7040, 7050, 7060 |
| `shelfmark`, `shelfmark-audiobooks` | `download/shelfmark/` | staging: Shelfmark imports it; two names only to tell the grabs apart | — |
| `lidarr` | `download/lidarr/` | staging: Lidarr imports it into `download/music/` | — (Lidarr sets it on its grabs) |
| `prowlarr` | `download/prowlarr/` | nothing: the fallback for unmapped ids | — |

- **The first match wins, so `books` stays last.** Prowlarr takes the first mapping in list order whose ids intersect the release's, and a release can carry the bare 7000 parent beside its specific id.
- **newznab has no manga category.** Manga and comics both ship as 7030 `Books/Comics`, which goes to `manga`. `comics` is reached only by an indexer's own comic id or by hand, as the fallback for issues Kapowarr cannot find; `magazines` likewise only gets releases tagged 7010.
- **`books` claims the bare 7000 parent**, because some indexers declare no Books subcategory: a wrong library beats a folder nothing indexes. Audiobooks are 3030 `Audio/Audiobook`, a sibling of the music ids, so 3010 and 3040 fall through to `prowlarr`.
- **The staging categories are not destinations:** Shelfmark processes only torrents from its own tasks, so one added there by hand downloads and then sits.
- **A misfiled grab is one change away:** with `category_changed_tmm_enabled` on, changing the category of a torrent in Automatic Torrent Management, as Prowlarr's grabs are, moves its files.

These paths are set in several places that must agree: the `kavita`, `audiobookshelf`, `navidrome` and `nextcloud` volumes in `compose/`, `DESIRED_LIBRARIES` in `scripts/kavita-library-bootstrap.sh`, `LIBRARY_CATEGORIES` in `scripts/qbittorrent-bootstrap.sh`, `QB_CATEGORY_MAP` in `scripts/prowlarr-bootstrap.sh`, `ROOT_FOLDERS` in `scripts/kapowarr-bootstrap.py`, `INGEST_DIR` and `DESTINATION_AUDIOBOOK` on the `shelfmark` service, `LIBRARY_PATH` in `scripts/audiobookshelf-bootstrap.sh`, `ROOT_FOLDER` in `scripts/lidarr-bootstrap.py`, and `MOUNTS` in `config/nextcloud/hooks/post-installation/20-external-storage.sh`.

### Shelfmark

Shelfmark is the manual half: you search, it fetches. Torrents go through the stack's qBittorrent, so through the VPN, staged in `download/shelfmark/`. Shelfmark then files a book as `download/books/<Author>/<Title> (<Year>)`, always in a subfolder since Kavita skips a file loose at its library root, and an audiobook as `download/audiobooks/<Author>/<Title>/`.

- **Each EPUB import is repaired** by `config/shelfmark/epub-metadata-hook.py` (Shelfmark's `CUSTOM_SCRIPT`). Kavita groups books only on `calibre:series` + `calibre:series_index` (or the EPUB 3 collection pair) and splits `dc:creator` on commas, so the hook gives every tome of a pack one series spelling and its index, strips the series prefix from titles, and turns `Last, First` into natural order. It trusts only the download and the book picked in Shelfmark, leaves a file alone when that evidence disagrees or the file is hardlinked (the seeding torrent's data), and always exits 0, since a failing hook fails the download. Its decisions are in Shelfmark's debug log as `epub-metadata:` lines.
- **Its traffic goes through the tunnel without living in it.** Shelfmark sits on its own `shelfmark` network with Traefik, Prowlarr, gluetun and Audiobookshelf, not in gluetun's namespace, so its router does not disappear when gluetun is unhealthy. `scripts/shelfmark-settings-bootstrap.sh` points it at gluetun's HTTP proxy, `gluetun:8888`, for metadata lookups and direct downloads. Docker service names and the No Proxy list, which covers `*.<HOST_NAME>`, go direct, so a gluetun outage costs search and direct downloads but not sign-in.
- **It marks the audiobooks you already have**, and its automatic downloads skip them, while Audiobookshelf is enabled: `scripts/shelfmark-settings-bootstrap.sh` creates a read-only `shelfmark` account there and hands Shelfmark its key. Turned off under **Settings → General**, the check stays off. Ebooks have no equivalent, since Shelfmark reads a Calibre library and not Kavita's.
- **It runs upstream's `-lite` image.** The full one adds a Chromium that only Direct Download uses, a source that is off by default, and that browser needs 2 GB of memory and, to keep its sandbox, a seccomp profile that lets the container create namespaces. Without it, Direct Download needs [a challenge solver of your own](INSTALLATION.md#5-shelfmark--optional-sources), and a book shipped as a `.rar` is [not unpacked](TROUBLESHOOTING.md#books-and-audiobooks).
- **The dependency is soft.** Shelfmark is not in gluetun's profile list: the hook sets the proxy only when gluetun is in the current selection, and otherwise removes its own setting and says so in the start log. A proxy set by hand is left alone.

### Audiobookshelf

Audiobookshelf mounts `download/audiobooks/` read-only as `/audiobooks`; covers and caches go to `${DATA_LOCATION}/audiobookshelf/metadata`, the database to `${DATA_LOCATION}/audiobookshelf/config`, which Backrest takes. None of its settings can come from the environment or a config file, so `scripts/audiobookshelf-bootstrap.sh` drives its API: the root account, the OIDC client, the library and its Audible storefront, picked from `DEFAULT_LANGUAGE` since Audible's catalogue is regional. Local login is turned off once the hook holds its own API key, at `${DATA_LOCATION}/audiobookshelf/config/pi-web-api-key`: from then on that key is the only way any script gets in. First-run details are in [Installation](INSTALLATION.md), the access rules in [Security](SECURITY.md#per-service-protection).

**No podcasts:** Audiobookshelf downloads episodes into the library folder, and that mount is `:ro`.

### Music: Lidarr, Navidrome, Trackhop, yubal and digarr

Lidarr fetches albums, Navidrome plays them, Trackhop and yubal bring in playlists, digarr suggests what to add. The music itself is not backed up: Backrest keeps Lidarr's database (the artists followed, from which Lidarr can fetch the library again), Navidrome's (accounts, playlists, play counts), Trackhop's data, yubal's playlist list and digarr's database.

- **Lidarr** searches for the albums and new releases of the artists it follows through the indexers Prowlarr syncs to it; `scripts/lidarr-bootstrap.py` registers it in Prowlarr and gives it the stack's qBittorrent. Its root folder, `download/music/`, is on the same `/downloads` mount as its `lidarr` category, so an import hardlinks a seeding file rather than copying it. The hook also turns **Rename Tracks** back on at every start: without it, Lidarr's default, files land under their own names in the artist's folder, and the discs of an album overwrite each other. Artist search relies on the metadata server the Lidarr project runs: while it is down, adding an artist fails, and the library is unaffected.
- **Navidrome** reads both music folders read-only and picks new files up through its file watcher. Its first admin, `ADMIN_USER` with `PASSWORD`, is created by the post-start hook `scripts/navidrome-bootstrap.py`; until it runs, the first-run page is open to whoever reaches it from the LAN, and the hook then fails loudly. The same hook installs the plugin that signs people in through Authelia, sets it up with Navidrome's command line, and restarts Navidrome when something changed. No image carries that plugin, so Dependabot does not bump it: its version and checksum are pinned in the script. Without it, the password form comes back by itself. Playlist import is off (`ND_AUTOIMPORTPLAYLISTS=false`), so yubal's M3U files do not duplicate Trackhop's playlists.
- **Trackhop** runs in multi-user mode: each person has their own account, streaming connections and syncs. A song the library lacks joins the playlist at the first sync after yubal or Lidarr brings it in; Trackhop asks Lidarr for the album that holds it, not the artist's discography. `scripts/trackhop-bootstrap.py` links each person's Trackhop to Lidarr, reading the people from `${DATA_LOCATION}/trackhop/users/`: someone added later is linked the next morning, or at once with `make people`. YouTube Music goes through Google's YouTube Data API, not the cookie connectors, whose cookies open the whole Google account.
- **yubal** downloads the new songs of the playlists it follows on Monday and Thursday nights into `download/youtube-music/`, outside Lidarr's root folder, which Lidarr rescans daily and would claim. It uses no cookies, so it reads public and unlisted playlists only. YouTube flags an address that asks for too much, so a yt-dlp plugin (`config/yubal/yt_dlp_plugins/extractor/pace.py`) waits 15 s before each song and, after three refusals in a row (bot check, captcha or rate limit), sends no download request for 12 hours or until yubal restarts. At that pace 1,000 songs take over four hours, so a playlist's sync may run for 12 hours (`YUBAL_JOB_TIMEOUT_SECONDS`): one cut short leaves its new songs without ReplayGain tags, which yubal writes at the end.
- **digarr** scans the history a person connects, asks the gateway's [`auto`](AI.md#one-name-for-every-client-auto) model for artists once per scan, and queues the suggestions for that person alone; nothing reaches Lidarr before they approve it. `scripts/digarr-bootstrap.py` connects Lidarr and the gateway, makes `ADMIN_USER` an admin, and gives each account a Lidarr target whose `monitorNewItems` is `none`, because digarr's default would also fetch every later release of the artist. Lidarr searches for an approved album once: digarr leaves the artist unmonitored, so Lidarr does not look again for what it did not find, until someone monitors both the artist and the album there. Setup for each person: [Installation](INSTALLATION.md#8-music--artists-accounts-and-playlists).

### Nextcloud's external storage

`config/nextcloud/hooks/post-installation/20-external-storage.sh` mounts the libraries and Paperless's archive into Nextcloud as `files_external` storage for the `admin` group, so any file can get a public share link and the tree can be reorganised from the Files app:

| Mount | Path under `DATA_LOCATION` | Access |
|-------|----------------------------|--------|
| `Downloads` | `download/` | read-write |
| `Comics`, `Manga` | `comics/`, `manga/` | read-write |
| `Books`, `Audiobooks` | `download/books/`, `download/audiobooks/` | read-write |
| `Paperless` | `paperless/media/documents/originals/` | read-only: Paperless renames and moves an original when its title, correspondent or date changes |
| `Paperless inbox` | `paperless/consume/` | read-write: a file dropped here is imported, then removed. Each subfolder name becomes a tag, and a file whose content Paperless already holds is deleted without being imported |

- **Write access is a POSIX ACL**, set by `scripts/nextcloud-acl-bootstrap.sh` after each start, with a default ACL that new files and folders inherit: Nextcloud's PHP runs as uid 33, the tree belongs to uid 1000. `group_add` does not work, because Apache's `initgroups()` drops the supplementary group, and neither does `chmod -R g+w`, because the download services create every new folder with umask 022. The same ACL gives uid 1000 access to what Nextcloud creates.
- **Deleting in Nextcloud can break a seeding torrent** in `Downloads`, and reorganising `Comics` or `Manga` races Kapowarr's moves.
- **The hook runs once, at installation**, so a mount added to its list does not reach an existing Nextcloud on its own. It is idempotent; re-run it by hand:

  ```bash
  docker exec -u www-data pi-nextcloud sh /docker-entrypoint-hooks.d/post-installation/20-external-storage.sh
  ```

`config/nextcloud/custom.config.php` is bind-mounted into Nextcloud's config directory, which stops the image from seeding its own `*.config.php` files there (Redis with its password, the `custom_apps` path, SMTP). The pre-installation hook `config/nextcloud/hooks/pre-installation/10-seed-config.sh` copies the missing ones on a fresh install.

The database password comes from the `NC_dbpassword` variable, which wins over the `dbpassword` that `config.php` keeps from the installation. Nextcloud never writes the variable back, so after a [rotation](CONFIGURATION.md#changing-passwords) the file holds an old password that nothing uses.

### Google Drive folders into Paperless

`config/n8n/google-drive-to-paperless.json` is an n8n workflow that imports the files dropped in chosen Google Drive folders into Paperless-ngx. It is a template, imported once and then edited in n8n, and needs `paperless`, `n8n` and `n8n-runners`.

Each entry of its **Folders** node names a Drive folder by ID, the end of the folder's URL, with:

- **`mode`**: `move` treats the folder as an inbox, and a file goes to the Drive trash once its content is in a document the token's account sees. `keep` leaves the file in Drive, and an edit to it becomes a new version of the same document.
- **`backfill`**: `true` imports what the folder already holds; `false` leaves out the files the first poll finds there.

How it behaves:

- **Every 15 minutes** it compares the SHA-256 Drive reports for each file with the checksum of every Paperless document version, so only content Paperless lacks is downloaded. A run starts no new file after 10 minutes. Successful executions are not saved.
- **Only PDFs, images, plain text and CSV** are imported: e-mails and Office files need Tika and Gotenberg, which the stack does not run (the list is in the workflow's `Plan` node). Subfolders and Google Docs, Sheets and Slides are left out.
- **A file that cannot be imported or trashed stays in Drive and fails the execution** at every poll until someone acts, with the reason in the error.
- **A poll that finds Paperless briefly unreachable is skipped, not failed**, as while Paperless restarts: a refused, reset or timed-out connection, or a temporary DNS failure, on its first request ends the execution at `Paperless unavailable: skip this poll`. An HTTP error from Paperless, a name that does not resolve at all (Paperless disabled or off n8n's network), or any failure later in the poll still fails it.
- A document deleted in Paperless while its file stays in a `keep` folder comes back once Paperless empties its trash: remove the file from the folder too.
- **CI runs the template on every pull request** (`tests/n8n-drive-paperless-contract.mjs`), in the pinned n8n against the pinned Paperless-ngx, with a stand-in for Google Drive. It covers neither Google's side nor the copy you edited in n8n, which later changes to the file do not reach.

**Setup, once:**

1. **Google Cloud console.** Create a project, enable the Google Drive API, set the OAuth consent screen to *External* with the scope `https://www.googleapis.com/auth/drive`, and create an OAuth client of type *Web application* with the redirect URI `https://n8n.<HOST_NAME>/rest/oauth2-credential/callback`. Then **Publish app**: in *Testing*, Google expires the grant after seven days ([publishing status](https://support.google.com/cloud/answer/15549945#publishing-status)). The full `drive` scope is needed because `drive.file` only reaches files the app created or was handed ([Drive scopes](https://developers.google.com/workspace/drive/api/guides/api-specific-auth)).
2. **Paperless.** Create a custom field named `Google Drive file ID`, of type *Text*. Copy the API token of the account the imported documents should belong to (*My Profile → API Auth Token*); Paperless's permissions decide who else sees them.
3. **n8n credentials**, named exactly as here so the import links them: `Google Drive` (*Google Drive OAuth2 API*: the client ID and secret, then **Sign in with Google**) and `Paperless API token` (*Header Auth*: name `Authorization`, value `Token <the token>`).
4. **Import**, on the Pi, from the project directory. Each run adds a new copy:

   ```bash
   docker compose exec -T n8n n8n import:workflow --input=/dev/stdin < config/n8n/google-drive-to-paperless.json
   ```

5. **In n8n**, open *Google Drive to Paperless*, fill in **Folders**, and publish it.

Once the app is published, the grant lasts until it is revoked from the Google account or goes six months unused ([refresh token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)). Executions then fail on Drive: open the `Google Drive` credential and **Sign in with Google** again, from the LAN or the tailnet, since n8n's router is LAN-only.

**Another person's Drive.** n8n binds one credential to each node, so each person gets their own copy of the workflow, signed in on the same Google Cloud app. Their Paperless account has the permissions it takes as a member of `household`. Name their credentials with a suffix, `Google Drive (Alice)` and `Paperless API token (Alice)`, then import a copy renamed to match:

```bash
jq --arg who Alice '.name += " (" + $who + ")" | (.nodes[].credentials | objects | .[]).name += " (" + $who + ")"' \
  config/n8n/google-drive-to-paperless.json | docker compose exec -T n8n n8n import:workflow --input=/dev/stdin
```

Their documents then belong to their Paperless account; Nextcloud's `Paperless` folder is mounted for the `admin` group only.

### Bank transactions into Yuvomi

`config/n8n/bank-to-yuvomi.json` is an n8n workflow that adds the transactions of a bank account to Yuvomi's budget every morning. It is a template, imported once and then edited in n8n, and needs `yuvomi`, `n8n` and `n8n-runners`. It reads the bank through [Enable Banking](https://enablebanking.com/docs/), a regulated aggregator that has to cover the bank.

**Everyone in Yuvomi sees every account of its budget**: connect one the household shares, not a personal one.

How it behaves:

- **It only reads.** It asks for no right to pay, and you authorize it in the browser, with the bank: no bank password reaches the Pi.
- **Booked transactions only**, since a pending one can still change. Each run reads the last ten days again, because a bank can book late, and catches up on the mornings it missed.
- **Each one is added once**, two equal purchases on the same day included. What you then change or delete in Yuvomi stays that way. The workflow remembers what it added: a second copy of it, or one imported again, starts from `since` and adds everything again.
- **The first import follows the authorization at once**, as many banks give more than 90 days of history only for about an hour after it. It adds 250 transactions a minute and remembers them when it ends: until then, neither open the address again nor restart n8n, or they are added twice.
- **A transaction in another currency than the budget's comes in at 0**, with its amount in the title: put in the one of the bank's statement.
- **When something fails, `monitoring` says what**: a bank that does not answer, a transaction that Yuvomi refuses, which the next run sends again, or an authorization that has ended.
- **An authorization lasts `consentDays`**, up to 180 days or what the bank allows. Once it has ended, tap the notification and authorize again, from the LAN or the tailnet: the import goes on where it stopped.
- **A recurring entry of Yuvomi and its transaction count twice.** Remove the recurring ones that go through that account.
- **CI runs the template on every pull request** (`tests/n8n-bank-yuvomi-contract.mjs`), in the pinned n8n against the pinned Yuvomi, with a stand-in for Enable Banking. It covers neither the bank's side nor the copy you edited in n8n, which later changes to the file do not reach.

**Setup, once:**

1. **Yuvomi**, as an administrator. Add the account in the budget, with its balance the day before the first transaction to import. Under **Settings → API Tokens**, create a token that may only write the budget.
2. **Enable Banking.** In its [control panel](https://enablebanking.com/cp/applications), register an application for *Production* with the redirect URL `https://n8n.<HOST_NAME>/webhook/bank-to-yuvomi`, and let the browser generate the key: it downloads a file named after the application's ID. The form also asks for a contact address and the URLs of a privacy policy and terms of service, shown to whoever authorizes the access: here, you. Then **Activate by linking accounts**, with the account to import: this [restricted mode](https://enablebanking.com/docs/api/linked-accounts/), for your own accounts and a non-commercial use, needs no contract and gives access to those accounts alone.
3. **ntfy.** On the Pi, from the project directory, create a token that can only use `monitoring`:

   ```bash
   docker compose exec ntfy ntfy token add --label="Bank import" n8n
   ```

4. **n8n credentials**, named exactly as here so the import links them:
   - `Enable Banking key` (*JWT Auth*): key type *PEM Key*, the content of the downloaded file as the private key, algorithm *RS256*. Then delete the file.
   - `Yuvomi API token` (*Header Auth*): name `Authorization`, value `Bearer <the token>`.
   - `ntfy access token` (*Header Auth*): name `Authorization`, value `Bearer <the token>`.
5. **Import**, on the Pi, from the project directory:

   ```bash
   docker compose exec -T n8n n8n import:workflow --input=/dev/stdin < config/n8n/bank-to-yuvomi.json
   ```

6. **In n8n**, open *Bank transactions to Yuvomi* and fill in **Settings**, which its note explains, then publish it. The bank goes by its name and country in [Enable Banking's list](https://enablebanking.com/open-banking-apis), and `since` comes after the last entry typed by hand.
7. **Open `https://n8n.<HOST_NAME>/webhook/bank-to-yuvomi`** in a browser, from the LAN or the tailnet. The bank asks for your agreement, then a page lists the accounts it opened, and the import runs.

A step that fails in the browser only shows `Error in workflow`: the reason is in the notification, and under **Executions** in n8n.

To stop, unpublish the workflow, then [revoke its access](SECURITY.md#secrets).

### The household organiser

Yuvomi (`https://family.<HOST_NAME>`) holds one household: whoever signs in shares its lists, meals, chores and budget with everyone else in it, so its sign-in is for the `household` group alone. It keeps everything in an encrypted SQLite database of its own.

- **Its administrators are appointed by hand.** Yuvomi reads no role from Authelia, lets no API token appoint an administrator, and makes an administrator of whoever opens its setup page first. So `scripts/yuvomi-bootstrap.py` creates that first account, for LLDAP's `admin`, with a random password it does not keep: Yuvomi links it to the first sign-in with `EMAIL`'s address. Everyone else gets a member's account at their first sign-in. An administrator of Yuvomi then turns on **System admin** for whoever is in LLDAP's `admin` group, under **Settings → Household → Members**, and the hook's log names who still waits for it. Leaving the group does not take the role back: an administrator does, in the same place. Password sign-in closes once an administrator has signed in through Authelia.
- **Its home leads to the other services**: the hook adds a quick link to each service of [the hub's list](#the-hub) that is enabled, named in `DEFAULT_LANGUAGE`, French or else English. One enabled later gets its own the next morning, at the next start, or after [`make people`](PEOPLE.md); one of a service since disabled is removed by hand, and comes back if the service is enabled again. Yuvomi hides quick links by default, so the hook also shows them on the household's default home, unless an administrator has already chosen one. Whoever has arranged their own home adds them there, under **Customize**.
- **Its calendar and Nextcloud's go both ways, over CalDAV, every 15 minutes.** The hook connects the assistant's [Family calendar](AI.md#the-family-calendar), with an app password of the account that owns it: that opens the Family calendar and those people show the family room, where a person's would open their whole Nextcloud. Another calendar is [connected by hand](INSTALLATION.md#9-the-other-one-time-steps). An event created in Yuvomi goes to Nextcloud only when that calendar is its target, chosen in the event or as each person's default.
- **Its tasks and the household's in Nextcloud go both ways too**, in the same way: the hook connects the [Family tasks](AI.md#the-family-calendar) list, which people can open in [their phone's own app](INSTALLATION.md#9-the-other-one-time-steps) and tick off there. The chores the assistant adds go to it. One added in Yuvomi does only when that list is its target, chosen in the task or as each person's default. Nextcloud gets the title, the notes, the date, the repetition, the priority and the tags, not who it is for, and shows the whole household a task sent there, one kept private in Yuvomi included.
- **Its contacts are the address books people share with "Family assistant"** in Nextcloud Contacts, read with that same account: nobody else's reach it, and what is changed in Yuvomi does not go back. One shared since appears the next morning, at the next start, or after [`make people`](PEOPLE.md), and the lists Nextcloud generates, of its accounts and of whom someone wrote to, stay off. When someone stops sharing one, the contacts already there stay until they are deleted in Yuvomi; shared again, it has to be turned on under **Settings → Household → Contact sync**.
- **Its budget is typed in by hand**, or filled from a bank account by [an n8n workflow](#bank-transactions-into-yuvomi).
- **People's photos come from LLDAP**: a sign-in brings none, so the hook gives each person theirs, once, and never over one they chose in Yuvomi. Yuvomi refuses one over 575 KB, and the hook's log then says whose.
- **Everyone in Yuvomi sees what it syncs**, an event marked private in the connected account's own calendar included: the Family calendar's are hidden from the others in Nextcloud, and not here.
- **Reminders set in Nextcloud stay there**: Yuvomi has its own, and neither shows nor changes the others.
- **Its screensaver shows the "Yuvomi" album of one administrator's Immich account**, on each signed-in device left idle, after five minutes unless that device says otherwise. The hook creates that album empty, and nothing shows until someone fills it: without an album, Yuvomi would draw from every photo of the account. Shared with others, the album shows the photos everyone puts in it.
- **Paperless is connected with the token of one administrator's account**, so Yuvomi's administrators search all that account may read: [every document](SECURITY.md#who-sees-which-document). The others see the documents and folders an administrator brings in, not the rest.
- **The [family assistant](AI.md#the-households-lists) is a member too**, "Assistant": it reads and fills the shopping lists, the chores and the meals, reads the pantry and the waste pickups, and may open the recipes, nothing else.
- **Each link is made once**, by the same hook, as soon as it can be: when its service runs and, for Immich and Paperless, when someone of the `admin` group has signed in there. The first of them by username lends their account, LLDAP's own `admin` only while the group has no one else. A link that an administrator removes or changes in Yuvomi stays as they left it. The assistant's is the exception: it is made at Yuvomi's first start alone. The public holidays are those of `DEFAULT_LANGUAGE`'s country.
- **No add-on module can be installed from its settings**: one runs in everyone's browser, with their session. `MODULES_ALLOW_WEB_INSTALL` stays at upstream's default, off.

### Feeds and watched pages

- **FreshRSS** keeps subscriptions, articles and read state in Postgres, over the internal `rss` network; `${DATA_LOCATION}/freshrss` holds only its config files and caches. It is on `frontend` too, because fetching arbitrary feeds is its job. The image's cron refreshes feeds twice an hour (`CRON_MIN=13,43`), and `scripts/freshrss-bootstrap.sh` switches WebSub off, since a hub's callback cannot pass `lan@docker`. The Debian image is used rather than `-alpine` because only it ships `mod_auth_openidc`, which runs the OIDC sign-in and hands FreshRSS the `preferred_username`, so every LLDAP account gets its own reading list. `/api/greader.php` stays outside that gate for reader apps, with `PASSWORD` as the API password.
- **changedetection.io** has no database: the watch list, the settings and the snapshot history are files under `${DATA_LOCATION}/changedetection`, so Backrest's read-only mount of that directory is its whole backup. It sits on `frontend` only, and `ALLOW_IANA_RESTRICTED_ADDRESSES=false` refuses a watch whose host resolves to a private, loopback or link-local address ([Security](SECURITY.md#changedetectionio-fetches-whatever-it-is-told-to)). `scripts/changedetection-bootstrap.sh` sets the ntfy `watches` topic as the default notification, appending only, so a hand-edited list keeps its entries. Only the plain HTTP fetcher runs: no headless browser container is deployed, so pages that render their content in JavaScript cannot be watched.

### The hub

`https://hub.<HOST_NAME>` is one page, for someone who has never seen the stack. Caddy's published image fills in `config/hub/site/index.html` with the name and groups Authelia sends: there is no code, account or data behind it. The bare `https://<HOST_NAME>` redirects to it.

- **The list is `config/hub/services.json`**: host, name and description in English and French, apps, address to paste and the steps around it, and the icon of its [quick link in Yuvomi](#the-household-organiser). It holds what people use day to day; administration stays on Homepage, but for the [ntfy topics](MONITORING.md#ntfy-topics): `config/hub/topics.json` lists them for the `admin` group, since subscribing is done on a phone. An app is listed only if its sign-in works with this stack on a current phone, and for that system alone; `prepare` links to a page to open first, such as the one that makes an app password, and an empty `server` is for an app that asks for no address; for the other services, the page explains how to put them on the home screen. `device` holds the steps for one that is no phone, such as [a Kobo](SECURITY.md#kobo-sync-skips-the-portal), shown with or without the VPN. A service shows for `household` or `app-<host>`, and only while one of the `profiles` that start it is selected. The `hub` service names them all in its `pi-pcloud.reconfigure-on` label, so `make enable` and `make disable` update the page.
- **It opens without the VPN**, since it explains how to join it, and to any account: without a service, it says whom to ask. No other rule that asks for a sign-in names no group ([Security](SECURITY.md#access-control-policies)).
- **It speaks of the VPN only to who needs it.** `without_vpn` marks a service that its `app-` group opens [from the internet](SECURITY.md#kavita-and-audiobookshelf-open-without-the-vpn). Someone offered nothing else sees neither the steps to join nor the apps, which cannot pass the portal.
- **"Connected" means that `/inside` answered**, a path on a router of its own behind `lan`. So it is true at home too, without the VPN. Traefik closes the connection after each answer and keeps this host off HTTP/3: a browser would otherwise go on using the one it opened before the VPN was on, and stay refused.
- **Every account gets a link to `about.html`**, what people should know: who can see their data, what the VPN sends through the Pi, backups, no guarantee, how to leave.
- **The language is the browser's**, English unless French comes first. A phone sees the steps and the store of its own system, a computer both.

After editing the list or a page, `make hub-check` reads them as each kind of account.

## Rationing CPU and memory

On the 16 GB reference Pi, four cores and the RAM are shared by 58 services, a local LLM included. With every service enabled, the `mem_limit`s add up to nearly three times the RAM, on purpose: they are ceilings on a service that misbehaves, not an allocation. What matters is who gives way first when the machine is short, and that is set by separate knobs, none of which substitutes for another. `make config` adds the ceilings up for the selection being made, graded against the host's RAM ([Choosing which services run](CONFIGURATION.md#choosing-which-services-run)), and `make doctor` reports what each container holds, its peak, and how often it reached its ceiling ([Monitoring](MONITORING.md#ceilings-and-what-psi-cannot-see)).

### CPU

`cpuset` is the isolation, `cpu_shares` the priority.

| Cores | Who | Why |
|---|---|---|
| `0` | Traefik, Headscale | The reverse proxy and the VPN control plane, kept off the cores the AI stack saturates |
| `0-1` | Pi-hole | Also `FTLCONF_misc_check_load: "false"`: FTL compares the *host* load average with the cores it can see |
| `1-3` | llama.cpp, Piper, Parakeet, Immich server, Nextcloud, Paperless-ngx | The compute set, kept off core 0 |
| `2-3` | immich-machine-learning | Narrower still; its `MACHINE_LEARNING_*_THREADS` match it |
| unpinned | everything else, Postgres and Unbound included | Arbitrated by shares. Postgres especially: `1-3` are the cores llama.cpp and Parakeet saturate, and every service waits on the database |

`cpu_shares` comes in four tiers (`x-cpu-prio-*`), ordered by **who waits on whom**, not by appetite:

| Tier | Weight | Who |
|------|--------|-----|
| critical | 4096 | Traefik, socket-proxy, Pi-hole, Unbound, Authelia, LLDAP, Postgres, Redis, Headscale, Tailscale, Gluetun, ntfy |
| normal | 1024 | everything not listed in another tier |
| batch | 256 | qBittorrent, Prowlarr, Kapowarr, Lidarr, Trackhop, yubal, digarr, StremThru, FreshRSS, SearXNG, changedetection.io, Maigret, Trilium, Forgejo, Paperless-ngx, Element Web, Prometheus, Grafana, Backrest |
| idle | 128 | llama.cpp, Piper, Parakeet, immich-machine-learning, Open WebUI, Agentgateway |

The model services want the most CPU and get the least: a DNS answer or a healthcheck blocked behind an inference is what breaks the stack, and an inference that finishes a second later breaks nothing. Weights only count under contention, so this costs nothing on an idle box.

### Memory

- **`mem_limit`** is the ceiling, on every service, and it counts page cache and shared memory, not just anonymous pages: a tight limit on an I/O-heavy service buys nothing and costs re-reads.
- **`oom_score_adj`** only speaks at kill time, in three tiers (`x-oom-score-*`): **−1000**, never killed: Traefik, socket-proxy, ddns-updater, Pi-hole, Unbound, Authelia, LLDAP, Postgres, Redis, Headscale, Tailscale. **−500**: Vaultwarden, ntfy, Beszel and its agent, Uptime Kuma, Backrest. **+500**, killed first: everything else.
- **`mem_reservation`** (cgroup v2 `memory.low`): the kernel reclaims from cgroups over their reservation before touching one under it. It is on a short list: Traefik, Pi-hole, Unbound, Authelia, LLDAP, Postgres (768 MB), Redis, Headscale, Tailscale, Gluetun, Vaultwarden, ntfy, and OpenClaw (1 GB). The total, about 2.3 GB, stays a small fraction of RAM on purpose: the protection is proportional, so reserving everywhere protects nothing. The model services have none: their pages are the ones to evict first.
- **`memswap_limit`** on the services that swap measurably or whose limit could fill the swap file: llama.cpp, Parakeet, Immich server and machine learning, Open WebUI, Backrest, Postgres. Left unset, Docker allows a container as much swap as its `mem_limit`, so one idle model server could fill the file. The value is memory *plus* swap: llama.cpp's `mem_limit: 6g` with `memswap_limit: 8g` is a 2 GB swap ceiling, and a `memswap_limit` equal to `mem_limit` disables swap, which `tests/compose-invariants.py` refuses. Sized against `SWAP_SIZE_MB` ([Configuration](CONFIGURATION.md#host-swap)), not against RAM.

`mem_swappiness` is not used and cannot be: cgroup v2 has no per-cgroup swappiness, and Docker discards it with a warning. The global `vm.swappiness = 10` in `config/sysctl.d/pi-pcloud.conf` is the only lever.

### Swap, and zswap in front of it

The swap file, `/var/swap` on the system disk, is sized by `SWAP_SIZE_MB` (8192 by default); why a full one is expected here is in [Configuration](CONFIGURATION.md#host-swap). `scripts/configure-kernel-params.sh` adds these to the kernel command line, effective at the next reboot:

| Parameter | Why |
|-----------|-----|
| `psi=1` | The Pi kernel ships pressure stall information disabled, so `/proc/pressure` and every cgroup's `memory.pressure` are absent without it ([Monitoring](MONITORING.md#memory-pressure-psi)) |
| `zswap.enabled=1`, `zswap.max_pool_percent=20` | zswap is built in but off. An evicted page is compressed and kept in RAM, and only reaches the disk once the pool (20% of RAM) is full |
| `zswap.shrinker_enabled=1` | Not the default, and more important than the pool size: without it a full pool stops accepting pages and stays full of whatever arrived first, typically cold model weights. The shrinker writes those back to disk |

The compressor stays at the built-in `lzo`: zstd and lz4 are modules on this kernel while zswap is built in, so `zswap.compressor=zstd` on the boot line is read before the module exists and silently falls back to lzo.

## Backups

Backrest takes the nightly backup of application data and database dumps; the media folders are not backed up. Schedules, retention, restore and how failures are noticed: [Backups](BACKUP.md#what-is-backed-up).

## Deliberate limits

This is a **single-instance design**: one Pi, no clustering, no replication, no failover. Resilience comes from backups, not redundancy: a dead Pi is restored onto a new one from the S3 repository.
