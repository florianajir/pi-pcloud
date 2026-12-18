<div align="center">

<img src="docs/assets/banner.png" alt="pi-pcloud — your cloud, your data, your control" width="820">

**Your own private cloud, on a Raspberry Pi.**
Photos, files, documents, passwords, a family chat with its own assistant, VPN, ad-blocking DNS and backups — one command, no subscription, your data on your own hardware.

[![CI](https://github.com/florianajir/pi-pcloud/actions/workflows/ci.yml/badge.svg)](https://github.com/florianajir/pi-pcloud/actions/workflows/ci.yml)
[![CodeQL](https://github.com/florianajir/pi-pcloud/actions/workflows/codeql.yml/badge.svg)](https://github.com/florianajir/pi-pcloud/actions/workflows/codeql.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Dependabot](https://badgen.net/badge/icon/dependabot?icon=dependabot&label)](https://github.com/florianajir/pi-pcloud/actions/workflows/dependabot/dependabot-updates)

[Quick start](#quick-start) · [What you get](#what-you-get) · [The assistant](#a-family-assistant-in-your-chat) · [Documentation](docs/README.md)

</div>

---

## Quick start

```bash
curl -fsSL https://raw.githubusercontent.com/florianajir/pi-pcloud/main/install.sh | sh
```

The installer checks prerequisites, clones the repo, asks only for what it cannot detect (domain, Cloudflare token, admin password), lets you pick which services to run, and deploys. Expect 5–10 minutes on a Pi 5.

Then open `https://lldap.<HOST_NAME>` to create your users, and `https://auth.<HOST_NAME>` to log in.

Prefer doing it by hand? See the [Installation guide](docs/INSTALLATION.md).

## What you get

- **One login for everything.** Authelia SSO + LLDAP directory, with 2FA on the admin surfaces. Services speak OIDC where they can, forward-auth where they can't.
- **Real HTTPS, everywhere.** Traefik terminates TLS with wildcard Let's Encrypt certificates issued over the Cloudflare DNS challenge, so nothing but `443` (TCP, plus UDP for HTTP/3) ever has to reach the internet.
- **Private DNS.** Pi-hole filters ads and trackers for your whole LAN; Unbound resolves recursively from the root servers, so most queries reach no DNS provider.
- **Reachable from anywhere, exposed to no one.** Headscale runs your own Tailscale control plane; everything but the login portal is restricted to your LAN and your tailnet.
- **Backups you can restore.** Backrest (restic) snapshots app data and databases nightly, encrypted and deduplicated, to any S3-compatible bucket.
- **Alerts on your phone.** Beszel watches the hardware, Uptime Kuma watches the services *through* Traefik, Prometheus records what they were doing at the time, and everything pushes to ntfy — split into muteable topics.
- **A family assistant in your chat.** `@assistant` lives in the household's encrypted Matrix chat and works with each person's own services: calendar, files and contacts in Nextcloud, photos in Immich, documents in Paperless-ngx, reminders, web search and the server's health. [What it can do](#a-family-assistant-in-your-chat).
- **An AI chat, local by default.** Open WebUI, with speech in and out on the Pi and a tool that reports the machine's health, gets its models from Agentgateway — one OpenAI-compatible endpoint with virtual keys, which your editor and scripts share and which also federates MCP tool servers. The gateway's config decides where chat answers come from: llama.cpp on the Pi's CPU out of the box, Groq or OpenRouter once their keys are set and an admin offers their models.

### Why not something else?

| | pi-pcloud | Manual install | Umbrel / CasaOS |
|---|---|---|---|
| Setup effort | one command | days of glue work | one command |
| HTTPS + SSO + DNS pre-wired | ✅ | ❌ | partial |
| Plain Docker Compose you can read | ✅ | ✅ | ❌ app store |
| Reproducible from Git, scriptable | ✅ | depends | ❌ |

## A family assistant in your chat

Once signed in to the chat in Element (web, or Element X on a phone), everyone with an account can open a private, encrypted conversation with `@assistant`, and mention it in the family room. Behind it is [OpenClaw](https://github.com/openclaw/openclaw), with tools of this stack's own that reach each person's accounts:

| Capability | Ask, for example | Needs |
|------------|------------------|-------|
| **Calendar** — reads and adds events, shared calendars included | "Add the dentist on Tuesday at 9" | Nextcloud |
| **Files** — finds, reads and saves files, attachments included | "Find the lease and send it to me" | Nextcloud |
| **Contacts** — numbers, emails and addresses | "What's the plumber's number?" | Nextcloud |
| **Photos** — searches by what they show, in any language, and sends the closest; every morning, that day in past years | "Photos of Léa skiing" | Immich |
| **Documents** — full-text search and reading, scans included | "How much was the March electricity bill?" | Paperless-ngx |
| **Reminders** — in the conversation, or in a family member's | "Remind Alex at 6 to take the bins out" | — |
| **Web search** — answers with its source | "When does the pool open on Sundays?" | — |
| **Server health** — admins also get services, backups and devices | "Is the server OK?" | system-tools |
| **Voice notes** — transcribed on the Pi, answered aloud as well as in writing | a voice message | Parakeet; Piper for the spoken answer |
| **Memory** — kept per person, versioned with a shared knowledge base | "Remember that Léa is allergic to peanuts" | Forgejo, for the versioning |
| **Accounts and breaches** — a username search on request, and a weekly check of each person's email address | "Which sites have an account named …?" | Maigret |

- **One agent per person.** Each assistant has its own memory and reaches only its person's accounts, with their permissions. The family room's agent has none of anyone's files, photos or documents.
- **Nothing to run, no route out.** No tool executes code or fetches a URL, its networks are internal, and its config is read-only. What leaves goes through other services: its web searches through SearXNG, its username searches through maigret, and its turns to the model.
- **A cloud model.** It thinks on Gemini, with OpenRouter as a fallback, so what you send it and what its tools return leave the Pi — listed in [What leaves your network](#what-leaves-your-network). Photos it finds go to you, never to the model.

Enable `openclaw` and set `GEMINI_API_KEY`: see [the family assistant](docs/AI.md#the-family-assistant-openclaw).

## The stack

| Category | Services |
|----------|----------|
| **Cloud & storage** | Nextcloud, Immich, Paperless-ngx, Vaultwarden, Forgejo, n8n, ntfy |
| **Communication** | Matrix chat: Tuwunel (homeserver) + Element Web, voice and video calls through LiveKit, with the family assistant as `@assistant` |
| **Network & access** | Traefik, Authelia, LLDAP, Headscale + Headplane, Tailscale |
| **DNS & filtering** | Pi-hole, Unbound |
| **Download & media** | qBittorrent, Prowlarr, Kapowarr, Lidarr, Shelfmark, Kavita, Audiobookshelf, Navidrome, Trackhop, yubal, FreshRSS, AIOStreams + AIOMetadata, StremThru, Gluetun |
| **Notes & knowledge** | Trilium, changedetection.io |
| **Search** | SearXNG, Maigret (username search) |
| **AI** | OpenClaw (family assistant), Open WebUI, Agentgateway, llama.cpp, Piper (TTS), Parakeet (STT), system-tools |
| **Monitoring & backup** | Beszel, Uptime Kuma, Prometheus + Grafana, Homepage, Backrest, Dockhand |
| **Infrastructure** | PostgreSQL, Redis (Valkey), ddns-updater, socket-proxy |

You don't have to run all of it. Core infrastructure always starts; every other service is toggled per-install with `make enable` / `make disable`, or the `make config` checklist — see [Choosing which services run](docs/CONFIGURATION.md#choosing-which-services-run).

## Requirements

| | |
|---|---|
| **Hardware** | Raspberry Pi 5, 8 GB RAM minimum — 16 GB recommended for the full stack |
| **Storage** | NVMe SSD HAT recommended (MicroSD degrades fast under continuous I/O) |
| **Domain** | A domain on Cloudflare (free tier) + an API token with `Zone → DNS → Edit` |
| **Software** | Docker and the Compose plugin — the installer offers to add them |
| **Router** | Forward `443/tcp`. Optionally `443/udp` for HTTP/3, and `41641/udp` + `3478/udp` for direct VPN links. For IPv6, allow inbound `443/tcp` (and `443/udp`) to the Pi in the IPv6 firewall — there is nothing to forward |
| **Off-site backup** | An S3-compatible bucket (optional but recommended) |
| **Family assistant** | A Gemini API key, and optionally an OpenRouter one as a fallback — only if you run `openclaw` |

## What leaves your network

Your files, photos, passwords and chat stay on the Pi. These are the exceptions:

| What | Goes to | When |
|------|---------|------|
| DNS records for your domain, and the certificate challenge | Cloudflare (DNS only, never proxied) and Let's Encrypt | Always |
| A request every five minutes, to learn the public address the DNS records must carry | ipify, icanhazip, ident.me, nnev.de, wtfismyip and SeeIP over HTTPS, and Cloudflare and OpenDNS resolvers, rotated by ddns-updater | Always |
| A share of DNS queries | Cloudflare and Quad9, as Pi-hole's fallback upstreams — remove them in `PIHOLE_DNS_UPSTREAMS` ([why](docs/NETWORKING.md#the-dns-pipeline)) | By default |
| `headscale.<HOST_NAME>` lookups from tailnet devices | Cloudflare and Quad9, straight from the device ([why](docs/TAILSCALE.md#remote-networks-numbered-like-yours)) | Always |
| VPN traffic between two devices that cannot connect directly | Tailscale's public DERP relays, end-to-end encrypted | When a direct link fails |
| Backups | Your S3 bucket, encrypted by restic before upload | If configured |
| Every 15 minutes, a listing of the Drive folders you chose, then a download of each new or edited file and the order to trash it from a `move` folder; files come in, nothing is uploaded | Google Drive, with your account's token ([details](docs/ARCHITECTURE.md#google-drive-folders-into-paperless)) | If you import the n8n workflow |
| The domain of each login saved in Vaultwarden | That site, from the Pi's address, to fetch its icon for the Bitwarden clients; cached 30 days | If `vaultwarden` runs |
| Messages, photos and documents sent to `@assistant` | Google Gemini, then OpenRouter once the free quota is spent ([details](docs/AI.md#the-family-assistant-openclaw)) | If `openclaw` runs |
| What the assistant reads in a person's Nextcloud when they ask: a file's content, the events of the days asked — titles, times, places and notes — in their calendars and those shared with them, or the contacts matching a search in their address books — names, numbers, emails, addresses, birthdays, groups and notes, never photos | The assistant's model, as above ([details](docs/AI.md#nextcloud)) | If `openclaw` and `nextcloud` run |
| The server's status, when someone asks `@assistant` for it: readings, container names, backup results, and for admins the tailnet devices and their owners | The assistant's model, as above ([details](docs/AI.md#the-servers-status)) | If `openclaw` and `system-tools` run |
| When a person asks their assistant for their photos: for a day, who Immich recognised in each, the place and the album names; for a search, the date and place of the closest matches, the names of the people asked for, and up to five names Immich matches to one that is ambiguous — never the photos themselves, and nothing for the morning photos, which do not use the model | The assistant's model, as above ([search](docs/AI.md#photo-search), [a day](docs/AI.md#photos-from-a-year-ago)) | If `openclaw` and `immich-server` run |
| When a person asks their assistant to find or read a document: the title, date, tags and an excerpt of the best matches in Paperless-ngx, and the text of a document read | The assistant's model, as above ([details](docs/AI.md#document-search)) | If `openclaw` and `paperless` run |
| Chats on a Groq or OpenRouter model, from Open WebUI or your own clients, through the gateway's `/groq/v1` and `/openrouter/v1` routes | Groq, OpenRouter | If their keys are set and you pick one of their models |
| Web searches from the chat or the dashboard | The public engines SearXNG queries, from the Pi's address; Wikipedia, Wikidata and OpenStreetMap also receive this project's repository URL in the User-Agent | If `searxng` runs |
| Usernames searched in Maigret | Every site it checks — the 500 most visited by default, its whole list in full mode — from the Pi's address. Its site list is refreshed from GitHub at each start, and its pages load their scripts, styles and images from public CDNs in your browser. What the assistant's maigret search returns — sites and profile links — goes to its model. The weekly check sends the part before the @ of each chat user's email address the same way | If `maigret` runs |
| The email address of everyone who uses the chat, once a week | XposedOrNot, which answers with the known data breaches that exposed it ([details](docs/AI.md#the-weekly-check)) | If `maigret` and `openclaw` run |
| Torrent and indexer traffic | Your VPN provider, through Gluetun | If a download service runs |
| Stream lookups from Stremio | Your debrid service and the add-ons AIOStreams queries | If `aiostreams` runs |
| Book titles and authors you search in Shelfmark | Open Library, plus Google Books and Hardcover when their keys are set, through your VPN provider when Gluetun runs | If `shelfmark` runs |
| Artist and album searches, and the MusicBrainz IDs of the artists you follow, to list their releases | Lidarr's metadata server, run by the Lidarr project, and the hosts of the cover art it links, from the Pi's address | If `lidarr` runs |
| The names of the artists and albums you browse, for biographies, photos and similar artists; what you play, only for someone who links a ListenBrainz or Last.fm account in their settings | Deezer and ListenBrainz; Last.fm for the scrobbles of whoever linked it | If `navidrome` runs |
| The playlists of the streaming accounts each person connects, read from those services; the title and artist of the songs being matched, to find their ISRC and their release | The streaming services connected (Google's YouTube Data API for YouTube Music), Deezer's public catalogue and MusicBrainz | If `trackhop` runs |
| The YouTube Music playlists followed and the songs downloaded from them; the title and artist of each song, for its lyrics | YouTube, and lrclib.net, from the Pi's address | If `yubal` runs |

Speech-to-text and text-to-speech run on the Pi, for Open WebUI and the assistant alike: no recording and no spoken reply leaves it. Open WebUI's chat on the local model sends nothing out either.

## Scope

pi-pcloud is one person's home setup, published. It targets a Raspberry Pi 5 on Raspberry Pi OS; other hardware may work but is not tested. There are no versioned installs: the installer clones `main`, `make update` follows it, and the monthly [releases](https://github.com/florianajir/pi-pcloud/releases) are dated changelogs to read before updating.

The download services (qBittorrent, Prowlarr, Kapowarr, Lidarr, Shelfmark and the Stremio add-ons) are general-purpose tools, and Prowlarr starts with no indexer. Which sources you add, and what you download, is your responsibility under the law where you live.

## Everyday use

`make install` puts a `pi-pcloud` command on your `PATH`, so these work from any directory (`pi-pcloud status` = `make status`).

| Task | Command |
|------|---------|
| Start / stop | `make start` / `make stop` |
| Follow logs | `make logs` |
| Health at a glance | `make status`, `make doctor` |
| Turn a service on/off | `make enable <service>` / `make disable <service>` |
| Update code and images | `make update` |
| Update the images only | `make update-images` |

Full list: [Commands reference](docs/COMMANDS.md).

## Documentation

Everything lives in **[docs/](docs/README.md)** — start there. The pages people open first:

[Installation](docs/INSTALLATION.md) · [Configuration](docs/CONFIGURATION.md) · [Commands](docs/COMMANDS.md) · [Backups & restore](docs/BACKUP.md) · [Security](docs/SECURITY.md) · [Troubleshooting](docs/TROUBLESHOOTING.md)

## Contributing

Issues and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and [AGENTS.md](AGENTS.md) for the conventions this repository holds itself to. Found a vulnerability? Follow the [security policy](.github/SECURITY.md) instead of opening an issue.

## License

[MIT](LICENSE) © Florian Ajir
