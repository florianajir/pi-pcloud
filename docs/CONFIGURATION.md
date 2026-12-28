# Configuration

Everything is configured through `.env` at the root of the repository, created from `.env.dist` by the [installer](INSTALLATION.md) or by hand. Validate it with `make check-env` and apply a change with `make restart`.

> **Value syntax.** No `$`, no ` #` (whitespace then hash), no trailing `\`, no surrounding quotes and no leading or trailing whitespace. Docker Compose interpolates, truncates or strips each of these, while the bootstrap scripts read `.env` verbatim, so the two sides would disagree: `Sup3r$ecret!` reaches the services as `Sup3r!`. A backslash inside a value is fine. The installer's prompts and `make check-env` refuse such values in the required variables, through the same rule in `scripts/lib.sh`.

## Required variables

| Variable | Description | Example |
|----------|-------------|---------|
| `HOST_NAME` | Your domain | `pi.example.com` |
| `TIMEZONE` | Server timezone | `Europe/Paris` |
| `ADMIN_USER` | Admin account of the services that keep their own login. LLDAP's admin is always `admin` | `admin` |
| `PASSWORD` | Password of LLDAP's `admin` and of the `ADMIN_USER` accounts | |
| `EMAIL` | Admin email, and the sender address of Authelia and LLDAP | `admin@example.com` |
| `HOST_LAN_IP` | The Pi's static LAN address: local DNS records point here, and the tailnet routes it as a `/32` | `192.168.1.30` |
| `CLOUDFLARE_DNS_API_TOKEN` | Cloudflare API token with `Zone → DNS → Edit` on your zone: dashboard → **API Tokens** → Create token | |
| `CLOUDFLARE_ZONE_ID` | Your domain's zone ID, from the Cloudflare dashboard | |

`make check-env` also requires the lines of `COMPOSE_PROFILES`, `HOST_LAN_SUBNET6` and `WAN_HAIRPIN_IP`, which may stay empty; `.env.dist` ships all three. `sh scripts/check-env.sh --list` prints the variables above, `--lines` those three.

## Optional variables

### General

| Variable | Default | Description |
|----------|---------|-------------|
| `DEFAULT_LANGUAGE` | `en-US` | Stack-wide language, a BCP 47 tag: Open WebUI, Piper's voice, the assistant, Paperless-ngx's OCR, FreshRSS at install, and the seeded defaults of Shelfmark's search and Audiobookshelf's Audible region. See [AI](AI.md#language) |
| `DATA_LOCATION` | `./data` | Root of every bind-mounted data directory; point it at the SSD |
| `POSTGRES_DATA_LOCATION` | *(empty: `DATA_LOCATION`)* | Root of the shared Postgres cluster, which lands in `<root>/postgres18`. Set it when `DATA_LOCATION` is a spinning or USB disk; moving an existing cluster is a manual copy |
| `NEXTCLOUD_DEFAULT_PHONE_REGION` | `FR` | ISO country code Nextcloud assumes for phone numbers without a prefix |
| `NEXTCLOUD_MAINTENANCE_WINDOW_START` | `2` | UTC hour at which Nextcloud runs its heavy background jobs |
| `COMPOSE_PROFILES` | `all` in `.env.dist` | Which optional services run; the line is required, and empty runs the core services only — see [below](#choosing-which-services-run) |

### Host swap

| Variable | Default | Description |
|----------|---------|-------------|
| `SWAP_SIZE_MB` | `8192` | Size of `/var/swap`, minimum 256, applied by `make install` and `make install-system` |

Set the size here, not in `/etc/dphys-swapfile`: `scripts/configure-swap.sh` also raises dphys-swapfile's own `CONF_MAXSWAP=2048` cap. The `memswap_limit` ceilings in `compose/*.yaml` are sized against this value, and zswap sits in front of the file — see [Architecture](ARCHITECTURE.md#swap-and-zswap-in-front-of-it). A resize is applied at once only when free RAM can take back what is swapped out; otherwise it waits for the next reboot.

### Network

The installer detects the first four and puts the detected LAN into `ALLOW_IP_RANGES`; the defaults suit a `192.168.1.0/24` LAN.

| Variable | Default | Description |
|----------|---------|-------------|
| `HOST_LAN_PARENT` | `eth0` | Interface Pi-hole's macvlan attaches to. Must be wired: macvlan cannot use Wi-Fi |
| `HOST_LAN_SUBNET` | `192.168.1.0/24` | LAN CIDR |
| `HOST_LAN_GATEWAY` | `192.168.1.1` | Router address |
| `PIHOLE_IP` | `192.168.1.250` | Pi-hole's own LAN address: inside the subnet, outside the router's DHCP range |
| `ALLOW_IP_RANGES` | `127.0.0.1/32,192.168.1.0/24,100.64.0.0/10,172.30.0.0/16,::1/128,fd7a:115c:a1e0::/48` | Sources Traefik's `lan` middleware admits ([Security](SECURITY.md#per-service-protection)), and Authelia takes for the inside: loopback, the LAN, the tailnet, the Docker networks, then loopback and the tailnet over IPv6 |
| `PIHOLE_DNS_UPSTREAMS` | `172.30.53.53#5335;1.1.1.1;9.9.9.9` | Semicolon-separated. dnsmasq spreads queries across all of them, so keep only the Unbound entry if no third party should see any query ([why](NETWORKING.md#the-dns-pipeline)) |
| `HOST_LAN_SUBNET6` | *(empty)* | The IPv6 prefix your ISP delegates to the LAN, appended to `ALLOW_IP_RANGES`. Kept current by `pi-pcloud-wan-allowlist.timer`; the line is required, its value left to the timer ([IPv6](NETWORKING.md#ipv6)) |
| `WAN_HAIRPIN_IP` | *(empty)* | The line's public IPv4 as a `/32`, appended to `ALLOW_IP_RANGES` so LAN clients a router hairpins are not refused ([why](NETWORKING.md#routers-that-cannot-set-the-dhcp-dns-option)). The same timer keeps it equal to the line's public IPv4; the line is required, its value left to the timer |
| `WAN_HAIRPIN` | `true` | `false` keeps `WAN_HAIRPIN_IP` empty, for a line whose public IPv4 the provider shares between subscribers ([how to tell](SECURITY.md#accepted-risks)) |
| `IPV6_PUBLIC_RECORDS` | *(empty)* | `1` publishes AAAA records for `<HOST_NAME>` and `*.<HOST_NAME>`. Set it only after allowing inbound `443/tcp` and `443/udp` to the Pi in the router's IPv6 firewall. Any non-empty value enables it, `0` and `false` included |

The Docker networks have no IPv6 entry on purpose: the only IPv6 source that could appear from them is the bridge gateway, which `docker-proxy` substitutes when the IPv6 DNAT is missing, and allowlisting it would turn that failure into an open door.

### S3 storage

Shared by Backrest (the off-site repository) and Beszel (PocketBase snapshots and uploads). **Set all five or none.**

| Variable | Example |
|----------|---------|
| `S3_ENDPOINT` | `https://s3.fr-par.scw.cloud` |
| `S3_BUCKET` | `my-pi-pcloud-backup` |
| `S3_REGION` | `fr-par` |
| `S3_ACCESS_KEY_ID` | *(from the provider)* |
| `S3_SECRET_ACCESS_KEY` | *(from the provider)* |

Backrest takes them, with `BACKREST_S3_REPO_PASSWORD`, only when `scripts/backrest-pre-start.sh` first renders `config/backrest/config.json`. Without them that file has no `s3` repository and no `s3-backup` plan, so nothing but `.env` is backed up and no database is dumped. To add them later, set the variables, delete `config/backrest/config.json` (it is rebuilt from the template, without your Backrest UI edits) and run `make restart`. To change them afterwards, use `make rotate-secret TARGET=s3-keys` or `TARGET=restic-s3`.

### Backrest (restic backups)

| Variable | Default | Description |
|----------|---------|-------------|
| `BACKREST_S3_REPO_PASSWORD` | — | Encryption key of the off-site repository, 32+ random characters. **Keep a copy off the Pi** ([why](BACKUP.md#the-settings-twice)) |
| `BACKREST_S3_URI` | `s3:${S3_ENDPOINT}/${S3_BUCKET}/restic` | Set only for another path or backend |
| `BACKREST_LOCAL_REPO_PASSWORD` | *(generated)* | Key of the `usb` repository, which holds the history of [the settings](BACKUP.md#the-settings-twice) on the data disk. Leave it empty: `backrest-pre-start.sh` writes one beside the repository so the disk can restore them on its own |
| `NEXTCLOUD_SQL_BACKUP_KEEP` | `7` | Nextcloud SQL dumps kept in `${DATA_LOCATION}/nextcloud-config/backups` |

For a local-only setup, add a repository under `/repos` (`${DATA_LOCATION}/backrest/repos`, where `/repos/env` is taken) in the Backrest UI. See [Backups](BACKUP.md#what-is-backed-up).

**Protect the bucket from the Pi's own key.** Backrest's key has to delete objects for the weekly prune, so on a plain bucket anything that reads it can destroy every snapshot. Turn on versioning and keep the key from deleting versions: [When the Pi itself is compromised](BACKUP.md#when-the-pi-itself-is-compromised).

### Beszel

| Variable | Default | Description |
|----------|---------|-------------|
| `BESZEL_S3_FORCE_PATH_STYLE` | `true` | Needed by most non-AWS providers |
| `BESZEL_BACKUP_CRON` | `0 3 * * *` | PocketBase snapshot schedule; empty turns them off |
| `BESZEL_BACKUP_MAX_KEEP` | `7` | Snapshots kept |
| `BESZEL_TEMP_ALERT_VALUE` | `70` | Temperature alert threshold, °C; `make doctor` and the assistant judge by it too |
| `BESZEL_TEMP_ALERT_MIN` | `5` | Minutes over the threshold before alerting, 60 at most |
| `BESZEL_TEMP_ALERT_OVERWRITE` | `false` | `true` lets the bootstrap overwrite the four alerts already in Beszel, which otherwise keep their values |

The CPU, memory and disk alerts are fixed — see [Monitoring](MONITORING.md#beszel--the-hardware).

### Email

| Variable | Default | Description |
|----------|---------|-------------|
| `SMTP_HOST` | *(empty: `localhost`)* | Empty or `localhost` sends no mail |
| `SMTP_PORT` | `587` | 587 = STARTTLS, 465 = SSL, 25 = plain |
| `SMTP_USERNAME` | *(empty)* | |
| `SMTP_PASSWORD` | *(empty)* | An app password where the provider requires one |
| `SMTP_SECURE` | `tls` | Nextcloud only |
| `SMTP_AUTHTYPE` | `LOGIN` | Nextcloud only |
| `SMTP_ENCRYPTION` | `STARTTLS` | LLDAP only; Authelia always uses STARTTLS |
| `SMTP_SSL` | `false` | n8n only |
| `MAIL_FROM_ADDRESS` | `nextcloud` | Nextcloud's sender local part; the domain is always `HOST_NAME` |

Which services send mail, and which need it set in their own UI: [Email & Notifications](EMAIL.md).

### Download VPN (Gluetun)

qBittorrent and Kapowarr share Gluetun's network namespace, so their traffic leaves only through the VPN; Shelfmark sends its outbound traffic through Gluetun's HTTP proxy whenever Gluetun is selected. The VPN credentials go in their own file, not `.env`:

```bash
cp config/gluetun/gluetun.env.dist config/gluetun/gluetun.env
chmod 600 config/gluetun/gluetun.env    # cp keeps the template's world-readable mode
```

Set `VPN_SERVICE_PROVIDER`, `VPN_TYPE` and your provider's credentials: the template has commented examples, and [Gluetun's provider pages](https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers) list the variables each provider needs. Compose starts without the file, but Gluetun then has no tunnel to open and lets nothing through, so the download services have no network.

Gluetun picks a server at random from a list built into its image, which can be years old, and keeps the refreshed one in `${DATA_LOCATION}/gluetun`. `UPDATER_PERIOD=24h` refreshes it through the tunnel after each full day of uptime, for the next connection to use. Until the first refresh, a start can go through [several dead servers](TROUBLESHOOTING.md#downloads).

Neither qBittorrent nor Kapowarr binds to the VPN interface: Gluetun's firewall is what keeps their traffic off your own address. `config/gluetun/iptables-post-rules.txt` completes it for the connections still open when the tunnel goes down, and `make gluetun-check` tests both.

### Third-party API keys

All optional. Each sends data off the Pi, as listed in the README's [What leaves your network](../README.md#what-leaves-your-network).

| Variable | Read by | Effect | Where to get it |
|----------|---------|--------|-----------------|
| `GEMINI_API_KEY` | agentgateway | The [family assistant](AI.md#the-family-assistant-openclaw)'s model; without it `openclaw` answers every message with an error | [Google AI Studio](https://aistudio.google.com/apikey) (`AQ.…`) |
| `OPENROUTER_API_KEY` | agentgateway | The assistant's paid fallback, and the `/openrouter/v1` route | [openrouter.ai/keys](https://openrouter.ai/keys) (`sk-or-…`) |
| `HARDCOVER_API_KEY` | Shelfmark | Hardcover becomes the default audiobook metadata provider; without it audiobook searches fall back to Open Library, a book catalogue | [hardcover.app/account/api](https://hardcover.app/account/api) (`hc_pat_…`) |
| `GOOGLE_API_KEY` | Shelfmark | Google Books becomes the default book metadata provider, unless an admin picked one other than Open Library | Google Cloud, a key with the Books API enabled (`AIza…`; an OAuth client secret, `GOCSPX-…`, is refused) |

A gateway route whose key is missing answers 401; Open WebUI's local model needs none of them ([AI](AI.md#the-model-behind-assistant)). `scripts/shelfmark-settings-bootstrap.sh` applies Shelfmark's two keys at the next start, into its plugin files rather than its environment. Removing one switches the default provider back but leaves the key stored in Shelfmark: clear it in its settings.

## Generated secrets

Every other secret is generated by a hook on first start, mode `600`; setting one in `.env` has no effect. Where each lives: [Security → Secrets](SECURITY.md#secrets). Rotate one with `make rotate-secret TARGET=<name>`. Backrest's UI login is `ADMIN_USER` with the password generated into `config/backrest/backrest.env`, not `PASSWORD` ([why](BACKUP.md#the-api-holds-the-keys)).

## Choosing which services run

Every optional service carries a [Compose profile](https://docs.docker.com/compose/how-tos/profiles/) named after itself, plus the catch-all `all`. `COMPOSE_PROFILES` lists the ones that run:

```env
COMPOSE_PROFILES=all                                          # everything (as shipped in .env.dist)
COMPOSE_PROFILES=immich-server,nextcloud,aiostreams,llama-cpp # a selection
COMPOSE_PROFILES=                                             # core services only
```

**Core services always run:** `traefik`, `socket-proxy`, `authelia`, `lldap`, `postgres`, `redis`, `pihole`, `unbound`, `headscale`, `tailscale`, `ntfy`, `backrest`, `ddns-updater`, `homepage`, `hub`. Subdomain resolution depends on Pi-hole's wildcard record, and remote access on Headscale and Tailscale. Every other service is optional; `make services` lists them.

**Some services start their dependencies**, which carry the dependent's profile too:

| Enabling | Also starts |
|----------|-------------|
| `qbittorrent` or `kapowarr` | `gluetun` (their network namespace) |
| `n8n-runners` | `n8n` |
| `beszel-agent` | `beszel` |
| `open-webui` | `agentgateway` (its models) and `searxng` (its web search) |
| `tuwunel` | `element` and `livekit` (calls) |
| `openclaw` | `tuwunel`, `element`, `livekit`, `agentgateway` and `searxng`. Forgejo is optional: without it the assistant's memory stays in its own volume |

Disabling `searxng` breaks Homepage's search box and quick-launch, which send the browser to `search.<HOST_NAME>`. Set `provider: duckduckgo` in `config/homepage/widgets.yaml` and `settings.yaml` to use a hosted engine instead.

### Managing the selection

```bash
make config              # interactive checklist
make services            # each optional service, enabled or not, and the RAM picture
make enable kavita       # add to COMPOSE_PROFILES, start it and its dependencies
make disable kavita      # remove from COMPOSE_PROFILES and stop it
```

- **`make config`** lists services under their Homepage section, with a companion indented under the service it is useless without. Ticking or unticking one follows both relations, so the screen always shows a set the stack can run. It needs a terminal; without one, use `make enable` / `make disable`.
- **Memory.** Each service shows what it was last measured holding on this host beside its `mem_limit` ceiling, and the header totals the ceilings against the host's RAM, warning past 2.5×. Ceilings overcommit RAM by design ([Architecture](ARCHITECTURE.md#rationing-cpu-and-memory)). The measurements live in the gitignored `.ram-observed`, refreshed by `make services`, `enable`, `disable` and `doctor`; deleting it is harmless.
- **On the dashboard.** Homepage keeps a greyed "(disabled)" tile, without a link, for each optional service that has no container. A service that fails keeps its normal tile, with its state in orange (`UNHEALTHY`, `RESTARTING`, `EXITED`).
- **Editing the line by hand.** `make restart` or `make update` applies it: the start ends by stopping and removing the containers of the services the line no longer selects, one started by hand with `docker compose up <service>` included, and names them. Their data stays, as with `make disable`. When the line is empty or names an unknown service, the start only warns about those containers, since a mistake there would stop services in use: `make disable <service>` removes one.
- **`COMPOSE_PROFILES=all`.** `make disable` first writes out the explicit list. A missing line, like an empty one, runs the core services only; `make check-env` requires the line.
- **Hooks.** Enabling runs, through `sudo`, the entries `scripts/run-hooks.sh` gates on every service it starts, in that file's order: pre-start hooks before the start, bootstraps after. Shared hooks carry an `@` word in their gate: `@enable` ones run before a service starts (its data directories, its Authelia OIDC secret, its Postgres role), `@change` ones after any enable or disable (its Homepage and Grafana widget keys, its Uptime Kuma monitor). Disabling runs the `@change` ones before the container stops, then stops whatever no enabled service still starts: gluetun goes with qbittorrent unless kapowarr still runs. A service whose `pi-pcloud.reconfigure-on` label names one that starts or stops re-runs its own hooks, and is recreated if they changed its env file: AIOStreams, digarr, Kapowarr, Lidarr, n8n, OpenClaw, Prowlarr, Shelfmark, Trackhop and Trilium. The hub, which has no hook, is recreated to list what now runs. No `make restart` is needed.
- **Failures.** A failing pre-start hook stops the start and restores the previous `COMPOSE_PROFILES`. A failing bootstrap does not stop the others; the command ends by naming it and exits non-zero, and running the same command again once the cause is fixed finishes the job.

## Changing passwords

**`PASSWORD` after a leak.** Leave the current value in `.env`: the scripts sign in with it, generate the new password and record it in `.rotate-password.new-password.<timestamp>` (mode `600`) for you to read and delete.

| Command | Rotates | `.env` |
|---------|---------|--------|
| `make rotate-password` | The LLDAP `admin` account and Authelia's LDAP bind secret, the SSO master credential | Unchanged, so `PASSWORD` no longer matches the LLDAP admin |
| `make rotate-password-full` | The same, plus the Postgres roles that use `PASSWORD` and every service that keeps its own copy; the confirmation prompt lists them | Backed up to `.env.bak.<timestamp>`, then updated |

Both end with one line per service and exit non-zero when a line is marked `✘`: change the password of that service by hand, or run the command given with the line. A disabled service is skipped, and keeps the old password if it was ever set up; an enabled one that is stopped is marked for the same reason. The Postgres roles that use `PASSWORD` rotate either way, since Backrest dumps their databases with the new one; only FreshRSS's waits for its container, which has to update `data/config.php` first. With `rotate-password-full`, Trilium is always marked once its SSO is enrolled, because no script can sign in to it any more: change its password in *Options → Password*.

Do not edit `PASSWORD` by hand instead: LLDAP never resets an existing admin to match it, and the services whose Postgres role uses `PASSWORD` keep running on the old one until their next recreate, then fail to connect. The order of `rotate-password-full` matters; its reasons are in the header of `scripts/rotate-password.sh`. The Postgres roles with a password of their own (Vaultwarden, Authelia, LLDAP, Paperless-ngx, digarr) are rotated with `make rotate-secret TARGET=postgres-roles`.

**A regular user** resets their own password from the Authelia portal, or an admin sets it in LLDAP.

## Customising further

- Switch services off with `make disable`, not a `compose.override.yaml`: `profiles:` lists merge across Compose files, so an override can only add profiles.
- Non-secret settings live in `config/<service>/`; Traefik's are CLI flags and labels in `compose/compose-core.yaml`. Apply a change with `make restart`.
- To add a service, follow the [add-service checklist](../.agents/skills/add-service/SKILL.md).
- To keep `.env` and the generated secrets safe off the Pi, see [Backups](BACKUP.md).
