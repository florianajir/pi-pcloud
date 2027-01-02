<div align="center">

<img src="docs/assets/banner.png" alt="pi-pcloud — your cloud, your data, your control" width="820">

**Your own private cloud, on a Raspberry Pi.**
Photos, files, documents, passwords, a family chat with its own assistant, VPN, ad-blocking DNS and backups — one command, no subscription, your data on your own hardware.

[![CI](https://github.com/florianajir/pi-pcloud/actions/workflows/ci.yml/badge.svg)](https://github.com/florianajir/pi-pcloud/actions/workflows/ci.yml)
[![CodeQL](https://github.com/florianajir/pi-pcloud/actions/workflows/codeql.yml/badge.svg)](https://github.com/florianajir/pi-pcloud/actions/workflows/codeql.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Dependabot](https://badgen.net/badge/icon/dependabot?icon=dependabot&label)](https://github.com/florianajir/pi-pcloud/actions/workflows/dependabot/dependabot-updates)

[Website](https://florianajir.github.io/pi-pcloud/) · [Quick start](#quick-start) · [What you get](#what-you-get) · [The assistant](#a-family-assistant-in-your-chat) · [Documentation](docs/README.md)

</div>

---

## Quick start

```bash
curl -fsSL https://github.com/florianajir/pi-pcloud/releases/latest/download/install.sh | sh
```

The installer checks prerequisites, clones the repo, asks for the eight required settings (domain, email, Cloudflare token and zone ID among them; timezone, LAN address, admin user and a generated password are offered as defaults), lets you pick which services to run, and deploys. Expect 5–10 minutes on a Pi 5.

Then open `https://lldap.<HOST_NAME>` as `admin` to create your users and add the people who live with you to the `household` group, and `https://auth.<HOST_NAME>` to log in. LLDAP's page asks for a second factor, which Authelia enrols by email; [without SMTP](docs/INSTALLATION.md#1-create-your-users-in-lldap), one command on the Pi does it.

Prefer doing it by hand? See the [Installation guide](docs/INSTALLATION.md).

## What you get

<img src="docs/assets/map.png" alt="The stack drawn as a house on a Raspberry Pi 5, one room per function: sign-in, VPN and DNS, photos and files, music, chat, AI, books, films, downloads, web, notes and code, backups, monitoring" width="820">

- **One login for everything.** Authelia SSO + LLDAP directory, with 2FA on the admin surfaces. Services speak OIDC where they can, forward-auth where they can't.
- **Real HTTPS, everywhere.** Traefik terminates TLS with wildcard Let's Encrypt certificates issued over the Cloudflare DNS challenge, so nothing but `443` (TCP, plus UDP for HTTP/3) ever has to reach the internet.
- **Private DNS.** Pi-hole filters ads and trackers for your whole LAN; Unbound resolves recursively from the root servers, so most queries reach no DNS provider.
- **Reachable from anywhere, exposed to no one.** Headscale runs your own Tailscale control plane; everything but the login portal and the page that shows people how to join is restricted to your LAN and your tailnet. Two exceptions wait for you to name someone: [books and audiobooks](docs/SECURITY.md#kavita-and-audiobookshelf-open-without-the-vpn), behind the portal, but for [a Kobo e-reader](docs/SECURITY.md#kobo-sync-skips-the-portal), which has a key.
- **A page to start from.** `hub.<HOST_NAME>` shows each person the services they can open, the app to install for each one, and how to put their phone on the VPN, in English or French.
- **Backups you can restore.** Backrest (restic) snapshots app data and databases nightly, encrypted and deduplicated, to any S3-compatible bucket.
- **Alerts on your phone.** Beszel watches the hardware, Uptime Kuma watches the services *through* Traefik, Prometheus records what they were doing at the time, and everything pushes to ntfy — split into muteable topics.
- **A family assistant in your chat.** `@assistant` lives in the household's encrypted Matrix chat and works with each person's own services: calendar, files and contacts in Nextcloud, photos in Immich, documents in Paperless-ngx, the household's lists in Yuvomi, reminders, web search and the server's health. [What it can do](#a-family-assistant-in-your-chat).
- **An AI chat, local by default.** Open WebUI, with speech in and out on the Pi, behind Agentgateway: one OpenAI-compatible endpoint with per-client keys that your editor and scripts share, plus one MCP endpoint. Answers come from llama.cpp on the Pi's CPU, or from OpenRouter once its key is set and an admin offers its models.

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
| **Calendar** — reads and adds events, shared calendars and the household's Family calendar included | "Add the dentist on Tuesday at 9" | Nextcloud |
| **Files** — finds, reads and saves files, attachments included | "Find the lease and send it to me" | Nextcloud |
| **Contacts** — numbers, emails and addresses | "What's the plumber's number?" | Nextcloud |
| **Photos** — searches by what they show, in any language, and sends the closest; every morning, that day in past years | "Photos of Léa skiing" | Immich |
| **Documents** — full-text search and reading, scans included | "How much was the March electricity bill?" | Paperless-ngx |
| **Household lists** — what to buy, who does which chore, the week's meals, what is in the pantry, which bin goes out | "Add milk and eggs to the list" | Yuvomi |
| **Reminders** — in the conversation, or in a family member's | "Remind Alex at 6 to take the bins out" | — |
| **Web search** — answers with its source | "When does the pool open on Sundays?" | — |
| **Server health** — admins also get services, backups and devices | "Is the server OK?" | system-tools |
| **Voice notes** — transcribed on the Pi, answered aloud as well as in writing | a voice message | Parakeet; Piper for the spoken answer |
| **Memory** — kept per person, versioned with a shared knowledge base | "Remember that Léa is allergic to peanuts" | Forgejo, for the versioning |
| **Accounts and breaches** — a username search on request, and a weekly check of each person's email address | "Which sites have an account named …?" | Maigret |

- **One agent per person.** Each assistant has its own memory and reaches only its person's accounts, with their permissions. The family room's agent has none of anyone's files, photos or documents, and only the calendars shared with it.
- **Nothing to run, no route out.** No tool executes code or fetches a URL, its networks are internal, and its config is read-only. What leaves goes through other services: its web searches through SearXNG, its username searches through maigret, and its turns to the model.
- **A cloud model.** It thinks on Gemini, with OpenRouter as a fallback, so what you send it and what its tools return leave the Pi — listed in [What leaves your network](#what-leaves-your-network). It can use [a model on your own computer](docs/AI.md#a-model-on-your-own-computer) first, whenever that computer is on. Photos it finds go to you, never to the model.

Enable `openclaw` and set `GEMINI_API_KEY`: see [the family assistant](docs/AI.md#the-family-assistant-openclaw).

## The stack

| Category | Services |
|----------|----------|
| **Cloud & storage** | Nextcloud, Immich, Paperless-ngx, Vaultwarden, Forgejo, n8n |
| **Household** | Yuvomi: shopping lists, meals, chores, budget, shared calendar and contacts |
| **Communication** | Matrix chat: Tuwunel (homeserver) + Element Web, voice and video calls through LiveKit, with the family assistant as `@assistant` |
| **Network & access** | Traefik, Authelia, LLDAP, Headscale + Headplane, Tailscale |
| **DNS & filtering** | Pi-hole, Unbound |
| **Download & media** | qBittorrent, Prowlarr, Kapowarr, Lidarr, Shelfmark, Kavita, Audiobookshelf, Navidrome, Trackhop, yubal, digarr, FreshRSS, AIOStreams + AIOMetadata, StremThru, Gluetun |
| **Notes & knowledge** | Trilium, changedetection.io |
| **Search** | SearXNG, Maigret (username search) |
| **AI** | OpenClaw (family assistant), Open WebUI, Agentgateway, llama.cpp, Piper (TTS), Parakeet (STT), system-tools |
| **Monitoring & backup** | Beszel, Uptime Kuma, Prometheus + Grafana, ntfy, Homepage, the hub, Backrest, Dockhand |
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
| DNS records for your domain, and the certificate challenge | Cloudflare (DNS only, never proxied), Let's Encrypt | Always |
| A lookup of the public address, every five minutes for those records and every 15 for the LAN allowlist | The services ddns-updater rotates through: ipify, icanhazip, ident.me, nnev.de, wtfismyip, SeeIP, and Cloudflare's and OpenDNS's resolvers; ipify and icanhazip for the allowlist | Always |
| A share of DNS queries | Cloudflare and Quad9, Pi-hole's fallback upstreams; remove them in `PIHOLE_DNS_UPSTREAMS` ([why](docs/NETWORKING.md#the-dns-pipeline)) | By default |
| `headscale.<HOST_NAME>` lookups from tailnet devices | Cloudflare and Quad9, from the device ([why](docs/TAILSCALE.md#remote-networks-numbered-like-yours)) | Always |
| VPN traffic between two devices that cannot connect directly | Tailscale's public DERP relays, end-to-end encrypted | When a direct link fails |
| The commit the Pi runs, to compare it with the latest release | GitHub's API, unauthenticated ([details](docs/MONITORING.md#update-notifications)) | Once a day |
| Backups | Your S3 bucket, encrypted by restic before upload | If configured |
| Password resets, 2FA enrolment, sharing and alert emails | Your SMTP provider ([who sends what](docs/EMAIL.md#who-sends-what)) | If `SMTP_HOST` is set |
| A listing of the chosen Drive folders every 15 minutes, then a download of each new or edited file, and its removal to the trash when it sits in a `move` folder; nothing is uploaded | Google Drive, with your account's token ([details](docs/ARCHITECTURE.md#google-drive-folders-into-paperless)) | If you import the n8n workflow |
| A request, every morning, for the transactions of the chosen bank accounts, whose amounts, dates and names pass through this aggregator | Enable Banking, then your bank ([details](docs/ARCHITECTURE.md#bank-transactions-into-yuvomi)) | If you import the n8n workflow |
| The domain of each login saved in Vaultwarden, to fetch its icon (cached 30 days) | That site, from the Pi | If `vaultwarden` runs |
| The chat's address, `chat.<HOST_NAME>` | Element's website, when someone taps the hub's link to Element X on a phone without the app | If `tuwunel` runs |
| The country of Yuvomi's public holidays, `DEFAULT_LANGUAGE`'s unless someone changes it | OpenHolidays | If `yuvomi` runs |
| The place set for Yuvomi's weather, and the address of a page or service given to it for a recipe or a logo; a request for its release notes when someone opens them | Open-Meteo, that site, GitHub's API | If `yuvomi` runs and someone uses them |
| Yuvomi's notifications, encrypted for the device that receives them | The push service of that device's browser | If `yuvomi` runs and someone turns them on |
| The map areas someone opens in Immich | Immich's map tile server, from their browser or app | If `immich-server` runs |
| What people send `@assistant`, and what its tools return to it: the [files, events and contacts](docs/AI.md#nextcloud) asked about, the [server's status](docs/AI.md#the-servers-status) (with tailnet devices and their owners for admins), the dates, places, people and album names of [photos](docs/AI.md#photo-search) — never the photos, [document](docs/AI.md#document-search) excerpts, the household's [lists, chores, meals, pantry and waste pickups](docs/AI.md#the-households-lists), username-search results | Google Gemini, then OpenRouter when Gemini answers 429 or 503; neither while [your own computer](docs/AI.md#a-model-on-your-own-computer) answers ([details](docs/AI.md#the-family-assistant-openclaw)) | If `openclaw` runs, and each tool's service |
| The email address of each chat user, once a week | XposedOrNot, for the breaches that exposed it; the part before the @ also goes through Maigret ([details](docs/AI.md#the-weekly-check)) | If `maigret` and `openclaw` run |
| Usernames searched in Maigret | Every site it checks (the 500 most visited by default), from the Pi; its site list comes from GitHub at each start, and its pages load assets from public CDNs | If `maigret` runs |
| Prompts sent to the gateway's [`auto`](docs/AI.md#one-name-for-every-client-auto) model by Trilium, n8n, Open WebUI or another client, with the notes or data they contain | Google Gemini, then OpenRouter when Gemini answers 429 or 503; neither while [your own computer](docs/AI.md#a-model-on-your-own-computer) answers | If a client picks `auto` |
| Chats on an OpenRouter model, through the gateway's `/openrouter/v1` route | OpenRouter | If its key is set and a client picks one of its models |
| Web searches from the chat or the dashboard | The engines SearXNG queries, from the Pi; Wikipedia, Wikidata and OpenStreetMap also get this project's URL in the User-Agent | If `searxng` runs |
| Torrent and indexer traffic | Your VPN provider, through Gluetun | If a download service runs |
| A request for the current list of VPN servers | Your VPN provider, through the tunnel | If Gluetun runs, after each day of uptime |
| Stream lookups from Stremio | Your debrid service and the add-ons AIOStreams queries | If `aiostreams` runs |
| Book titles and authors searched in Shelfmark | Open Library, plus Google Books and Hardcover when their keys are set; through the VPN when Gluetun runs | If `shelfmark` runs |
| The start of each sync of a Kobo with Kavita, and what the e-reader asks its store, with its sign-in there; only the start once its owner turns off “Forward to Kobo” | Kobo's store, from the Pi | If `kavita` runs and someone syncs a Kobo |
| Artist and album searches, and the MusicBrainz IDs of followed artists | Lidarr's metadata server and the cover-art hosts it links, from the Pi | If `lidarr` runs |
| The artists and albums browsed, for biographies and similar artists; what a person plays, if they link a scrobbling account | Deezer, ListenBrainz; Last.fm for whoever links it | If `navidrome` runs |
| The playlists of each connected streaming account, and the title and artist of the songs being matched | The connected services (YouTube Data API for YouTube Music), Deezer's catalogue, MusicBrainz | If `trackhop` runs |
| The followed YouTube Music playlists and their songs, and each song's title and artist for its lyrics | YouTube, lrclib.net, from the Pi | If `yubal` runs |
| Each scan's top artists, genres and listening counts, from the history a person connects | The gateway's [`auto`](docs/AI.md#one-name-for-every-client-auto) model: Google Gemini or OpenRouter, unless your own computer answers | If `digarr` runs with `agentgateway` |
| The artists and albums suggested or searched, for their identity, genres, covers and previews; the requests of each listening account a person links | MusicBrainz, Wikidata, TheAudioDB, Deezer, iTunes; ListenBrainz, Last.fm or Spotify for whoever links it, and Spotify's player in their browser | If `digarr` runs |

Speech-to-text and text-to-speech run on the Pi, for Open WebUI and the assistant alike: no recording and no spoken reply leaves it. Open WebUI's chat on the local model sends nothing out either.

The stack turns off the usage statistics of the services that collect them, and the update checks that have a setting ([Security](docs/SECURITY.md#operating-it)).

## Scope

pi-pcloud is one person's home setup, published. It targets a Raspberry Pi 5 on Raspberry Pi OS; other hardware may work but is not tested. An install follows the [releases](https://github.com/florianajir/pi-pcloud/releases): the installer sets up the latest one and `make update` moves to the next. One is published each day `main` moves and passes CI. Read its notes before updating: *Action required before updating* lists any manual step. Releases are dated points on `main`, with no maintained branches behind them. Watch the repository's releases (**Watch → Custom → Releases**) to be told when there is something to update.

The download services (qBittorrent, Prowlarr, Kapowarr, Lidarr, Shelfmark and the Stremio add-ons) are general-purpose tools, and Prowlarr starts with no indexer. Which sources you add, and what you download, is your responsibility under the law where you live.

## Everyday use

`make install` puts a `pi-pcloud` command on your `PATH`, so these work from any directory (`pi-pcloud status` = `make status`).

| Task | Command |
|------|---------|
| Start / stop | `make start` / `make stop` |
| Follow logs | `make logs` |
| Health at a glance | `make status`, `make doctor` |
| Turn a service on/off | `make enable <service>` / `make disable <service>` |
| Apply LLDAP's groups, after [adding or removing someone](docs/PEOPLE.md) | `make people` |
| Update to the latest release | `make update` |
| Update the images only | `make update-images` |

Full list: [Commands reference](docs/COMMANDS.md).

## Documentation

Everything lives in **[docs/](docs/README.md)** — start there. The pages people open first:

[Installation](docs/INSTALLATION.md) · [People](docs/PEOPLE.md) · [Configuration](docs/CONFIGURATION.md) · [Commands](docs/COMMANDS.md) · [Backups & restore](docs/BACKUP.md) · [Security](docs/SECURITY.md) · [Troubleshooting](docs/TROUBLESHOOTING.md)

## Contributing

Issues and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and [AGENTS.md](AGENTS.md) for the conventions this repository holds itself to. Found a vulnerability? Follow the [security policy](.github/SECURITY.md) instead of opening an issue.

## License

[MIT](LICENSE) © Florian Ajir
