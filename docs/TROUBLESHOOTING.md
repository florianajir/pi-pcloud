# Troubleshooting

Start here:

```bash
make doctor     # what is outside its threshold, which memory ceilings bind, which secrets drifted
make smoke      # every Traefik router loaded, LAN requests admitted, outside ones refused, forward auth enforced
make status     # systemd state of the stack and of the Authelia log watcher
make logs       # follow every container
```

`make doctor` reads the same `anomalies` report the AI assistant answers with, so the two cannot disagree; with `system-tools` disabled that part is skipped.

## Startup

**The stack won't come up.** `make logs`, then:

| Symptom | Cause |
|---------|-------|
| Port binding errors | Something else holds `80`, `443` or `53`, often `systemd-resolved` on 53 |
| Permission denied under `${DATA_LOCATION}` | The directory is not writable by the containers' UID |
| Traefik logs ACME failures | `CLOUDFLARE_DNS_API_TOKEN` lacks `Zone → DNS → Edit` on the zone |

**A service waits on one that never became healthy.** `docker compose ps` shows which. With `depends_on: service_healthy`, one failing healthcheck holds back a whole branch of the stack, so read the dependency's logs, not those of the service that looks stuck. A container can read `starting` for up to five minutes (the start window in `compose.yaml`), so its logs say more than its health status.

**Everything that uses Redis fails at once, and `pi-redis` is healthy.** The shared password has drifted between Valkey and a consumer: Immich and Nextcloud log `NOAUTH Authentication required`, Authelia fails every protected route. `make check-secrets` confirms it (`redis-auth`), and `make rotate-secret TARGET=redis-auth` re-renders and propagates it. If `pi-redis` itself will not start and logs `can't open config file '/run/secrets/redis-auth.conf'`, its pre-start hook never ran: `sudo sh scripts/redis-pre-start.sh`.

## Access

**A service returns 403.** The `lan` allowlist refused the source address: you are outside your LAN and tailnet, or the request hairpinned through the router and arrived from the WAN address. For the same reason, Kavita and Audiobookshelf show the sign-in portal at home, then refuse the household. Traefik's access log names the refused address in `"ClientHost"`:

```bash
journalctl -t pi-traefik -n 200 | grep '"DownstreamStatus":403' | tail
```

- An address of a network you use: add its range to `ALLOW_IP_RANGES` in `.env`, then `make restart`.
- Your public IPv4: a hairpin. `WAN_HAIRPIN_IP` admits it unless `WAN_HAIRPIN` is `false`, and a timer keeps it current; check that it ran:

  ```bash
  systemctl status pi-pcloud-wan-allowlist.timer
  sudo sh scripts/wan-allowlist-sync.sh   # the same check, now; silent when nothing changes
  ```

To tell the allowlist from the service, bypass DNS and the router:

```bash
curl -k -o /dev/null -w '%{http_code}\n' -H "Host: vault.<HOST_NAME>" https://127.0.0.1/   # 200: the service is fine
curl -k -o /dev/null -w '%{http_code}\n' https://vault.<HOST_NAME>/                        # 403: the allowlist
```

A split verdict means the client resolved the public address instead of Pi-hole's answer — browser DNS-over-HTTPS ("Secure DNS") does that even on the LAN. It hits every LAN-only router, so try a second hostname before suspecting one container.

**The browser downloads a 9-byte `Forbidden` file instead of showing the 403.** The same refusal, served without a content type: `autodetect` must stay last on the `websecure` entrypoint chain ([Security](SECURITY.md#the-middleware-chain)).

**IPv4 works and IPv6 gives 403.** `"ClientHost"` is a global IPv6 address the allowlist does not cover. `HOST_LAN_SUBNET6` admits the LAN's prefix and the same timer maintains it; an empty value is the usual cause. Compare the two families on the Pi (`--resolve`, because Pi-hole answers AAAA for `*.<HOST_NAME>` with no address):

```bash
PI6=$(ip -6 addr show scope global | awk '/inet6/{print $2}' | cut -d/ -f1 | head -1)
curl -4 -sk -o /dev/null -w 'v4=%{http_code}\n' --resolve homepage.<HOST_NAME>:443:<HOST_LAN_IP> https://homepage.<HOST_NAME>/
curl -6 -sk -o /dev/null -w 'v6=%{http_code}\n' --resolve "homepage.<HOST_NAME>:443:[$PI6]" https://homepage.<HOST_NAME>/
```

IPv6 timing out from **outside** while IPv4 works is the router's IPv6 firewall: publishing AAAA does not open inbound `443`.

**A service returns Traefik's generic 404.** Its router is not loaded: the service is disabled (`make services`), its container is stopped or unhealthy, or a label names a middleware that does not exist — `make smoke` names the router. qBittorrent's and Kapowarr's routes all vanish at once when **gluetun** is unhealthy, since they share its network namespace: `docker compose ps gluetun`, then `docker compose logs gluetun`.

**Every service behind Authelia returns 500, and `auth.<HOST_NAME>` 502.** Authelia is stopped or still starting: `docker compose ps authelia`, then `docker compose logs authelia`.

**Nextcloud returns 502.** Its PHP workers are segfaulting (`docker logs pi-nextcloud | grep 'Segmentation fault'`), and `docker restart pi-nextcloud` clears it. `config/nextcloud/zz-opcache-jit.ini` turns the opcache JIT off to prevent this; `docker exec pi-nextcloud php -i | grep '^opcache.jit =>'` should report `disable`.

**Forgejo answers 500 to someone who signs in.** Either it is LLDAP's own `admin` account, a name Forgejo reserves: use your personal one. Or nobody of the `admin` group has opened it yet. Forgejo makes its first account an administrator, whoever it is, then refuses to demote its only one when LLDAP says otherwise ([forgejo#15068](https://codeberg.org/forgejo/forgejo/issues/15068)). Sign in once with a personal account of that group: the others then can, and that first person loses the role at their next sign-in.

**Nothing resolves from outside.** `ddns-updater` publishes the public records: `nslookup auth.<HOST_NAME> 1.1.1.1` should return your public IP. If it does not, read `docker compose logs ddns-updater` (`CLOUDFLARE_ZONE_ID`, the token's rights). If it does, check that the router forwards `443`, then `docker compose logs traefik`.

**Forgot or leaked the admin password.** Editing `PASSWORD` in `.env` alone does not change the LLDAP admin account: follow [Configuration → Changing passwords](CONFIGURATION.md#changing-passwords).

## DNS

**Queries do not resolve.**

```bash
docker compose logs pihole | tail -20
nslookup example.com <PIHOLE_IP>      # from a LAN device
```

A device that never queries Pi-hole gets another resolver from the router's DHCP: see [Networking → Pi-hole on the physical LAN](NETWORKING.md#pi-hole-on-the-physical-lan).

**Upstream resolution is broken.**

```bash
docker compose logs unbound | tail -20
docker compose exec unbound drill -p 5335 @127.0.0.1 example.com
```

Uptime Kuma's `dns resolution` monitor watches this chain ([Monitoring](MONITORING.md#what-is-actually-checked)).

**A link or a redirect leads to a blank page.** Ad, newsletter and affiliate links route through domains the block lists catch. Find the blocked domain in Pi-hole's query log — often not the one clicked; *blocked (CNAME)* means an alias is at fault. Allow it in `ALLOW_LISTS` in `scripts/pihole-bootstrap.sh` rather than only in the web UI, so a fresh install keeps it.

**`dig AAAA` returns nothing for a stack hostname on the LAN.** Expected: Pi-hole answers AAAA for `*.<HOST_NAME>` with no address, so LAN clients take the IPv4 path ([Networking → What stays IPv4](NETWORKING.md#what-stays-ipv4-and-why)).

## VPN

**A device won't register.** `docker compose logs headscale | tail -30`. The login server is `https://headscale.<HOST_NAME>`, on port 443 with valid TLS. A device registered before must be deleted before it registers again.

**Services unreachable from the VPN.** On the device: a `100.64.x.x` address (`tailscale ip`), DNS accepted (`tailscale dns status`), and `nslookup nextcloud.<HOST_NAME>` returning the Pi's LAN IP. `headscale.<HOST_NAME>` returns your public address, on purpose.

**A device joins the VPN and reaches nothing.** `tailscale status` on it lists no other device, not even the Pi. Its owner is in no LLDAP group that opens [something](TAILSCALE.md#who-reaches-what), or joined one since the last start: the sign-in reads the groups at once, the VPN at each start. Check their groups in LLDAP, then run `make people`; the Pi shows up a few seconds later.

**Headscale restarts in a loop on `multiple users found`.** Two of its accounts share a name the policy uses, for example one made with `headscale users create alice` and the one alice's own sign-in made, so it refuses the policy. While it runs, `make people` fails with the same message and leaves the VPN as it was; its next start fails. To start it without naming anyone, on the Pi:

```bash
rm config/headscale/policy.hujson
sudo sh scripts/headscale-pre-start.sh
docker compose restart headscale
docker compose exec headscale headscale users list      # each name must show once
docker compose exec headscale headscale users destroy --identifier <ID>
make people                                             # the VPN opens again
```

Destroy the account without an email address, the one nobody signs in to. Headscale keeps an account that still has devices: [delete them](TAILSCALE.md#managing-users-and-devices) first.

**A device online in the tailnet that nothing reaches.** Either it relays through the embedded DERP region and cannot look that region's name up, or its LAN reuses `HOST_LAN_SUBNET` ([Tailscale → Remote networks numbered like yours](TAILSCALE.md#remote-networks-numbered-like-yours)). On the device, `tailscale dns status` must list `headscale.<HOST_NAME>` among the split DNS routes, to `1.1.1.1` and `9.9.9.9`; `nslookup headscale.<HOST_NAME>` must return the public address, `tailscale netcheck` must list the embedded region with a latency, and `tailscale ping <pi-tailnet-ip>` must answer. On the Pi, `docker compose exec headscale headscale nodes list-routes` must show `<HOST_LAN_IP>/32` approved and serving. A Linux client gets that route only with `--accept-routes`.

**Connections relay instead of going direct.** Forward `41641/udp` (WireGuard) and `3478/udp` (STUN) on your router. Without them traffic still flows, through the embedded relay.

**Checking the embedded DERP relay.** `docker exec pi-tailscale tailscale netcheck` must list region 999 with a latency. Two results there are expected: the Pi's IPv4 reads as `<HOST_LAN_IP>`, because that region's STUN server is on the same LAN, and region 999 never answers STUN over IPv6, because `3478/udp` is IPv4 only ([Networking → Ports](NETWORKING.md#ports)). Relaying needs Traefik and Headscale up; while they are down, clients use the public regions in `derp.urls`.

**`tailscale debug derp 999` cannot test authorization.** It connects with a throwaway key and reports success before the relay drops a client that fails `verify_clients`. To test it, enrol a throwaway node, confirm `magicsock: derp-999 connected` in its log, `headscale nodes delete` it, then force a reconnect with `tailscale debug break-derp-conns`: a closed relay answers `derp.Recv: EOF` on every retry and the client raises the `no-derp-connection` health warning.

**A node shows offline while the device is connected.** "Last seen" lags; trust `tailscale status` on the device itself.

## Calls

**A call connects but carries no sound or picture.** Media bypasses Traefik: LiveKit advertises only `HOST_LAN_IP`, on `7881/tcp` and `7882/udp`, so every participant must be on the LAN, or on the tailnet with the Pi's `/32` route (a Linux client needs `--accept-routes`). Calls from anywhere else are not supported ([Networking → Ports](NETWORKING.md#ports)), and `HOST_LAN_IP` must be the Pi's current address.

## Streaming

**StremThru restarts in a loop after a fresh install.** Expected on an empty `stremthru_data` volume: the first catch-up maps the whole `dmm_hashlist` to IMDb titles, several hours on a Pi, and outgrows the steady-state `mem_limit` and `GOMEMLIMIT` in `compose/compose-media.yaml`. Each batch commits before the OOM kill, so the loop is making progress: do not lower the limits. `sudo dmesg | grep CONSTRAINT_MEMCG` shows the kills; `docker inspect` reports `oom=false`, because the kernel kills `tini` rather than the Go process.

To get through it in one go, raise `mem_limit` to `8g` and `GOMEMLIMIT` to `6400MiB`, run `docker compose up -d stremthru`, wait until the `imdb_torrent` table in `stremthru.db` stops growing, then put both values back. Do not restart it meanwhile: `parse-torrent` runs every 5 minutes and not at startup. Budget about 5 GB for the volume, all re-downloadable and not backed up.

## Downloads

**Gluetun restarts its VPN several times before the tunnel holds.** The log repeats `startup check: all check tries failed`, with DNS lookups timing out. Usually the servers it draws no longer exist, and the lookup is only the first request lost in a dead tunnel. The list refreshes itself after a day of uptime. To do it at once, for the next start, run this when the tunnel is up:

```bash
docker exec pi-gluetun /gluetun-entrypoint update -enduser -providers <VPN_SERVICE_PROVIDER>
```

If no server ever answers, check the credentials in `config/gluetun/gluetun.env` instead.

## Books and audiobooks

**Shelfmark finds nothing on Direct Download.** It is off and has no mirror until an admin [sets it up](INSTALLATION.md#5-shelfmark--optional-sources). Most mirrors only download what another one found, so one of them alone still finds nothing. In the log, `External bypasser request failed` means the site served a challenge page and no solver answered, and `External bypasser reported success but returned a challenge page` that yours could not clear it.

**Book search and direct downloads fail together.** Shelfmark sends both through gluetun's HTTP proxy ([Architecture → Shelfmark](ARCHITECTURE.md#shelfmark)): check `docker compose ps gluetun`. Changing `PROXY_MODE` under **Settings → Network** does not stick: the bootstrap restores gluetun's proxy on every start while gluetun is part of the stack, which it is whenever qBittorrent or Kapowarr is enabled.

**Nothing downloads and the log mentions the torrent client.** When `ADMIN_USER` is shorter than 3 characters, qBittorrent rejects it and keeps its generated login, so `scripts/shelfmark-pre-start.sh` leaves Shelfmark's torrent client unset and says so in the start log. The hooks then leave the login stored in Prowlarr's and Lidarr's qBittorrent client alone: enter qBittorrent's own there.

**A book ends on `unrar binary not found - install unrar package`.** The release ships it as a `.rar`, and Shelfmark's image has no tool to unpack one. The torrent itself is complete in `download/shelfmark/`: unpack it on a computer and put the book in `download/books/<Author>/`, or grab another release.

**A torrent added by hand never reaches a reader.** Without a category it saves to the `download/` root, which nothing indexes. Pick the destination's category: `books`, `manga`, `comics`, `magazines` or `audiobooks`. `shelfmark` and `shelfmark-audiobooks` are Shelfmark's staging area, where a manual add downloads and then sits forever ([Architecture → qBittorrent categories](ARCHITECTURE.md#qbittorrent-categories)).

**A grab from Prowlarr's UI lands in the wrong folder, or in none.** The category follows the release's category ids, not its content ([Architecture → qBittorrent categories](ARCHITECTURE.md#qbittorrent-categories)). Change it in qBittorrent and the files move to the new save path, or add the magnet there yourself with the right category. The files arrive as the raw release tree, so the next two entries apply.

**A hand-grabbed comic shows up in Kavita under a release-group name.** The Comics library takes the series from the deepest folder below the scan root, never from the file name, so `Some.Series.2016.COMPLETE-GROUP/` becomes a series of that name. Rename the torrent's folder through qBittorrent, so it keeps seeding:

```sh
docker exec pi-qbittorrent curl -sS -H "Referer: http://127.0.0.1:8080" \
  --data-urlencode "hash=<hash>" \
  --data-urlencode "oldPath=Some.Series.2016.COMPLETE-GROUP" \
  --data-urlencode "newPath=Some Series (2016)" \
  http://127.0.0.1:8080/api/v2/torrents/renameFolder
```

`newPath` may contain `/`, which is also how an audiobook release becomes the `Author/Title` layout Audiobookshelf reads.

**A book sits in `download/books/` and Kavita never shows it.** Three silent causes:

- *A loose file at the library root.* Kavita names a series after the containing folder and skips a file with none. Give it a subfolder — for a seeding torrent through qBittorrent's `torrents/renameFile`, the same call as above with file paths, rather than `mv`. Then run a **forced** scan: the folder watcher ignores a top-level folder it has never seen (`could not find root level folder`).
- *An EPUB declaring version 3.0 with no nav document* (`Epub3NavException: NAV item not found in EPUB manifest`). Set the OPF's `version="3.0"` to `version="2.0"`, matching the `toc.ncx` it does carry. Repair a copy if the file is seeding, and keep `mimetype` the first, uncompressed zip entry.
- *A truncated `toc.ncx`* (`Epub2NcxException: navigation point "…" should contain content`). Give each broken `<navPoint>` a `<content src="…"/>` pointing at its chapter.

**The tomes of a series show up as separate series in Kavita.** A Book library groups EPUBs only on `calibre:series` + `calibre:series_index` (or the EPUB 3 collection pair), by exact name. Shelfmark's imports are fixed on the way in ([Architecture → Shelfmark](ARCHITECTURE.md#shelfmark)), and its debug log explains each decision in `epub-metadata:` lines. For any other file, set both tags in the OPF and run a **forced** scan, since Kavita otherwise keeps a file's series from its first scan. A change of letter case alone is not picked up even then: rename the series in Kavita.

**Shelfmark finds no audiobook for a title an indexer carries.** Shelfmark asks Prowlarr for category `3030`, and `PROWLARR_AUTO_EXPAND=true` retries an empty query without it, but a release filed under `7000` (Books) only shows up in an **ebook** search. Grabbing it there fails with *"format not supported (.m4b)"*: do not add `m4b` to the formats, which would file it into Kavita's Book library; add it in qBittorrent with the `audiobooks` category. A **manual query** helps when the release is named differently from the metadata record.

**Shelfmark downloads an audiobook and nothing appears.** `download/audiobooks/` belongs to another user, so Shelfmark (uid 1000) cannot write there. `scripts/bind-sources.py` hands each bind source to the user its writers declare when it runs as root, and otherwise warns `could not hand … (needs root)`: run `sudo python3 scripts/bind-sources.py`.

**One audiobook shows up as dozens of one-track books.** Audiobookshelf counts each subfolder of the library, and each loose file at its root, as a book. Shelfmark's grabs get their own folder (`FILE_ORGANIZATION_AUDIOBOOK=organize`); a release dropped flat does not. Move its tracks into a subfolder (through qBittorrent if a torrent seeds them from there), rescan the library, and remove the items the scan reports missing.

**Signing in to Audiobookshelf through SSO lands on a second, non-admin account.** The root account is matched to your Authelia identity by email, so the LLDAP account you sign in with must carry `EMAIL` from `.env`. Fix the address on either side and sign in again, or promote the new account from the root one (**Settings → Users**).

**Audiobookshelf offers no password field, and `POST /login` answers 500.** Expected: local logins are off once the bootstrap holds an API key ([Architecture → Audiobookshelf](ARCHITECTURE.md#audiobookshelf)).

**Neither SSO nor the scripts get into Audiobookshelf.** The start log says `Audiobookshelf accepts neither the key in … nor PASSWORD`. The scripts use the key in `${DATA_LOCATION}/audiobookshelf/config/pi-web-api-key`, the only credential left once local logins are off. Recover in this order:

1. **The key file is gone, SSO works.** Sign in as the admin, create a key under **Settings → API Keys**, and write it to that path, mode `600`. A Backrest restore of `/userdata/audiobookshelf/` brings it back too.
2. **The key works, SSO does not.** Re-enable the password login with it, then sign in with `ADMIN_USER` and `PASSWORD`. The next bootstrap turns it off again, so fix OIDC first.

   ```bash
   data=$(sed -n 's/^DATA_LOCATION=//p' .env)   # from the repository root
   printf 'Authorization: Bearer %s\n' "$(cat "${data:-./data}/audiobookshelf/config/pi-web-api-key")" |
     docker run --rm -i --network frontend curlimages/curl:8.12.1 -sS -H @- \
       -X PATCH -H 'Content-Type: application/json' \
       -d '{"authActiveAuthMethods":["local","openid"]}' \
       http://pi-audiobookshelf/api/auth-settings
   ```

3. **Both are gone.** With the container stopped, add `local` to `authActiveAuthMethods` in the JSON of the `server-settings` row of the `settings` table in `absdatabase.sqlite` (under `${DATA_LOCATION}/audiobookshelf/config/`), start it, and sign in with `ADMIN_USER` and `PASSWORD`.

## Yuvomi

**The start log says that its hook has no token, or that Yuvomi refuses it.** `scripts/yuvomi-bootstrap.py` makes itself one at Yuvomi's first start. Without it, nothing more is [connected](ARCHITECTURE.md#the-household-organiser); the rest works. The token is gone if someone revoked it, or removed the account of LLDAP's `admin` in Yuvomi, or its administrator's role. The [assistant's](AI.md#the-households-lists) goes with that account too, and the hook makes no other. To give it another, as an administrator of Yuvomi, create one under **Settings → Household → API access**, with full access and no expiration date, then on the Pi, in the project directory:

```bash
data=$(sed -n 's/^DATA_LOCATION=//p' .env)
(umask 077 && cat > "${data:-./data}/yuvomi/secrets/admin-token")   # paste it, then Enter and Ctrl-D
make people
```

When no administrator has signed in yet, `EMAIL`'s account is one: open Yuvomi with it first. If it opens as a member instead, the first start broke off half-way: stop Yuvomi, empty `${DATA_LOCATION}/yuvomi`, which erases everything it holds, and start the stack again.

**The start log says that someone is an administrator in LLDAP and a member in Yuvomi.** Yuvomi lets only an administrator who is signed in appoint another: turn on **System admin** for them under **Settings → Household → Members**. If nobody was appointed yet, LLDAP's `admin` is the only one: sign in with that account.

**The start log says that someone has the username or the address of an administrator, not both.** Make sure that the account is theirs before you appoint them. Yuvomi names an account after its LLDAP username at the first sign-in, unless that name is taken or shorter than three characters, and people can change their address there.

## Music

**The start log says `Navidrome already has an admin, but <user> cannot sign in with PASSWORD`.** Someone completed Navidrome's first-run page before `scripts/navidrome-bootstrap.py` ran, or the admin's password was changed in Navidrome. Sign in with the account that exists and give `ADMIN_USER` admin rights and `PASSWORD` as its password, creating it if needed; the next start finds it.

**Navidrome shows no password form.** Expected: the web player signs in through Authelia. When Authelia is down, or to use another account, open `https://music.<HOST_NAME>/app/#/login?password`.

**Signing in to Navidrome through SSO opens an empty account.** The person's own account has another username than in LLDAP, so Navidrome created a second one. As its admin, under **Users**, delete the empty account and give the old one their LLDAP username; their next sign-in opens it. Their apps then need the new username. Never rename the account of `ADMIN_USER`, which the hooks sign in with: if your LLDAP username is another one, make the new account an admin instead.

**The start log warns `Cannot point <person> at Lidarr … is their 'API and command line' unticked?`** That person's Trackhop refuses commands, so the hook cannot save Lidarr's key there. Tick their **API and command line** permission in Trackhop, then `make enable trackhop` re-runs the hook.

**Lidarr imports nothing into `download/music/`.** The same ownership problem as for audiobooks above, and the same fix while Navidrome, which binds the folder, is enabled; otherwise `sudo chown 1000:1000` it.

## Email

| Symptom | Cause |
|---------|-------|
| Connection refused | Wrong host or port, or the ISP blocks outbound 25: use 587 |
| Authentication failed | The provider refuses the account password: generate an app password |
| Nothing sent at all | `SMTP_HOST` is empty or `localhost`, which turns delivery off |

```bash
docker compose logs authelia | grep -i -E 'smtp|mail'
docker compose logs nextcloud | grep -i mail
```

## Monitoring

**Beszel agent not reporting.** `docker compose logs beszel-agent`; `WebSocket connected` is the positive signal. The agent reaches the hub through Traefik from `HOST_LAN_IP` ([Monitoring → Beszel](MONITORING.md#beszel--the-hardware)), so a wrong `HOST_LAN_IP`, or a `lan` allowlist that no longer covers the host, leaves it unconnected. Restarting `beszel-agent` usually brings back a system the hub shows offline.

**ntfy pushes nothing.** Each publisher's topic is in the `NTFY_PUBLISHERS` table at the top of `scripts/ntfy-pre-start.sh`. Publish a test as `ADMIN_USER`, since anonymous access is `deny-all` (curl prompts for the password):

```bash
curl -u "<ADMIN_USER>" -d "test alert" https://ntfy.<HOST_NAME>/monitoring
```

A hook that fails because an `NTFY_…` password or token was not found has no credential to give its service. `make restart` generates the missing ones and runs the hooks again. A `make enable` or `make rotate-secret` that stopped on one changed nothing: run it again afterwards.

**Authelia login alerts stopped.**

```bash
sudo systemctl status pi-pcloud-authelia-ntfy.service
sudo journalctl -u pi-pcloud-authelia-ntfy.service -f
```

`WARNING: NTFY_AUTHELIA_PASSWORD missing` means `config/ntfy/ntfy.env` holds no credential for the watcher. Regenerate it and recreate ntfy:

```bash
sh scripts/ntfy-pre-start.sh && docker compose up -d ntfy
```

### Uptime Kuma database keeps growing

The nightly prune catches its own exceptions, so a failure shows only in `error.log` in Kuma's data directory. A corrupt page in `heartbeat` makes every run abort with `SQLITE_CORRUPT`, and the file then grows without bound:

```bash
docker exec pi-uptime-kuma grep -c SQLITE_CORRUPT /app/data/error.log
docker exec pi-uptime-kuma sqlite3 /app/data/kuma.db "PRAGMA integrity_check(5);"
```

**Never `VACUUM` a database that fails `integrity_check`**: it rewrites the whole file and can fail halfway. Stop Kuma, copy `kuma.db` aside, and recover the copy with a current `sqlite3` — the image's `.recover` can abort with `SQL logic error`:

```bash
docker stop pi-uptime-kuma
docker run --rm -v /path/to/copy:/bk alpine:3.25 sh -c \
  'apk add --no-cache sqlite && cd /bk && \
   sqlite3 kuma.db ".recover" | sqlite3 kuma-recovered.db && \
   sqlite3 kuma-recovered.db "PRAGMA integrity_check;"'
```

Then prune and `VACUUM` the recovered copy, swap it in owned by `1000:1000`, and delete the stale `kuma.db-wal` and `kuma.db-shm` beside the old file.

## AI

**The model picker is empty, or lacks the local model.** Re-run the two hooks behind it; both are idempotent:

```bash
sh scripts/llama-cpp-pre-start.sh     # checks the weights, downloads them if missing
sh scripts/open-webui-bootstrap.sh    # restores the connections and their key
```

On a fresh install, the steps that write the model's workspace row wait for an admin account: run the bootstrap once after the first SSO login ([AI](AI.md#how-open-webui-is-wired)).

If the picker stays empty, ask agentgateway from a container on its `ai` network, since port 4000 is not published on the host:

```bash
docker exec pi-open-webui bash -c 'curl -s -o /dev/null -w "%{http_code}\n" \
  -H "Authorization: Bearer sk-$(cat /run/secrets/agentgateway_llm_key)" \
  http://agentgateway:4000/v1/models'
```

- **No answer:** the gateway exited at startup. It fetches Authelia's OIDC discovery document first and exits when that fails, and Open WebUI cannot wait for it (`service_started`: the image has no healthcheck). Once Authelia is healthy, `docker restart pi-agentgateway`.
- **`401`:** the key no longer matches the one in `config/agentgateway/agentgateway.env`. That file is read at container creation, so run `docker compose up -d agentgateway open-webui`, not `restart`, then `sh scripts/open-webui-bootstrap.sh`, which corrects the key Open WebUI stored in its database.
- **`200`:** the gateway is fine, and the fault is in Open WebUI's stored connection: run the bootstrap above.

**Replies take minutes.** Something re-enabled the built-in tools or thinking, each worth thousands of prompt tokens per message ([AI → Why the defaults look aggressive](AI.md#why-the-defaults-look-aggressive)).

**The assistant answers about the server without calling its tool.** Rephrase: singular and negated questions often fail to trigger a tool call where the plural, positive form works ([AI → Topic selection is testable](AI.md#topic-selection-is-testable-so-test-it)).
