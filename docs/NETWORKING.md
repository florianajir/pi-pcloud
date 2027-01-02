# Networking & DNS

## The DNS pipeline

Pi-hole filters, and Unbound resolves recursively from the root servers, so most queries reach no third party.

| Container | Address | Networks | Role |
|-----------|---------|----------|------|
| **Pi-hole** | host `:53`, `${PIHOLE_IP}` (macvlan), `172.30.11.241` (`frontend`) | `dns_internal`, `frontend`, `lan` | Filtering and local names. The web UI binds `127.0.0.1:8082` and `172.30.11.241:8082` only, never the macvlan address ([why](SECURITY.md#per-service-protection)) |
| **Unbound** | `172.30.53.53:5335` | `dns_internal`, `egress_unbound` | Recursive resolution and DNSSEC validation, over IPv4 only (`do-ip6: no`) |

**The public upstreams are not a failover.** `PIHOLE_DNS_UPSTREAMS` defaults to `172.30.53.53#5335;1.1.1.1;9.9.9.9`, and dnsmasq spreads queries across every upstream and re-probes the ones it considers slower, so Cloudflare and Quad9 see a share of normal traffic. That is accepted: `strict-order` would leave a DNSSEC-bogus domain with no answer at all instead of a prompt SERVFAIL. Keep only the Unbound entry to make it the sole resolver, at the cost of no fallback when it is down.

**Only Pi-hole can query Unbound.** `dns_internal` is internal, Unbound's `access-control` admits `127.0.0.0/8` and `172.30.53.0/24` only, and Unbound reaches the root servers through `egress_unbound`, of which it is the sole member.

**Unbound validates DNSSEC.** `config/unbound/unbound.conf` replaces the image's whole configuration, so it carries its own trust anchor (`auto-trust-anchor-file`, rolled over under RFC 5011); without one Unbound validates nothing. A bogus domain answers SERVFAIL. Unbound also drops private addresses from public answers (`private-address`), against DNS rebinding.

## Local names

Pi-hole answers `<HOST_NAME>` and every `*.<HOST_NAME>` with the Pi's LAN address (`FTLCONF_misc_dnsmasq_lines: address=/${HOST_NAME}/${HOST_LAN_IP}`), and Traefik routes by `Host` header. On the LAN and the tailnet, every service therefore resolves to the Pi and presents the wildcard certificate. The rule covers the whole domain, so give the stack a name of its own: if `HOST_NAME` also serves a website or mail, Pi-hole's clients reach the Pi instead, `www` and MX lookups included.

Three exceptions:

- Tailnet devices resolve `headscale.<HOST_NAME>` through public resolvers — see [DNS on the VPN](#dns-on-the-vpn).
- Nothing points the Pi's own resolver at Pi-hole. `make install` writes `headscale.<HOST_NAME> → HOST_LAN_IP` into the host's `/etc/hosts`, and the `tailscale` container pins the same name with `extra_hosts`.
- A container that asks Docker's embedded resolver for a stack hostname may get the WAN address. Traefik therefore carries `auth.<HOST_NAME>` as a network alias on `frontend`, `dockhand`, `vaultwarden_web` and `shelfmark`, one of which every OIDC client joins, so sign-in needs neither the internet nor the router's NAT hairpin. The few other names a container calls server-side are pinned with `extra_hosts`, to Traefik's address on a network it joins.

## Pi-hole on the physical LAN

Pi-hole has its own LAN address, `PIHOLE_IP` (default `192.168.1.250`, outside the router's DHCP range), on the `lan` macvlan over `HOST_LAN_PARENT`, which must be a wired interface. Set the router's DHCP DNS option to `PIHOLE_IP`, or set it on each device. Two macvlan consequences:

- **A LAN client must target `PIHOLE_IP`, never `HOST_LAN_IP`.** Docker DNATs the host's `:53` to Pi-hole's `frontend` address, but Pi-hole replies to a LAN source directly over the macvlan, so the DNAT is never undone and the client rejects a reply from an unexpected source. The host publish is for the tailnet: `100.64.0.0/10` has no direct route in the container, so those replies return through the host.
- **The Pi cannot reach a macvlan address over its own parent interface.** From the Pi itself, query `127.0.0.1`; `HOST_LAN_IP:53` times out.

### Routers that cannot set the DHCP DNS option

A client that resolves through the router instead of Pi-hole — a router with no DHCP DNS field, a TV or cast receiver that ignores the option, browser DNS-over-HTTPS — gets the WAN address. The router hairpins the connection back inside with its WAN address as the source, and `lan@docker` answers a bare `403` on every gated service at once. [Troubleshooting → Access](TROUBLESHOOTING.md#access) shows how to confirm it.

**The fix is `WAN_HAIRPIN_IP`**, the line's public IPv4 as a `/32`, appended to the `lan` allowlist. It covers every device and resolver at once and admits nothing new as long as the address is the line's alone: only a connection that left the LAN is hairpinned. `pi-pcloud-wan-allowlist.timer` (every 15 minutes, installed by `make install`) runs `scripts/wan-allowlist-sync.sh`, which keeps the value current from two IP echo services ddns-updater already uses, ipify and icanhazip, and when it changes gives it to Authelia, which [asks nothing from inside](SECURITY.md#kavita-and-audiobookshelf-open-without-the-vpn) for two services, and recreates Traefik. There is nothing to set, except on a line whose public IPv4 the provider shares between subscribers (CGNAT): the script cannot recognise one, so set `WAN_HAIRPIN=false` there ([how to tell](SECURITY.md#accepted-risks)).

Without it, each device needs its own path to `HOST_LAN_IP`: a `hosts` entry per gated hostname, or, on a device with no DNS setting, a specific DNS-only public `A` record for the one service it uses (ddns-updater manages only `<HOST_NAME>` and `*.<HOST_NAME>`; the router must not strip private answers). Never for `headscale.<HOST_NAME>`, which remote nodes must reach at the WAN address, and no private public record for a hostname with public routers (`nextcloud`, `immich`, `kavita`, `audiobooks`, `aiostreams`, `aiometadata`; see [Security](SECURITY.md#per-service-protection)): it would un-publish them.

After any DNS fix, quit the browser fully: one certificate covers every hostname, so an HTTP/2 connection already open to the WAN address is reused for the others without a new lookup.

## DNS inside containers

Containers use Docker's embedded resolver (`127.0.0.11`), which forwards to the host's resolver. Four services pin public resolvers instead (`dns: [1.1.1.1, 1.0.0.1]`); container names still resolve, because `127.0.0.11` stays in front and forwards only external names.

| Service | Why |
|---------|-----|
| `prowlarr`, `shelfmark`, `aiostreams` | Pi-hole's block lists cover many indexer and release-source domains, and a blocked name surfaces as a fetch failure or a timeout, not as a DNS error. The exception stays per container, so the filter holds for every device. `aiostreams` pins the stack hostnames it calls with `extra_hosts`, since a public resolver returns the WAN address |
| `ddns-updater` | On a cold boot the embedded resolver has no working upstream until Pi-hole and Unbound are up, and ddns-updater stays unhealthy after that failure until restarted. It also sets `RESOLVER_ADDRESS: 1.1.1.1:53`: it looks each record up before writing it, and through the router the first AAAA would seed a cached `NODATA` that its healthcheck then reports as a mismatch. After a genuine address change it reads unhealthy for a few minutes, until the old record's TTL runs out |

## DNS on the VPN

Headscale pushes this to every node (`dns:` in `config/headscale/config.yaml.template`, with `override_local_dns: true`):

| Setting | Value | Effect |
|---------|-------|--------|
| Global nameserver | `100.64.0.1` | The Pi's tailnet address — the first one Headscale allocates (`allocation: sequential`), taken by the Pi because it enrols first. Every query travels the tunnel to Pi-hole, so filtering follows the device |
| Split DNS for `<HOST_NAME>` | `100.64.0.1` | Stack names resolve to `HOST_LAN_IP`, reached through the Pi's subnet routes with valid TLS |
| Split DNS for `headscale.<HOST_NAME>` | `1.1.1.1`, `9.9.9.9` | Devices dial the control plane and the embedded DERP relay outside the tunnel, so the lookup must not need the tunnel ([why](TAILSCALE.md#remote-networks-numbered-like-yours)) |
| MagicDNS | `tailnet.<HOST_NAME>` | Node names (`HEADSCALE_DNS_BASE_DOMAIN`) |

The Pi advertises `HOST_LAN_IP/32` next to `HOST_LAN_SUBNET`, so its address goes through the tunnel even from a network that reuses the same subnet. See [Tailscale](TAILSCALE.md).

## Network isolation

Every network, its subnet when pinned, and its members. Hand-pinned subnets sit inside `172.30.0.0/16`, which `ALLOW_IP_RANGES` admits, because Traefik may answer a published port from any of its networks and a gateway outside the allowlist would get a bare `403` from `lan@docker`. The `egress_*` networks sit outside it on purpose. Unpinned networks get a `/24` from the daemon's `172.30.128.0/17` pool ([Security → Network segmentation](SECURITY.md#network-segmentation)).

| Network | Subnet | Members | Purpose |
|---------|--------|---------|---------|
| `frontend` | `172.30.11.0/24` (Traefik `.250`, Homepage `.240`, Pi-hole `.241`) | Traefik; every routed service except Backrest, Dockhand, Vaultwarden, Shelfmark and OpenClaw (`gluetun` carries qBittorrent and Kapowarr); `system-tools` and Prometheus | Traefik's default backend network (`--providers.docker.network=frontend`) and the apps' route to the internet. No isolation inside it. The static addresses are named by number elsewhere: Traefik by the `extra_hosts` entries and Homepage's Traefik widget, Homepage by `internalapi-allow`, Pi-hole by `FTLCONF_webserver_port` |
| `backup` | `172.30.12.0/24` | Traefik, Homepage, Backrest | Backrest's `:9898` returns the restic key and the S3 credentials to any authenticated caller, so it stays off `frontend`. Not internal: restic reaches S3 through it |
| `dockhand` | `172.30.13.0/24` | Traefik, Dockhand | Dockhand holds the Docker socket, so its `:3000` stays off `frontend` |
| `vaultwarden_web` | `172.30.14.0/24` | Traefik, Vaultwarden | The vault has no east-west consumer |
| `shelfmark` | `172.30.17.0/24` | Traefik, Shelfmark, Prowlarr, gluetun, Audiobookshelf | Shelfmark parses third-party pages and unpacks third-party archives, so it keeps no seat on `frontend`; it reaches Prowlarr, qBittorrent, the VPN proxy and Audiobookshelf here. `config/gluetun/iptables-post-rules.txt` admits only gluetun's `8080` and `8888` from this subnet, so Kapowarr and the control server stay out of reach, and qBittorrent's auth bypass leaves the subnet out. Not internal: downloads leave through it when gluetun is off |
| `ingress6` | `172.30.15.0/24`, `fd00:30:15::/64` (Traefik `.250`, `::250`) | Traefik | The stack's only IPv6 address, target of the `[::]` publishes — see [IPv6](#ipv6) |
| `openclaw_web` | `172.30.16.0/24`, internal (Traefik `.250`) | Traefik, OpenClaw | The Control UI. Internal, so the assistant keeps no route out; Traefik is static because OpenClaw trusts `Remote-User` from that address alone ([AI → The Control UI](AI.md#the-control-ui)) |
| `dns_internal` | `172.30.53.0/24`, internal (Unbound `.53`) | Pi-hole, Unbound | Only Pi-hole can query Unbound |
| `egress_unbound` | `172.31.240.0/24` | Unbound | Internet egress for one container each, so no two egress users share a segment. Outside `172.30.0.0/16`: with unrestricted egress, an address inside the allowlist would be a hairpin route to every LAN-only service |
| `egress_immich` | `172.31.241.0/24` | `immich-machine-learning` | Same, for model downloads |
| `egress_ddns` | `172.31.242.0/24`, `fd00:31:242::/64` | `ddns-updater` | Same; IPv6 so ddns-updater can observe the address it publishes as AAAA |
| `lan` | macvlan on `HOST_LAN_PARENT`, `HOST_LAN_SUBNET` via `HOST_LAN_GATEWAY` | Pi-hole (`PIHOLE_IP`) | Pi-hole's own address on the LAN |
| `auth` | internal | Authelia, LLDAP, Postgres, Redis, Backrest | Directory and session traffic never crosses an app network. Backrest dumps the `authelia` and `lldap` databases |
| `nextcloud` | internal | Nextcloud, Postgres, Redis, Backrest | One app and its datastores; Backrest takes the dumps |
| `immich` | internal | `immich-server`, `immich-machine-learning`, Postgres, Redis, Backrest | Same |
| `vault` | internal | Vaultwarden, Postgres | Not `auth`, so the vault has no path to LLDAP |
| `rss`, `forge`, `paperless`, `digarr` | internal | FreshRSS / Forgejo / Paperless-ngx / digarr, with Postgres (and Redis for Paperless-ngx) | One app and its datastores |
| `aiometadata` | internal | AIOMetadata, Redis | Redis only: on `auth`, a media addon would have a route to the directory |
| `ai` | internal | llama.cpp, Piper, Parakeet, agentgateway, Open WebUI, OpenClaw, SearXNG, `system-tools`, Prometheus, Postgres | The model servers and their clients |
| `assistant` | internal | OpenClaw, Tuwunel, Forgejo, Nextcloud, `immich-server`, Paperless-ngx, maigret, `openclaw-sync`'s helper container | OpenClaw reaches each by name. It sits on `ai`, `assistant` and `openclaw_web` only, all internal, so it has no route to the internet: SearXNG and maigret, also on `frontend`, make the outbound requests ([AI](AI.md#web-search-and-prompt-injection)) |
| `ntfy` | internal | ntfy, Uptime Kuma, Dockhand, Backrest, Shelfmark | Notifications to ntfy |
| `docker_api` | internal | `socket-proxy`, Traefik, Homepage, Uptime Kuma | The read-only Docker API ([Security → The Docker socket](SECURITY.md#the-docker-socket)) |
| `n8n_runners` | bridge | n8n, `n8n-runners` | Task-runner traffic. Not internal: a Code node can reach the internet |

qBittorrent and Kapowarr join no network of their own (`network_mode: service:gluetun`); `tailscale` and `beszel-agent` use the host network.

## Ports

| Port | Protocol | Family | Service | Scope |
|------|----------|--------|---------|-------|
| 80 | TCP | IPv4 + IPv6 | Traefik | Redirect to HTTPS only |
| 443 | TCP | IPv4 + IPv6 | Traefik | HTTPS for every web service |
| 443 | UDP | IPv4 + IPv6 | Traefik | HTTP/3. `--entrypoints.websecure.http3=true` advertises it in `Alt-Svc`, which browsers cache for ~30 days; without a UDP listener they would retry QUIC, time out and fall back |
| 53 | TCP/UDP | IPv4 | Pi-hole | The host publish, for tailnet clients; LAN clients use `PIHOLE_IP` |
| 3478 | UDP | IPv4 | Headscale | STUN for the embedded DERP region, also LiveKit's STUN server. Relaying itself goes through Traefik's `443` |
| 7881 | TCP | IPv4 | LiveKit | Call media over ICE-TCP, when UDP is blocked |
| 7882 | UDP | IPv4 | LiveKit | Call media, every participant on one port. LiveKit advertises `HOST_LAN_IP` as its only address, so calls work on the LAN and the tailnet (through the Pi's `/32` route), not from the internet |
| 41641 | UDP | IPv4 + IPv6 | Tailscale | WireGuard. The host's own listener (host network), not a Docker publish |

Everything else — Postgres, Redis, LDAP, every app port — is reachable only inside its Docker networks.

**On your router,** forward `443/tcp`. Port 80 need not be reachable: certificates use the Cloudflare DNS challenge. Optionally forward `443/udp` for HTTP/3 (without it, remote browsers waste a QUIC timeout first, since `Alt-Svc` is advertised regardless), and `41641/udp` and `3478/udp` for direct VPN connections instead of the relay. Forward nothing else: `53` would make Pi-hole an open resolver, and LiveKit advertises no public address.

## IPv6

Traefik is the only container with an IPv6 address (`fd00:30:15::250` on `ingress6`, its sole member), so no other container is reachable over IPv6 whatever the router allows.

- **Not a dual-stack `frontend`:** that would hand `gluetun` a global-egress address, and qBittorrent and Kapowarr, which share its namespace, would leave outside the VPN tunnel.
- **Every publish names its family** (`"0.0.0.0:443:443"` and `"[::]:443:443"`, never a bare `"443:443"`). An IPv6 publish to a container without an IPv6 address falls back to `docker-proxy`, which presents every client as a Docker gateway address inside `ALLOW_IP_RANGES`; with one, Docker programs an `ip6tables` DNAT that keeps the client's address. `install.sh` sets `"ip6tables": true` for it ([Security → Network segmentation](SECURITY.md#network-segmentation)).
- **Addressing:** both IPv6 subnets are ULAs mirroring the IPv4 numbering (`172.30.15.0/24` → `fd00:30:15::/64`, `172.31.242.0/24` → `fd00:31:242::/64`), so `egress_ddns` stays outside the allowlist in both families. Both are pinned, so Docker needs no IPv6 address pool.
- **Allowlist:** `ALLOW_IP_RANGES` holds `::1/128` and the tailnet's `fd7a:115c:a1e0::/48`; `HOST_LAN_SUBNET6` adds the LAN prefix the ISP delegates. `wan-allowlist-sync.sh` reads it off `HOST_LAN_PARENT`'s routes on the same 15-minute timer, accepting only global unicast prefixes from `/48` to `/64`. `172.30.0.0/16` gets no IPv6 counterpart: the only source that could arrive from `fd00:30:15::/64` is the gateway `docker-proxy` substitutes when the DNAT is missing, and admitting it would turn that failure into an open door. The cost: a request the Pi sends to `[::1]` arrives from that gateway and is refused, where one to `127.0.0.1` is admitted; nothing in the stack makes one.
- **No hairpin:** with no NAT, a LAN client reaches the Pi's global address over the local link, so `WAN_HAIRPIN_IP` is IPv4 only.

### What stays IPv4, and why

| What | Why |
|------|-----|
| Pi-hole's `:53` | FTL answers any source it sees (`FTLCONF_dns_listeningMode: all`), and nothing translates IPv6: it would be an open resolver as soon as the router's firewall opens past `443`. Headscale pushes an IPv4 nameserver anyway |
| Pi-hole's answers for `*.<HOST_NAME>` | `address=/<HOST_NAME>/<HOST_LAN_IP>` sets an A record only, and dnsmasq answers AAAA for those names with `NODATA`. Pi-hole's clients keep the IPv4 path |
| Headscale's STUN `3478/udp` | Headscale has no IPv6 address, so a `[::]` publish would fall back to `docker-proxy` and report a Docker address to its clients |
| LiveKit's `7881/tcp`, `7882/udp` | No IPv6 address either, and LiveKit advertises `HOST_LAN_IP` as its only ICE candidate |
| The internal segments and the `lan` macvlan | East-west traffic already has an IPv4 path, and a macvlan would need a subnet from the delegated prefix, which is not stable |
| Unbound's queries to authoritative servers | `do-ip6: no` |

### Making it reachable from the internet

1. In the router's IPv6 firewall, allow inbound `443/tcp` (and `443/udp` for HTTP/3) to the Pi. **Name the ports, never the whole host:** nothing translates IPv6, so the host's own listeners on `[::]` — `tailscaled` on `41641/udp`, typically SSH — would be published too.
2. Then set `IPV6_PUBLIC_RECORDS=1`, which adds the AAAA records. In the other order, every off-LAN client tries IPv6 first and fails.

If the line later loses IPv6, unset `IPV6_PUBLIC_RECORDS` again: ddns-updater can only publish an address it observes, so the AAAA records keep their last value and its healthcheck still agrees with them, while off-LAN clients time out against a dead address. `HOST_LAN_SUBNET6` emptying itself is the signal.

### A host with no IPv6 at all

IPv6 without a delegated prefix needs nothing: `HOST_LAN_SUBNET6` stays empty and everything runs over IPv4. A kernel with IPv6 disabled (`ipv6.disable=1`, no `/proc/net/if_inet6`, reported by `make preflight`) cannot create an IPv6 subnet nor bind `[::]:443`. Three edits make the stack IPv4-only:

- the three `"[::]:…"` entries in Traefik's `ports:`;
- Traefik's `ingress6` attachment, and the `ingress6` network definition;
- `enable_ipv6` and the `fd00:31:242::/64` subnet on `egress_ddns`.

## Cloudflare records

ddns-updater keeps two unproxied records pointed at the line's public IPv4:

```
<HOST_NAME>      A   <public-ipv4>
*.<HOST_NAME>    A   <public-ipv4>
```

With `IPV6_PUBLIC_RECORDS` set, it adds the same two names as `AAAA` records pointing at the Pi's own global address — with no NAT there is no router address to publish. Set it only after the firewall step in [Making it reachable from the internet](#making-it-reachable-from-the-internet).

Traefik's DNS challenge adds and removes `_acme-challenge` TXT records when it renews the certificate. Nothing else is created, and a record you add by hand for one subdomain is never touched.

### Why there is no Cloudflare Tunnel

A tunnel would remove the `443/tcp` forward and keep the public IP out of DNS, but it needs proxied records, so Cloudflare terminates TLS at its edge with its own certificate, and the default one covers the zone apex and one label below it. With `HOST_NAME` a subdomain (`pi.example.com`), every service (`<svc>.pi.example.com`) is one label too deep and the handshake fails before the tunnel is reached; Traefik's wildcard certificate only protects the `cloudflared → Traefik` leg. A tunnel therefore needs `HOST_NAME` at the apex of a domain dedicated to the stack, and `cloudflared` on its own network, pinned outside `172.30.0.0/16`: on `frontend`, its address would pass `lan@docker` and publish every LAN-only service.

---

DNS not resolving, links dying on a blank page, high latency? See [Troubleshooting → DNS](TROUBLESHOOTING.md#dns).
