# VPN (Tailscale + Headscale)

Headscale is a self-hosted Tailscale control plane: the official Tailscale clients and a private WireGuard mesh, coordinated from the Pi instead of Tailscale's cloud. Logins go through Authelia, so joining the VPN means signing in with an LLDAP account, whose groups decide [what it reaches](#who-reaches-what).

| Component | Where | Access |
|-----------|-------|--------|
| **headscale** | `https://headscale.<HOST_NAME>` | Public by necessity: clients must reach it from anywhere. Runs an embedded DERP relay (STUN on `3478/udp`) that relays only for enrolled nodes (`derp.server.verify_clients`) |
| **headplane** | `https://headscale.<HOST_NAME>/admin` | Admin web UI: LAN-only, `admin` group, 2FA, and out of reach through the tailnet from outside ([why](#remote-networks-numbered-like-yours)). The bare `https://headscale.<HOST_NAME>/` redirects here |
| **tailscale** | The Pi's own node, on the host network | WireGuard on `41641/udp` |

The Pi's node runs with `TS_EXTRA_ARGS` `--accept-dns=true --advertise-exit-node --advertise-routes=${HOST_LAN_SUBNET},${HOST_LAN_IP}/32 --accept-routes`, so the exit node and LAN access need nothing more on the Pi. On each start, `scripts/headscale-init.sh` does whatever is missing: it creates the Headscale account `stack`, enrols the Pi with a 30-minute preauth key tagged `tag:router`, and mints Headplane's API key, which Headplane also enrols its own agent with. It renews that API key on the first start within 30 days of its expiry. The policy's `autoApprovers` approve `tag:router`'s LAN route and exit node.

## Connecting a device

1. Install the official client from [tailscale.com/download](https://tailscale.com/download).
2. Point it at your control plane:

   ```bash
   tailscale up --login-server https://headscale.<HOST_NAME>
   ```

   On a phone, open `https://hub.<HOST_NAME>`: it gives the steps for iPhone or Android, with the address to paste.
3. Open the URL it prints: it leads to Authelia, which wants a [second factor](SECURITY.md#two-factor-authentication), then asks to confirm the device. A device already on the VPN is not asked again until it has to sign in.

A device that joins but reaches nothing belongs to someone in no group, or put in one since the last start: [apply the groups](#who-reaches-what).

If the browser flow is not practical, register the node key on the Pi instead:

```bash
make headscale-register <key-from-the-url>
```

The device then belongs to the account `stack` instead of a person, and reaches what the household does.

### Headless devices

For anything that cannot open a browser:

```bash
docker compose exec headscale headscale preauthkeys create --user <user-id> --reusable
tailscale up --login-server https://headscale.<HOST_NAME> --auth-key <key>
```

The device gets the access of the account the key is made for; `headscale users list` gives the ids. A reusable key registers devices with no login at all until it expires: expire it (`headscale preauthkeys expire --id <id>`) if it leaks.

## What you get on the VPN

- **Every service your groups open, by name, with valid TLS**, exactly as at home.
- **Ad blocking everywhere.** All DNS but one name ([below](#remote-networks-numbered-like-yours)) goes through the tunnel to Pi-hole at `100.64.0.1`, the Pi's tailnet address. The client must accept DNS (`--accept-dns=true`, or "Use Tailscale DNS" in the app — the default).
- **MagicDNS names** under `tailnet.<HOST_NAME>`.
- **The Pi as an exit node or LAN gateway**, for the household. It advertises both and the policy approves them; enable them per client:

  ```bash
  tailscale set --exit-node <pi-tailnet-ip>   # route ALL traffic through home
  tailscale set --accept-routes=true          # or just reach the home LAN
  ```

The DNS settings Headscale pushes: [Networking → DNS on the VPN](NETWORKING.md#dns-on-the-vpn).

### Who reaches what

| [Group](SECURITY.md#access-control-policies) of the device's owner | Reaches |
|---|---|
| `household` | The household's devices, the Pi, the LAN, and the internet through the exit node |
| Any other `app-` group | The Pi's HTTPS and the VPN's DNS server; with `app-chat`, also LiveKit's [media ports](NETWORKING.md#ports), for calls |
| None, or only `app-kavita` or `app-audiobooks`, whose services [open without the VPN](SECURITY.md#kavita-and-audiobookshelf-open-without-the-vpn) | Nothing |

`scripts/headscale-policy-bootstrap.py` copies the groups from LLDAP into Headscale's policy at each start and every morning, and at once when you run [`make people`](PEOPLE.md).

- **The VPN does not tell the services apart**, since they share port 443: Authelia does. Someone whose `app-` group opens the VPN therefore also reaches every host that has no `authelia`, or has it from outside alone, in [Security's table](SECURITY.md#per-service-protection): SearXNG, which has no sign-in, and the sign-in pages of the others.
- **When LLDAP does not answer, the groups stay as they were.** So does the household's part of it while `household` has nobody but LLDAP's `admin`: a group emptied by mistake would otherwise lock everyone out. The hook then logs who still has access, and how to end it.
- **A device stays registered after its owner has left every group**, and reaches nothing. Delete it, in Headplane or with [the command](#managing-users-and-devices).

For someone outside the household, two things change on their device while the VPN is on:

- **All their DNS goes through the Pi**, because Headscale has one DNS setting for every device. Pi-hole filters and logs their requests, and when the Pi is down they have no internet until they turn the VPN off.
- **They receive the route to the whole `HOST_LAN_SUBNET`**, because the Pi's address is inside it, although nothing else in it answers. On a home network numbered like yours, their own printer or TV may become unreachable. A less common `HOST_LAN_SUBNET` avoids it.

### Remote networks numbered like yours

A device often joins from a network that reuses `HOST_LAN_SUBNET` (many routers default to `192.168.1.0/24`). Two settings keep it working, and the first matters to every remote device:

- **Tailnet devices resolve `headscale.<HOST_NAME>` through public resolvers.** The name covers the control plane and the embedded DERP region, which clients dial outside the tunnel, while `100.64.0.1` answers only through it: a device that can reach the Pi only through that relay would wait on itself, show online and stay unreachable, and one on a network reusing `HOST_LAN_SUBNET` would get an address of its own LAN. A split-DNS route sends that one name to `1.1.1.1` and `9.9.9.9`; every other `*.<HOST_NAME>` still goes to Pi-hole.
- **The Pi advertises `HOST_LAN_IP/32` next to `HOST_LAN_SUBNET`.** The client's own `/24` route can win over the tailnet's; the `/32` is more specific, so traffic to the Pi takes the tunnel. Headscale approves it as part of the auto-approved subnet, so the policy needs no entry for it. A Linux client must accept routes (`tailscale set --accept-routes=true`); the other platforms do by default.

What it costs:

- **Headplane is out of reach through the tailnet from outside.** A tailnet device resolves `headscale.<HOST_NAME>` to the public address, where `lan@docker` refuses a remote source. At home the connection hairpins through the router, so it passes only with `WAN_HAIRPIN_IP` set ([Networking](NETWORKING.md#routers-that-cannot-set-the-dhcp-dns-option)); LAN devices off the tailnet get `HOST_LAN_IP` from Pi-hole.
- **Cloudflare and Quad9 see each tailnet device look that name up**, from the device's own address.
- **At home, a device that accepts routes reaches `HOST_LAN_IP` through the tunnel too**, over a direct path on the LAN.
- **Only the Pi's own address is disambiguated.** For the rest of `HOST_LAN_SUBNET`, the client's OS decides between its own LAN and yours.

### The IPv6 half of the exit node

`tailscaled` advertises `0.0.0.0/0` **and** `::/0`, so its netfilter chains (`ts-input`, `ts-forward`, `ts-postrouting`) have to exist in both families. Without the IPv6 ones, `tailscale status` looks right and IPv4 sites work through the exit node, but IPv6 sites stall: the client's packets leave the uplink with their `fd7a:115c:a1e0::/48` source and are dropped upstream.

Two things put them there:

- **The host loads the modules at boot.** `tailscaled` installs its IPv6 chains only if it finds the IPv6 tables when it starts, and its container cannot load a kernel module. `make install-system` copies `config/modules-load.d/pi-pcloud.conf` to `/etc/modules-load.d/`, and loads the modules at once.
- **`scripts/tailscale-post-start.sh`, a post-start hook, adds what is missing.** `tailscaled` writes two rules for IPv4 only: the drops, in `ts-input` and `ts-forward`, of packets that claim a tailnet source but did not come from `tailscale0`. Where `tailscaled` found no IPv6 table, the hook builds the three chains whole. Hooks run when the stack starts: if `pi-tailscale` restarts alone, `tailscaled` rewrites its chains, and the two drops are missing until the next start or until you run `sh scripts/tailscale-post-start.sh`.

The hook works in whichever backend `tailscaled` chose (`-legacy` or `-nft`), with the WireGuard port read off the IPv4 rule, and rebuilds a chain only when it differs. To check, see what `tailscaled` found, then compare with the IPv4 chains:

```bash
docker logs pi-tailscale 2>&1 | grep v6nat      # v6 = true, v6filter = true, v6nat = true
sudo ip6tables-legacy -t filter -S ts-forward   # or ip6tables-nft, whichever holds the v4 chains
sudo ip6tables-legacy -t nat    -S ts-postrouting
```

Its rules are a hardcoded copy of the IPv4 ones, and replace what `tailscaled` installed in IPv6. CI enrols a node and compares the two (`tests/tailnet.py`), so a `tailscale/tailscale` bump that changes the IPv4 rules fails there.

## Managing users and devices

Headplane at `https://headscale.<HOST_NAME>/admin` covers day-to-day work: viewing nodes, expiring keys, approving routes. Its agent reads each device's client version and system over the VPN, where it sees the household's devices only. The CLI equivalents:

```bash
docker compose exec headscale headscale users list
docker compose exec headscale headscale nodes list
docker compose exec headscale headscale nodes delete --identifier <node_id>
make headscale-reset       # wipe ALL nodes, preauth keys and IP allocations, then enrol the Pi again — destructive
```

The policy is HuJSON, loaded from `config/headscale/policy.hujson` (`policy.mode: file`) and rendered from `config/headscale/policy.hujson.template`: `scripts/headscale-pre-start.sh` renders it before Headscale starts, with the members it already had, then `scripts/headscale-policy-bootstrap.py` puts in those of LLDAP, once Headscale has accepted the result. To change it, edit the template, then run `make update`.

It names people by username (`alice@`), never by address: Headscale refuses to start on a name or an address two accounts share. That is also why no LLDAP account may be called `stack`. `make headscale-check` connects real clients under this policy and checks [who reaches what](#who-reaches-what), as CI does on every pull request. The policy has no `ssh` rule, so no node accepts a Tailscale SSH session, and Headplane's browser SSH console has nothing to open: reach the Pi with plain SSH. Syntax: the [Headscale docs](https://headscale.net/).

---

Device won't register, or services unreachable from the VPN? See [Troubleshooting → VPN](TROUBLESHOOTING.md#vpn).
