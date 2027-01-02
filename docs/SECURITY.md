# Security & Authentication

To report a vulnerability, see the [security policy](../.github/SECURITY.md).

A request meets five layers, in this order:

1. **Traefik is the only web entry point**: `443` over TCP and UDP (HTTP/3), with `80` only redirecting; certificates use the DNS challenge, so port 80 never has to be reachable. The other published ports (Pi-hole's DNS, Headscale's STUN, Tailscale's WireGuard, LiveKit's call media) are in [Networking → Ports](NETWORKING.md#ports).
2. **IP allowlist** (`lan` middleware, `ALLOW_IP_RANGES`): only the LAN, the tailnet and the Docker networks reach a service. It filters Traefik only: Pi-hole, Headscale's STUN and LiveKit's media answer whoever reaches their port, and LiveKit admits only a participant holding a token Tuwunel issued.
3. **VPN mesh**: remote access goes over WireGuard (Tailscale + Headscale), not over an opened port.
4. **SSO**: Authelia, as forward-auth or as an OIDC provider.
5. **LLDAP**: one directory of users and groups behind both.

The deliberate exceptions to layer 2 — the Authelia portal, the hub, Headscale, [Kavita and Audiobookshelf](#kavita-and-audiobookshelf-open-without-the-vpn), and the public share and addon paths of a few services — are listed in [Per-service protection](#per-service-protection), each with its reason.

## How a login works

### Forward-auth — for services with no login of their own

```mermaid
sequenceDiagram
    participant B as Browser
    participant T as Traefik
    participant A as Authelia
    participant L as LLDAP
    participant S as Service

    B->>T: HTTPS request
    T->>T: lan middleware — is the source IP allowed?
    alt Not in ALLOW_IP_RANGES
        T-->>B: 403 Forbidden
    else Allowed
        T->>A: Forward-auth check (session cookie)
        alt Valid session
            A-->>T: 200 + Remote-User / Remote-Groups
            T->>S: Proxy with identity headers
        else No session
            A-->>T: 302 to the portal
            B->>A: Credentials
            A->>L: LDAP bind
            L-->>A: Success + group memberships
            opt two_factor required
                B->>A: TOTP code or WebAuthn assertion
            end
            A-->>B: Session cookie, redirect back
            B->>T: Original request, now with a cookie
            T->>S: Proxy
        end
    end
```

**The gate is probed, not assumed.** `make smoke` and CI's boot request every forward-auth router's host and path without a session, from the LAN and, for a router with no `lan` allowlist, from outside it, and expect a redirect to the portal; Kavita and Audiobookshelf must give one from outside alone, and Kavita's [Kobo Sync](#kobo-sync-skips-the-portal) paths must reach Kavita, which refuses an unknown key. Hosts that several routers share (`vault.`/admin, `headscale.`/admin) are included: a router with a higher priority that answers the gated path fails the check.

### OIDC — for services that can authenticate themselves

Authorization-code flow: the service redirects to Authelia, which authenticates against LLDAP (or reuses the portal session) and redirects back with a code; the service exchanges it server-to-server for an ID token signed RS256 with `oidc_private_key.pem`. That exchange is container-to-container, which is why the Authelia router carries no IP allowlist ([below](#the-middleware-chain)).

**Groups travel in the `groups` claim, served from UserInfo.** The clients that request the `groups` scope map the LLDAP `admin` group onto their own roles. Every client but one reads claims from the UserInfo endpoint or the claims parameter. digarr reads the ID token alone, so its `claims_policies` entry puts them there; give no other client that `id_token` override, which Authelia documents as a break-glass measure for clients with a bug.

**Signing out goes through the portal.** Authelia implements no OIDC logout and publishes no `end_session_endpoint`, so a client that signs out to its own root lands on a live portal session and is signed straight back in. Five clients send the browser to Authelia's portal logout instead, with an `rd` back to their login page, which ends the SSO session for every service at once:

| Client | Setting | Set in |
|--------|---------|--------|
| Nextcloud | `user_oidc` `endSessionEndpoint`. Its trailing `&ignored=` absorbs the `?post_logout_redirect_uri=…` that `user_oidc` appends, which would otherwise corrupt `rd` | `scripts/nextcloud-oidc-bootstrap.sh` |
| Audiobookshelf | `authOpenIDLogoutURL` | `scripts/audiobookshelf-bootstrap.sh` |
| Immich | `oauth.endSessionEndpoint` | `config/immich-server/oauth-config.yaml.template` |
| Open WebUI | `WEBUI_AUTH_SIGNOUT_REDIRECT_URL` | `compose/compose-ai.yaml` |
| Grafana | `GF_AUTH_SIGNOUT_REDIRECT_URL`, whose `rd` ends in `/login?disableAutoLogin`: with auto-login, a bare `/login` signs straight back in | `compose/compose-monitoring.yaml` |

Signing out of any other client leaves the portal session standing, so the next visit signs the user back in.

**The LDAP bind tolerates a stalled host.** `authentication_backend.ldap` sets `timeout: 15s` and pools connections (5 connections, 2 retries, `10s` to get one), because a bind that times out during a token grant reaches the client as a `500`, and for a refresh grant loses the token being rotated. The cost: with LLDAP wedged, a forward-auth request can hang about 25 s before failing, while Authelia's health check stays green. To fail fast instead, lower `timeout` and keep pooling.

**Registered clients**, all confidential and `consent_mode: implicit`, in `config/authelia/configuration.yml.template`, whose comments record why each auth method, PKCE setting and scope list is what it is. Each names a policy that denies by default and lets [groups](#access-control-policies) in: `admin_only` the `admin` group with two factors, `household` the `household` group with one, `immich`, `nextcloud`, `chat`, `kavita` and `audiobooks` that group or the `app-` group of the service, with one, and `vpn` that group or the `app-` group of a service that only the VPN reaches, with one.

| Client | Scopes | Auth method | PKCE | Policy | Notes |
|--------|--------|-------------|:----:|--------|-------|
| `nextcloud` | openid profile email groups quotas offline_access | client_secret_post | — | nextcloud | Group provisioning, for `admin` and the [families](#keeping-families-apart) alone (`--group-whitelist-regex`). It asks for `quota` by name, through the claims parameter |
| `immich` | openid profile email groups quotas | client_secret_post | — | immich | `roleClaim: groups` ([roles](#access-control-policies)). `quotas` carries [`immich_quota`](#keeping-families-apart). Also the mobile-app callback |
| `beszel` | openid profile email | client_secret_basic | S256 | **admin_only** | |
| `dockhand` | openid profile email groups | client_secret_post | — | **admin_only** | |
| `headplane` | openid profile email offline_access | client_secret_basic | — | **admin_only** | |
| `headscale` | openid profile email | client_secret_basic | — | vpn | VPN device registration, with [two factors](#two-factor-authentication); the same groups then decide [what the device reaches](TAILSCALE.md#who-reaches-what) |
| `open-webui` | openid profile email | client_secret_basic | — | household | |
| `agentgateway` | openid profile email | client_secret_basic | S256 | **admin_only** | Gates the UI only ([AI](AI.md#three-surfaces-three-different-gates)) |
| `vaultwarden` | openid profile email offline_access | client_secret_basic | — | household | The master password is still required |
| `shelfmark` | openid profile email groups | client_secret_basic | S256 | household | The `admin` group is Shelfmark's admin |
| `aiostreams` | openid profile email groups | client_secret_post | S256 | household | Deny-by-default: only `admin` maps to a permission (`AIOSTREAMS_OIDC_GROUP_PERMISSIONS`), so without the scope nobody signs in |
| `aiometadata` | openid profile email groups | client_secret_basic | S256 | household | Same deny-by-default mapping (`OIDC_GROUP_PERMISSIONS`) |
| `kavita` | openid profile email offline_access | client_secret_post | — | kavita | No `groups`: role sync is off, roles come from `DefaultRoles`, admin is set in Kavita |
| `audiobookshelf` | openid profile email | client_secret_basic | S256 | audiobooks | No `groups`: it reads the claim as a role and refuses anyone outside admin/user/guest |
| `navidrome` | openid profile email | client_secret_basic | S256 | household | No `groups`: its plugin reads no role and never creates an admin. It opens the account that has the `preferred_username`, or creates it |
| `freshrss` | openid profile email | client_secret_basic | S256 | household | Runs in Apache's `mod_auth_openidc`. No roles, so the policy is the whole access decision |
| `trilium` | openid profile email | client_secret_basic | S256 | household | Single owner: binds the first `sub` that enrolls ([below](#triliums-sso-has-to-be-enrolled-by-hand-once)) |
| `forgejo` | openid profile email groups | client_secret_basic | S256 | household | `--admin-group admin`: Forgejo re-evaluates admin from the claim at every sign-in |
| `paperless` | openid profile email groups | client_secret_basic | S256 | household | `PAPERLESS_SOCIAL_ACCOUNT_SYNC_SUPERUSER_GROUP=admin` grants and revokes superuser at every sign-in; other accounts start with no permission |
| `tuwunel` | openid profile email | client_secret_post | S256 | chat | One redirect URI for Element Web and Element X. The localpart is `preferred_username` (`UNIQUE_ID_FALLBACKS=false` refuses a sign-in without one); the first account to sign in is server admin |
| `digarr` | openid profile email | client_secret_post | S256 | household | `claims_policy: digarr` puts `preferred_username` and `email` in the ID token: digarr never calls UserInfo, and would name accounts after a piece of the `sub`. No `groups`: it reads no role from them, so the bootstrap makes `ADMIN_USER` its admin |
| `yuvomi` | openid profile email | client_secret_basic | S256 | household | No `groups`: it reads no role from them ([its administrators](ARCHITECTURE.md#the-household-organiser)) |
| `grafana` | openid profile email groups | client_secret_basic | S256 | **admin_only** | `admin` → Admin, anyone else → Viewer, a fail-safe behind two gates. Keep `client_secret_basic`: Grafana tries it first, and `post` would fail every first exchange and raise a spurious "OIDC grant rejected" alert |
| `homepage` | openid profile email | client_secret_basic | S256 | household | No roles. Also behind forward-auth ([why](#per-service-protection)) |

## Per-service protection

`lan` and `authelia` are the router middlewares; "admin" means Authelia's `admin` group with two factors ([policies](#access-control-policies)).

| Service | `lan` | `authelia` | Own login | Notes |
|---------|:-----:|:----------:|-----------|-------|
| Authelia portal (`auth.`) | — | — | — | Public: a device signs in here before it is on the tailnet, and OIDC clients call its endpoints server-side. `rate-limit-portal` caps floods; Authelia's `regulation` handles guessing ([below](#the-middleware-chain)) |
| Hub (`hub.`) | `/inside` only | ✓ | — | Public, with one factor and for any account: it tells people how to join the VPN, and shows links alone, the services staying behind `lan`. Its template escapes every header it prints and only leaves Caddy filled in, `services.json` sits outside what it serves, `Content-Security-Policy` allows nothing from another site, and `no-store` keeps the page out of caches. `hub-inside` answers an empty 204 without a sign-in, to the addresses `lan` admits. `hub-apex` redirects the bare `https://<HOST_NAME>/` here from Traefik itself, and any other path there is a 404. Runs as uid 1000 with a read-only root filesystem and no capabilities |
| Headscale | — | — | OIDC | Public: VPN clients register from anywhere. Bare `/` redirects to `/admin`, Headplane's router |
| Headplane (`headscale.…/admin`) | ✓ | admin | OIDC, admin_only | Tailnet devices resolve `headscale.<HOST_NAME>` through public DNS, so a remote request arrives from the internet and `lan` refuses it ([why](TAILSCALE.md#remote-networks-numbered-like-yours)). Its two static WebAssembly files are served without the allowlist (`headplane-wasm`) |
| Nextcloud | ✓ | — | OIDC | `nextcloud-public`, without the allowlist, opens only what a public share loads: `/s/`, `/public.php`, the public preview, the CalDAV paths `/remote.php/dav/calendars/` and `/remote.php/dav/public-calendars/`, and static asset directories — never `/ocs/` or an app's API. Avatars are limited to `/avatar/guest/`: any other avatar path tells an existing account from an unknown one. The `admin` group can delete or move anything in the library tree through the read-write `files_external` mounts ([Architecture](ARCHITECTURE.md#nextclouds-external-storage)) |
| Yuvomi (`family.`) | ✓ | — | OIDC only | Nobody knows the password of its first administrator, and password sign-in closes once Authelia has signed an administrator in, except for a guest invited to a shared expense. It trusts `X-Forwarded-*` from Traefik's address and the host's alone. uid 1000, read-only root filesystem, no capabilities |
| Immich | ✓ | — | OIDC only | Password and passkey login are off (`passwordLogin.enabled: false`, `passkey.enabled: false`), so neither the shared `PASSWORD` nor a passkey registered in Immich signs in past Authelia. `immich-public` (`rate-limit-burst`) opens the share pages: `/share`, `/s/`, `/_app`, three root files, `/api/public/`, three `/api/server/*` config endpoints, and six `/api/*` prefixes (the resumable `/api/uploads` among them) only with a `key` or `slug` parameter. The share-password endpoints (`/api/shared-links/me`, `/api/shared-links/login`) go through `immich-share-auth` on `immich-share-limit`, since Immich does not throttle them. The split fails closed: `make smoke` and CI check the running image's API spec against `tests/immich-share-surface.py` |
| Vaultwarden (`vault.`) | ✓ | `/admin` only | OIDC + master password | See [Vaultwarden](#vaultwarden). On the two-member `vaultwarden_web` segment, off `frontend`. Runs as uid 1000 with a read-only root filesystem, no capabilities and a 128-process limit |
| Beszel | ✓ | — | OIDC, admin_only | Password login off, except on PocketBase's console, `/_/`: it takes the superuser's `EMAIL` and `PASSWORD`, with no second factor. The host-network agent reaches the hub through this router from `HOST_LAN_IP` (`extra_hosts`); a remote agent would need a public router |
| Open WebUI (`ai.`) | ✓ | — | OIDC | |
| Agentgateway (`llm.`) | ✓ | — | OIDC, admin_only, UI only | The gateway runs OIDC itself, since forward-auth would intercept its `/oauth/callback`. `/v1`, the provider routes and `/mcp` need API keys ([AI](AI.md#three-surfaces-three-different-gates)) |
| Dockhand | ✓ | — | OIDC only, admin_only | It mounts the Docker socket, so it sits on the two-member `dockhand` segment, not `frontend`. `dockhand-oidc-bootstrap.py` sets the provider through Dockhand's API, which encrypts the client secret, under a session it opens in Dockhand's database and closes when done. The local administrator it creates cannot sign in while `DISABLE_LOCAL_LOGIN` is set |
| Kavita | — | from outside | OIDC + accounts | Public to `app-kavita` ([below](#kavita-and-audiobookshelf-open-without-the-vpn)), and to a Kobo that has [its account's key](#kobo-sync-skips-the-portal). No portal from inside: OPDS clients cannot pass one |
| Shelfmark | ✓ | — | OIDC only | `DISABLE_LOCAL_AUTH`, so requests and download history stay per-user. It parses third-party pages and unpacks third-party archives, so the container runs as uid 1000 with no capabilities. It sits on the `shelfmark` segment with Traefik, Prowlarr, gluetun and Audiobookshelf, off `frontend`. From there gluetun answers on `8080` and `8888` only, and qBittorrent's `AuthSubnetWhitelist` excludes the subnet, so Shelfmark signs in like any client. It still holds Prowlarr's API key and qBittorrent's login, whose password is generated rather than `PASSWORD`. Its Audiobookshelf key belongs to a `shelfmark` account that can read the library and nothing else |
| Audiobookshelf (`audiobooks.`) | — | from outside | OIDC only | Public to `app-audiobooks` ([below](#kavita-and-audiobookshelf-open-without-the-vpn)). Local login is turned off once the bootstrap holds an API key. No portal from inside: the mobile apps have their own OIDC redirect |
| Navidrome (`music.`) | ✓ | — | OIDC + accounts | OIDC comes from [a plugin](https://github.com/navidrome/oidc-plugin) of the Navidrome project, a sandboxed WebAssembly file that `navidrome-bootstrap.py` downloads and checks against a pinned SHA-256. Passwords still work: Subsonic apps have nothing else, so someone removed from LLDAP keeps their music until an admin deletes their Navidrome account. The admin is `ADMIN_USER` with `PASSWORD`, created by the bootstrap on first start. Reverse-proxy authentication stays off: Traefik passes a client's own `Remote-User` header through |
| Trackhop (`playlists.`) | ✓ | — | accounts | One account per person, each seeing only their own syncs; the admin is `ADMIN_USER` with `PASSWORD`. Each person's data folder holds their streaming-service sign-ins and the Lidarr API key; a removed person's folder stays, in backups too, until deleted by hand |
| yubal (`ytdl.`) | ✓ | ✓ | — | No accounts: anyone signed in manages the playlists, and `frontend` members reach its API at `pi-yubal:8000` without the portal. It has no CSRF protection, so `yubal-cross-site` refuses any write without `Sec-Fetch-Site: same-origin`, and `YUBAL_CORS_ORIGINS` stops other subdomains reading its answers |
| digarr (`discover.`) | ✓ | — | OIDC + accounts | Each person sees only their own suggestions and listening accounts. No forward-auth: its scripts and MCP clients authenticate with personal tokens. The one local account, `pi-pcloud`, is an admin with a generated password, which `digarr-bootstrap.py` signs in with; registration is closed. digarr holds Lidarr's API key and a gateway key, encrypted in its database. uid 1000, read-only root filesystem, no capabilities |
| FreshRSS (`rss.`) | ✓ | — | OIDC | `mod_auth_openidc` guards `/i/` and auto-creates an account per `preferred_username`. `/api/greader.php` stays outside it for feed-reader apps and checks each account's API password |
| Forgejo (`git.`) | ✓ | — | OIDC | Accounts come from LLDAP only (`ALLOW_ONLY_EXTERNAL_REGISTRATION`), and no password opens one: the form is off (`ENABLE_INTERNAL_SIGNIN=false`), and git and `/api/v1` refuse it (`ENABLE_BASIC_AUTHENTICATION=false`). No forward-auth: both send access tokens over basic auth. `REQUIRE_SIGNIN_VIEW=true` closes anonymous browsing; SSH is off |
| Paperless-ngx (`docs.`) | ✓ | — | OIDC only | Login form off (`PAPERLESS_DISABLE_REGULAR_LOGIN`). No forward-auth: the mobile apps and the assistant call `/api` with per-user tokens |
| Tuwunel + Element (`chat.`) | ✓ | — | OIDC | Element on `/`; the Matrix API on `/_matrix`, `/_tuwunel` and the `.well-known` paths, called with Matrix tokens. Federation and password registration are off. The bot registration endpoint (`/_synapse/admin/v1/register`, HMAC shared secret) is not routed. Element disables integration managers, the identity server, guests and account deactivation, and uses Element Call exclusively. Tuwunel runs with a read-only root filesystem and every capability dropped but `DAC_READ_SEARCH` |
| LiveKit (`livekit.`) | ✓ | — | tokens | Every connection carries a JWT signed with the API secret only Tuwunel and LiveKit hold; Tuwunel issues one only to a member of the call's room, and drops leavers through LiveKit's webhook. Media uses the published UDP and TCP ports, outside Traefik, advertised on `HOST_LAN_IP` only. Clients get Headscale's STUN, not LiveKit's default. Read-only root filesystem, no capabilities |
| OpenClaw Control UI (`openclaw.`) | ✓ | admin | — | The gateway trusts `Remote-User` only from Traefik's address on the internal `openclaw_web` segment and only for `admin` members; admin scope is per session, so a stolen session cannot enroll a lasting administrator ([AI](AI.md#the-control-ui)). The assistant itself answers only the members of `household` over Matrix, has a read-only config, sits on internal networks only, and holds no tool that executes code or fetches a URL ([AI](AI.md#the-family-assistant-openclaw)) |
| SearXNG (`search.`) | ✓ | — | — | No accounts and no stored queries. Open WebUI, OpenClaw and Homepage call `searxng:8080` directly. `enable_metrics` keeps per-engine timings, never query text; `/metrics` is not served |
| Maigret | ✓ | admin | — | Admin-only because a search sends a name to thousands of sites from the Pi's address. Results live on a tmpfs. uid 1000, read-only root filesystem, no capabilities. Also on the internal `assistant` network, where any member can start a search without Traefik |
| Trilium (`notes.`) | ✓ | — | OIDC + password | No forward-auth: `/etapi` and the Web Clipper's `/api/clipper` cannot pass a portal. SSO needs a one-time enrollment ([below](#triliums-sso-has-to-be-enrolled-by-hand-once)) |
| changedetection.io (`changes.`) | ✓ | ✓ | — | Its own password would be one shared password, so it stays unset; `/api/v1` is behind forward-auth too, and Homepage's widget dials `pi-changedetection:5000` with the API token. SSRF limits [below](#changedetectionio-fetches-whatever-it-is-told-to) |
| n8n | ✓ | — | accounts | |
| ntfy | ✓ | — | accounts | `deny-all` by default; each publisher's account writes to its own topic only |
| Homepage | ✓ | ✓ | OIDC | Both layers: forward-auth guards only the Traefik path, while `/api/*`, which proxies every widget's credentials, answers anything on `frontend` that dials `:3000` with the right `Host` header. `HOMEPAGE_OIDC_AUTO_LOGIN` reuses the session forward-auth just established |
| Grafana | ✓ | admin | OIDC, admin_only | Both layers, as for Homepage: its API is reachable on `frontend`, and the dashboards carry per-caller LLM spend and Authelia's failures. The built-in admin is inert (`GF_AUTH_DISABLE_LOGIN_FORM`, `GF_AUTH_BASIC_ENABLED=false`). On `frontend` only: `ai` would reach the segment where system-tools holds the Docker socket |
| Prometheus | — | — | — | Not routed. Its query API and OTLP receiver are unauthenticated, so the gate is that only `frontend` and `ai` members reach `:9090` ([Monitoring](MONITORING.md#prometheus-has-no-url-on-purpose)) |
| Uptime Kuma (`uptime.`), qBittorrent | ✓ | ✓ | — | |
| Prowlarr, Kapowarr, Lidarr | ✓ | ✓ | — | Lidarr shows no login of its own (`LIDARR__AUTH__METHOD=External`); its API key, in `config/lidarr/lidarr.env`, is held by Prowlarr and the Homepage widget |
| Traefik dashboard | ✓ | admin | — | |
| Traefik API (`:8080`) | — | — | — | Not on `websecure`: `internalapi` serves it inside `frontend`. `/api/rawdata` maps every router, public bypasses included, so `internalapi-allow` admits Homepage's static address alone |
| Pi-hole | ✓ | admin | password | The admin UI binds `127.0.0.1:8082` and its static `frontend` address only: Pi-hole also sits on the `lan` macvlan, where a wildcard bind would serve the LAN and the tailnet behind `PASSWORD` alone |
| Backrest | ✓ | admin | own password | Its API hands the restic password and S3 keys to any authenticated caller, so its login has a per-service password (`config/backrest/backrest.env`), and it sits on the `backup` segment, where only Traefik and Homepage reach `:9898` |
| LLDAP | ✓ | admin | password | `rate-limit-auth` runs before forward-auth |
| StremThru | ✓ | partial | — | The catch-all router carries forward-auth: dashboard, configure pages, store and torznab APIs. `stremthru-addon` serves `/stremio/torz` minus configure pages without it, because AIOStreams fetches it server-side; both stay behind `lan`, since a store mode puts a debrid token in stream URLs. `STREMTHRU_FEATURE` is an allowlist; the `vault` feature turns on as soon as `STREMTHRU_VAULT_SECRET` is set |
| AIOStreams | partial | — | OIDC | A LAN-only catch-all, `aiostreams-public` (`rate-limit-auth`: `/stremio/<uuid>/<encryptedPassword>/*` minus configure pages, and `/api/v1/debrid/playback/*`) and `aiostreams-catalog` (`rate-limit-burst`: catalogues and `/static/*`). The addon URL is itself the credential; the built-in proxy's and usenet's playback paths are not matched. Operator pages use OIDC with local login off (`AIOSTREAMS_OIDC_ALLOW_LOCAL_LOGIN=false`); if Authelia is down, set it to `true` and open `/login?local=1`. The Jellyfin endpoints (`/jellyfin/`, LAN-only) sign in outside SSO, and with `JELLYFIN_PIN_SIGN_IN` a household member's PIN alone signs in on a share-alias or personal address, bounded by AIOStreams' own login limiter |
| AIOMetadata | partial | — | OIDC | The same split: `/stremio/<uuid>/*` on `rate-limit-auth`, artwork (`/poster*`, `/logo*`, `/background*`, `/missing_poster.png`) on `rate-limit-burst`; dashboard, `/api/*` and configure pages stay LAN-only. The artwork route is an image proxy, and `POSTER_PROXY_ALLOW_PRIVATE=false` stops it being aimed inward. Provider keys go in `config/aiometadata/api-keys.env` as `BUILT_IN_*`: `/api/config` serves the bare names to every visitor |
| Gluetun HTTP proxy | — | — | — | Not routed. `gluetun:8888` is unauthenticated and reachable from `frontend` and `shelfmark`; Shelfmark sends its downloads through it. The exposure is VPN egress, not data |
| Not routed | — | — | — | llama-cpp, Piper, Parakeet, system-tools, Immich's machine learning, n8n's runners, socket-proxy, Postgres, Redis, ddns-updater, beszel-agent, Unbound, Tailscale: reachable only from their own Docker networks ([segmentation](#network-segmentation)); system-tools is an [accepted risk](#accepted-risks) |

**Forward-auth goes only where every client is a browser.** Services whose apps or API clients cannot complete a portal (Immich, Shelfmark, FreshRSS, Trilium, Forgejo, Paperless-ngx, Tuwunel, Navidrome, Trackhop, digarr, Yuvomi) rely on their own login behind `lan`. Kavita and Audiobookshelf do too, from inside. Homepage, Headplane and Grafana stack both, and so does Vaultwarden's `/admin`, the one vault path no client opens. A router that adds `authelia@docker` needs an access-control rule for its host, or every request is refused; `tests/compose-test.sh` checks it.

### Kavita and Audiobookshelf open without the VPN

They do so for people outside the household who are not at ease with a VPN. Their two routers carry `authelia` without `lan`, and Authelia tells the two sides apart:

- **From inside**, which is every address `lan` admits, Authelia lets the request through, and the service's own sign-in is the only one.
- **From the internet**, only a member of `app-kavita` or `app-audiobooks` passes the portal, each for that service alone, with one factor and in a browser: the mobile apps and OPDS clients need the inside. The household is refused there, since it has the VPN.

What it implies:

- **Authelia is in front because the services' own sign-in is not enough there**: a flaw in one of them that needs no account would be open to the whole internet. As it is, only someone you added to the group can try it, but for [Kobo Sync](#kobo-sync-skips-the-portal).
- **A stolen password opens the service**, to its reader's account. For a second factor, set `two_factor` in the two rules of `config/authelia/configuration.yml.template`.
- **Each service shows its whole library** to whoever opens it. To narrow it for someone, change their account in the service.
- **While Authelia is down, both answer `500`**, at home too.
- **The two lists of addresses must agree.** `scripts/authelia-pre-start.sh` renders Authelia's `inside` from the settings `lan` reads, and `scripts/wan-allowlist-sync.sh` updates both when the line's addresses change.

### Kobo Sync skips the portal

A Kobo e-reader can open neither the portal nor the VPN, so Authelia lets `kavita.<HOST_NAME>/kobo/<KEY>/` through from anywhere, and Kavita alone checks the key. The [hub](ARCHITECTURE.md#the-hub) gives people the steps.

- **The key is the whole sign-in**: eight random characters by default, without a second factor. It opens the books its account sees, with their reading progress, ratings and reviews, and nothing else from the internet: every other path of Kavita stays behind the portal.
- **It works for every Kavita account**, the household's and the administrators' included, since Authelia cannot tell whose key it is.
- **Leaving `app-kavita` does not end it.** Delete the account in Kavita ([People](PEOPLE.md#closing-one-service)), which can take fifteen minutes. If the key alone leaked, its owner replaces it in Kavita under **Account → Auth Keys / OPDS**.
- **The key is in the URL**, so Traefik's access log holds it.
- **Annotations do not sync from outside**, and some models may report a failed sync once the books have arrived: they call paths without the key, where Kavita recognises a Kobo by its device number alone, so these stay behind the portal.

### Trilium's SSO has to be enrolled by hand, once

Binding an identity needs a browser already signed in as the owner, so no script can do it. On first start, `scripts/trilium-bootstrap.sh` creates the document and sets the owner password to `PASSWORD`, which closes the window in which the first visitor would become owner (Kavita still has that window: [Installation](INSTALLATION.md#4-kavita--one-manual-step)). Then:

1. Sign in with that password and choose OpenID under *Options → MFA*.
2. Click through to Authelia and back. Trilium stores that `sub` and refuses every other one (`wrong_account`).

An anonymous session cannot enroll, and until enrollment the password form stays available, so a misconfigured provider cannot lock the owner out. Afterwards `POST /login` stops checking passwords and nothing can script a session, which is why the bootstrap writes the AI and MCP options before this step ([AI](AI.md#trilium-on-both-sides-of-the-gateway)). Single ownership is what makes `one_factor` enough here.

### changedetection.io fetches whatever it is told to

Fetching arbitrary URLs is its purpose, so it sits on `frontend`. What keeps it from being a server-side request forgery primitive:

- **`ALLOW_IANA_RESTRICTED_ADDRESSES=false`** (upstream's default, pinned): a watch URL, a redirect hop or an Apprise `post://`/`get://` target that resolves to a private, loopback or link-local address is refused at fetch time. Flipping it to watch a LAN page would hand every watch the whole `frontend` segment.
- **`ALLOW_FILE_URI`** stays at its default `False`, so a `file:///` watch cannot read the container's filesystem.
- **`frontend` only.** The internal `ntfy` segment would give it a route to Backrest's `:9898` and Dockhand's `:3000`. It reaches ntfy over `frontend` through Apprise's `ntfy://` plugin, which the check does not cover, with a token that can write to the `watches` topic only.
- **`LLM_FEATURES_DISABLED=true`**: the LLM base URL goes through the same check, so pointing it at the gateway would mean opening it for every watch.

Its own password stays empty; `config/changedetection/healthcheck.py` tolerates one being set.

## The middleware chain

Every `websecure` request passes the entrypoint's middlewares (`compress`, `security-headers`, `autodetect`), then its router's own, in the order the router lists them: a frame middleware, `lan` (a `403` outside the allowlist), a rate limiter where one applies, and `authelia` (a redirect to the portal without a session).

**Forward-auth fails closed.** While Authelia is down, every router that carries `authelia` answers `500`, signed in or not. The portal's route and the `authelia` middleware are labels on Traefik's container, not on Authelia's, so that they are loaded before Authelia is healthy: some OIDC clients read its settings as soon as it is.

**TLS 1.2 is limited to AEAD suites.** `config/traefik/tls.yaml`, the only file Traefik's file provider loads, restricts the `default` TLS options to ECDHE with AES-GCM or ChaCha20-Poly1305; TLS 1.3 negotiates its own. `make smoke` checks that a CBC handshake fails.

**Security headers**, on the `websecure` entrypoint:

| Header | Value |
|--------|-------|
| `Strict-Transport-Security` | `max-age=15552000; includeSubDomains` (180 days) |
| `X-Content-Type-Options` | `nosniff` |
| `Referrer-Policy` | `same-origin` |

`autodetect` fills in a missing `Content-Type`, never overriding a backend's: Traefik v3 sets none on the `lan` 403, and with `nosniff` a browser would download the denial as a file. It is listed last so it wraps the router middlewares that write such responses.

**`X-Frame-Options` is per router.** An entrypoint middleware wraps every router, so no router could opt out of it, and some must. Routers list `frame-deny` (`DENY`) themselves, or a `SAMEORIGIN` middleware of their own: `nextcloud-frame`, `trilium-frame`, `yuvomi-frame`, `element-frame`, `maigret-frame` and `vaultwarden-frame`. Four routers carry none: `vaultwarden-connector` ([why](#vaultwarden)), `paperless` (Paperless sends its own `SAMEORIGIN`), and the `tuwunel` and `livekit` API routers. List the frame middleware **first**: the `lan` 403 and the portal redirect short-circuit, so a middleware listed after them never sets its header on those responses. No test enforces this.

**Rate limits**, per source IP:

| Middleware | Average, burst | Routers | Sized for |
|------------|----------------|---------|-----------|
| `rate-limit-auth` | 10/s, 20 | `lldap` (before forward-auth), `aiostreams-public`, `aiometadata-public` | Credential stuffing on LLDAP; the upstream fan-out of a stream or addon request |
| `rate-limit-burst` | 100/s, 200 | `immich-public`, `aiostreams-catalog`, `aiometadata-art`, `kavita`, `audiobookshelf` | Pages that pull hundreds of locally cached images or catalogues at once |
| `rate-limit-portal` | 20/s, 200 | `authelia`, `hub` | One portal load fires up to 60 requests at once, and a browser restoring several tabs multiplies that. Caps floods, not guesses |
| `immich-share-limit` | 30/min, 20, per IPv6 `/64` | `immich-share-auth` | Share-password guessing; the `/64` bucket stops a client that picks a fresh address per request |

AIOStreams also limits its Stremio surfaces itself; `STREMIO_CATALOG_RATE_LIMIT_MAX_REQUESTS` and `STREMIO_STREAM_RATE_LIMIT_MAX_REQUESTS` are raised in `compose/compose-media.yaml`.

**The portal has no allowlist; Authelia's `regulation` handles guessing**: `max_retries: 3` within `find_time: 2m` bans for `ban_time: 5m`, in both `user` and `ip` modes. `user` alone would let one address spray many usernames without ever slowing down; `ip` is sound only because Traefik trusts no forwarded header.

**Traefik trusts no forwarded header.** Nothing proxies in front of it, so `websecure` declares no `forwardedHeaders.trustedIPs`, and the `authelia` middleware sets `trustForwardHeader=false`: Authelia evaluates the host and URI Traefik received, not a client's `X-Forwarded-Host` naming a laxer domain. The middleware forwards `Accept`, `Cookie` and `Authorization` (`authRequestHeaders`) so Authelia sees the session cookie.

## Access-control policies

Authelia's rules in evaluation order (`config/authelia/configuration.yml.template`, default policy **deny**). They apply to routers with the `authelia` middleware; OIDC clients are governed by their `authorization_policy` above.

| Domain | Subject | Policy |
|--------|---------|--------|
| `auth.*` | — | bypass (the portal itself) |
| `uptime.*`, `homepage.*`, `qbittorrent.*`, `prowlarr.*`, `kapowarr.*`, `lidarr.*`, `ytdl.*`, `stremthru.*`, `changes.*` | `household` group | one_factor |
| `hub.*` | any account | one_factor |
| `kavita.*`, `audiobooks.*`, from an address `lan` admits | — | bypass ([why](#kavita-and-audiobookshelf-open-without-the-vpn)) |
| `kavita.*`, paths `/kobo/<KEY>/` | — | bypass ([why](#kobo-sync-skips-the-portal)) |
| `kavita.*` | `app-kavita` group | one_factor |
| `audiobooks.*` | `app-audiobooks` group | one_factor |
| `headscale.*`, path `/admin` | `admin` group | two_factor |
| `vault.*`, path `/admin` | `admin` group | two_factor |
| `backrest.*`, `pihole.*`, `traefik.*`, `lldap.*`, `grafana.*`, `maigret.*`, `openclaw.*` | `admin` group | two_factor |
| anything else | — | **deny** |

**Nothing may follow the `admin` row for those seven domains.** Rules are first-match, and a `subject` the user does not satisfy is not a match, so a bare `two_factor` rule for `lldap.*` below it would let every account into the directory UI. Users change their own password through LLDAP's reset mail (`LLDAP_SMTP_OPTIONS__ENABLE_PASSWORD_RESET`).

**Groups come from LLDAP**, and add up. `scripts/lldap-bootstrap.py` creates them, and puts LLDAP's `admin` account in `admin` and `household` whenever they are empty; it changes no other membership.

| Group | For |
|-------|-----|
| `admin` | Your administrators: the `admin` rows above and the `admin_only` clients, and nothing else |
| `household` | Everyone who lives in the household, administrators included: the `household` row and every other client |
| `app-immich`, `app-nextcloud`, `app-chat` | Someone outside it who gets one service, named after its host, and the VPN to reach it, which opens neither the LAN nor anyone's device ([VPN](TAILSCALE.md#who-reaches-what)) |
| `app-kavita`, `app-audiobooks` | The same, for a service that opens [without the VPN](#kavita-and-audiobookshelf-open-without-the-vpn), so these two do not open it |
| `family-<name>` | The people of one family outside the household. You create it; it opens nothing, and [keeps them apart](#keeping-families-apart) from the others |

An account in no group opens nothing that asks Authelia but the hub, which tells it so: the only rule that asks for a sign-in and names no group, listed in `OPEN_TO_ANY_ACCOUNT` (`tests/testlib.py`): `tests/compose-invariants.py` refuses any other, and any path that skips the portal outside `OPEN_PATHS`. SearXNG, which has no sign-in, and the services with accounts of their own (n8n, Navidrome, ntfy, Trackhop) ask no group. `make authelia-check` signs one account per group in to every client and every host above, and CI runs it on every pull request.

**The family assistant is for `household` alone**: its members get an agent, an invitation to the family room, the Family calendar and the Family tasks. Leaving the group takes effect the next morning or with [`make people`](PEOPLE.md), except in the family room, where the Matrix server's administrator has to remove them ([AI](AI.md#when-someone-leaves-the-household)).

**Leaving a group does not end what is already open.** [People](PEOPLE.md#removing-someone) has the steps that do:

- **An OIDC service** keeps the person signed in: Authelia checks the policy at the sign-in alone, and a refresh token still works afterwards. The service's own session and app passwords live on too, until they are removed there.
- **On the VPN**, their devices keep their access until the next morning or `make people`, then reach nothing, though they stay registered. `household` left with LLDAP's `admin` alone is the exception: its last members [keep theirs](TAILSCALE.md#who-reaches-what).
- **Behind forward-auth**, Kavita and Audiobookshelf from the internet included, it takes up to five minutes, the time Authelia keeps a person's groups.
- **Public links stay public**: Immich and Nextcloud shares, Stremio add-on addresses, and the address a [Kobo](#kobo-sync-skips-the-portal) syncs with.

Four consequences of the groups:

- **LLDAP's own `lldap_*` groups never reach a client.** They are the directory's permission model, not application roles, so `groups_filter` is `(&(member={dn})(!(cn=lldap_*)))`. Keep regular accounts out of `lldap_strict_readonly`, which grants read access to the whole directory.
- **`admin` is Nextcloud's superuser group.** Group provisioning maps it onto Nextcloud's built-in `admin`, so making someone admin anywhere makes them a Nextcloud server administrator, with write access to the library tree.
- **Yuvomi keeps an administrator who left `admin`**, until one takes the role back ([why](ARCHITECTURE.md#the-household-organiser)).
- **In Immich, any group but `admin` makes a regular user.** An Immich administrator has to be in `admin`: in `household` alone, the next sign-in demotes them.

### Who sees which document

In Paperless-ngx, a member of `admin` sees and changes every document. Anyone else in `household` sees their own, those shared with them and those nobody owns, and can change or delete the first and the last; a deleted document stays 30 days in the trash.

- **A document from the inbox folder has no owner**, so the whole household sees it. One uploaded in the web page, an app or [from Google Drive](ARCHITECTURE.md#google-drive-folders-into-paperless) belongs to the account that sent it.
- **The rights come from Paperless's `household` group**, which `scripts/paperless-bootstrap.py` creates once: change them in **Settings → Users & Groups**. They leave out the instance's settings, mail accounts, workflows, other people's accounts, and share links, which open without a sign-in.
- **Paperless reads the groups again at every sign-in** and keeps only those that LLDAP has under the same name: a membership given by hand in Paperless goes at the next one.

### Keeping families apart

Several families can share one install. Everyone belongs to exactly one: `household`, or a `family-<name>` group that you create in LLDAP, next to the `app-` groups that open services to its members.

- **In Nextcloud, people find and share with their own family alone.** The share dialog, the contacts menu and the address book show nobody else, and Nextcloud refuses to share a file or a calendar with another family.
- **The families are copied from LLDAP** at each start, every morning and at each `make people` (`scripts/nextcloud-groups-bootstrap.py`), and at each person's sign-in, which undoes a change made to them in Nextcloud. Any other group is managed there by hand, and lets its members find each other too. Nobody leaves a group because LLDAP does not answer, or has lost its `household` group.
- **Outside the household, an account has 50 GB in Nextcloud, and as much in Immich.** The household has no limit. Both services read it at every sign-in, over a quota set there by hand. `$outsiders_gib` in `config/authelia/configuration.yml.template` changes it for both.
- **In the chat, a search finds only people one shares a room with.**

What two families can still see of each other:

| Where | What |
|-------|------|
| Nextcloud | The profile page and picture of an account, to who types its exact username, an email address. A file can be sent to that address too, as a federated share (`<email>@nextcloud.<HOST_NAME>`), which the other person has to accept |
| Nextcloud's statuses | The name, email address and message of whoever set a status, in a list the dashboard can show |
| Nextcloud's Teams | Every account, by a search. Teams [ignores the restriction](https://github.com/nextcloud/circles/issues/381): anyone can add anyone to a team and share files with it. `docker exec pi-nextcloud php occ app:disable circles` turns Teams off, for the household too |
| Immich | The name and email address of every account, when sharing an album. Immich has no groups, and hiding that list (`server.publicUsers`) would hide it from the household too |
| Chat | A message or an invitation, from who types a full address (`@name:chat.<HOST_NAME>`) |

People who must not know that the others exist need an instance of their own.

## Two-factor authentication

Required for the `admin` group on every admin surface: through forward-auth on Traefik, Pi-hole, Backrest, LLDAP, Grafana, Maigret, the OpenClaw Control UI, Headplane and Vaultwarden's `/admin`, and through the `admin_only` OIDC policy on Beszel, Dockhand, Headplane, Agentgateway and Grafana. Beszel's PocketBase console is the exception ([Per-service protection](#per-service-protection)). Adding a device to the VPN takes two factors too, for everyone, since anyone on the internet can start a registration and a household device reaches the whole LAN. Users enrol TOTP or WebAuthn at the portal, which first emails them a code ([without SMTP](INSTALLATION.md#1-create-your-users-in-lldap)). Passkey sign-in is enabled (`webauthn.enable_passkey_login`).

## Vaultwarden

The vault's data is in the shared PostgreSQL (role `vaultwarden`, with a [password of its own](#the-shared-postgresql)), reached over the internal `vault` network, which has no path to LLDAP. Attachments, sends and the RSA signing key stay in `${DATA_LOCATION}/vaultwarden`, owned by `1000:1000`; a restore has to keep that owner.

| Setting | Value | Why |
|---------|-------|-----|
| `SIGNUPS_ALLOWED` | `false` | Only the allowlist is in front; invite people from `/admin` (`INVITATIONS_ALLOWED=true`) |
| `SSO_ONLY` | `true` | Every account signs in through Authelia and must exist in LLDAP. No local fallback: with Authelia, LLDAP or PostgreSQL down, nobody signs in |
| `SSO_AUTH_ONLY_NOT_SESSION` | `true` | Authelia authenticates the login only; the session is Vaultwarden's own. Authelia's refresh tokens are single-use with no grace period, and Bitwarden clients refresh early, so one lost response would lock a client out for good |
| `EMERGENCY_ACCESS_ALLOWED` | `true` | Email-driven, so it needs SMTP ([Email](EMAIL.md)); the trusted contact needs an LLDAP account |

The master password is still required: it is the vault's encryption key and never reaches Authelia.

**Revocation lives in Vaultwarden.** Disabling an account in LLDAP does not end its open sessions, which last until Vaultwarden's refresh token idles out (up to 7 days). Use `/admin` → *Deauthorize sessions*.

**`/admin` has two gates.** The `vaultwarden-admin` router adds forward-auth (the `admin` group with two factors) in front of Vaultwarden's admin token. The token is random, not `PASSWORD`, since forward-auth already checks that password: `scripts/vaultwarden-pre-start.sh` generates it and hands the container only its Argon2id digest. Read it with:

```bash
sudo cat ${DATA_LOCATION}/vaultwarden-secrets/vaultwarden_admin_token
```

`/admin` is down whenever Authelia is. During an SSO outage, set `SSO_ONLY=false` in `compose/compose-cloud.yaml` and recreate `vaultwarden` to reopen master-password login — unless settings saved from `/admin` into `${DATA_LOCATION}/vaultwarden/config.json` override compose, in which case edit that file.

**Frame headers.** The API needs `SAMEORIGIN` (`vaultwarden-frame`), and `webauthn-connector.html` and `sso-connector.html` need none, because the browser extension frames them from its own origin; the `vaultwarden-connector` router exists only to carve those two paths out. A proxy that overwrote Vaultwarden's own headers would show up as an error in `/admin`'s diagnostics. The main router carries no forward-auth: Bitwarden clients cannot complete a portal.

## Secrets

Nothing secret is committed or baked into an image. The operator supplies `ADMIN_USER`, `PASSWORD` and third-party keys in `.env` ([Configuration](CONFIGURATION.md)); every other secret is generated by a hook on first start.

**Authelia's**, in `${DATA_LOCATION}/authelia-config/secrets/` (`0700`, files `0600`), written by `scripts/authelia-pre-start.sh` unless a row names another writer:

| File | Purpose |
|------|---------|
| `jwt_secret` | Password-reset tokens |
| `session_secret` | Session cookie |
| `storage_encryption_key` | Encrypts sensitive data in Authelia's database |
| `oidc_hmac_secret` | OIDC token HMAC |
| `oidc_private_key.pem` | RSA key signing ID tokens (RS256) |
| `oidc_<client>_secret.txt` + `_hash` | One pair per OIDC client: plaintext for the client, PBKDF2 hash for Authelia |
| `ldap_password` | Authelia's LLDAP bind password, a copy of `PASSWORD` ([accepted risk](#accepted-risks)) |
| `redis_password` | The shared Redis password ([below](#the-shared-redis-is-authenticated)); `scripts/redis-pre-start.sh` |
| `freshrss_oidc_crypto_key` | Encrypts `mod_auth_openidc`'s session cookie; `scripts/freshrss-pre-start.sh`. Regenerating it signs everyone out |
| `homepage_auth_secret` | Signs Homepage's session cookie; `scripts/homepage-pre-start.sh`. Regenerating it signs everyone out |

Authelia mounts that directory whole, so the secrets other containers need live elsewhere:

| Location | Holds | Written by |
|----------|-------|------------|
| `${DATA_LOCATION}/agentgateway/secrets/` | The gateway's keys, below | `agentgateway-pre-start.sh` |
| `${DATA_LOCATION}/vaultwarden-secrets/` | The `/admin` token and its digest, the database URL, a copy of the OIDC secret owned by uid 1000. No container mounts the token | `vaultwarden-pre-start.sh` |
| `${DATA_LOCATION}/postgres-secrets/roles/` | The passwords of the roles that do not share `PASSWORD` ([below](#the-shared-postgresql)) | `postgres-pre-start.sh` |
| `${DATA_LOCATION}/redis/` | Valkey's `requirepass` include and a bare copy of the password | `redis-pre-start.sh` |
| `${DATA_LOCATION}/paperless-secrets/` | Django's secret key, the role password, the Redis URL, the OIDC provider settings | `paperless-pre-start.py` |
| `${DATA_LOCATION}/headplane-secrets/` | The secret that signs Headplane's session cookie; regenerating it signs everyone out | `headscale-pre-start.sh` |
| `config/headplane/headscale_api_key` | Headplane's admin key to Headscale | `headscale-init.sh` |
| `${DATA_LOCATION}/tuwunel-secrets/` | The registration shared secret, worth an admin token on the homeserver | `tuwunel-pre-start.sh` |
| `${DATA_LOCATION}/openclaw/secrets/yuvomi/` | The assistant's token for the [household's lists](AI.md#the-households-lists) | `yuvomi-bootstrap.py` |
| `${DATA_LOCATION}/openclaw/secrets/forgejo_token` | The assistant bot's `write:repository` token, mounted only into the throwaway container that syncs its repositories: the agent holds no Forgejo credential | `openclaw-sync.py` |
| `${DATA_LOCATION}/digarr/digarr.env` | The key that encrypts the credentials in digarr's database, never rotated and backed up beside its dump; the password of its `pi-pcloud` account; the OIDC client secret | `digarr-pre-start.sh` |
| `${DATA_LOCATION}/yuvomi/data/.secrets/` | The key that encrypts Yuvomi's database and its copies, never rotated and backed up beside them: that database holds two app passwords of the family assistant's Nextcloud account, which open the Family calendar and tasks and what people share with it, and a key to Immich and a token to Paperless of an administrator's account; the one that signs its sessions | Yuvomi, on its first start |
| `${DATA_LOCATION}/yuvomi/secrets/` | A token with an administrator's rights in Yuvomi, to connect it to the other services. Yuvomi lets no token appoint an administrator, nor change how one signs in. Yuvomi's container does not mount it; revoked with it, or with the account of LLDAP's `admin` there ([another](TROUBLESHOOTING.md#yuvomi)) | `yuvomi-bootstrap.py` |
| `${DATA_LOCATION}/qbittorrent/ntfy-authorization` | qBittorrent's ntfy token, for the command it runs on each completed torrent | `qbittorrent-bootstrap.sh` |
| `config/homepage/secrets/` | Widget API keys | `homepage-pre-start.sh`, `homepage-widgets-bootstrap.sh` |
| `config/lldap/lldap.env` | `LLDAP_JWT_SECRET` | `lldap-pre-start.sh` |
| `config/livekit/livekit.env` | The API secret LiveKit and Tuwunel share | `livekit-pre-start.sh` |
| `config/n8n/n8n.env` | `N8N_RUNNERS_AUTH_TOKEN`: the task broker listens on `frontend`, and without it any container there could register as a runner and receive workflow code | `n8n-pre-start.sh` |
| `config/n8n/credentials-overwrite.env` | The gateway URL and `n8n_llm_key`, loaded by `n8n` but not by the runners, which execute workflow code ([AI](AI.md#n8ns-ai-nodes)) | `n8n-pre-start.sh` |
| `config/ntfy/ntfy.env` | Every ntfy password and token | `ntfy-pre-start.sh` |
| `config/searxng/searxng.env` | `SEARXNG_SECRET`, which signs the preferences cookie and image-proxy links | `searxng-pre-start.sh` |
| `config/lidarr/lidarr.env` | Lidarr's API key | `lidarr-pre-start.sh` |
| `config/qbittorrent/qbittorrent.env` | qBittorrent's WebUI password, which Shelfmark, Prowlarr, Lidarr, Kapowarr and the Homepage widget store in place of `PASSWORD`, so a client that leaks it gives away nothing else | `qbittorrent-pre-start.sh` |
| `config/backrest/backrest.env` | Backrest's login | `backrest-pre-start.sh` |
| `config/agentgateway/agentgateway.env` | Copies of the gateway keys and its OIDC client secret: the image is distroless, with no shell to read them from files | `agentgateway-pre-start.sh` |
| `config/openclaw/openclaw.env` | The gateway password, the bot's Matrix password, a copy of `openclaw_llm_key` | `openclaw-pre-start.py` |
| `config/aiostreams/aiostreams.env` | `SECRET_KEY`, which encrypts every stored configuration and is never rotated (every installed addon URL would stop resolving); `AIOSTREAMS_AUTH` (`<ADMIN_USER>:<PASSWORD>`), the HTTP Basic credential of the built-in proxy and usenet engine; the OIDC client secret | `aiostreams-pre-start.sh` |
| `config/aiometadata/aiometadata.env` | `ADMIN_KEY`, the admin bypass when the provider is unreachable, which also signs the artwork-proxy URLs; `REDIS_URL` with the password inlined; the OIDC client secret | `aiometadata-pre-start.sh` |
| `config/aiometadata/api-keys.env` | The provider keys, which you paste in; seeded commented out and never rewritten | `aiometadata-pre-start.sh` |

The rendered Headscale config (its OIDC client secret) and `qBittorrent.conf` carry secrets too. Every file under `config/` above is gitignored.

**The gateway's keys** (`${DATA_LOCATION}/agentgateway/secrets/`), independent of `PASSWORD` because `llm.<HOST_NAME>` carries no forward-auth. `make api-keys` prints the three a client presents (`llm_api_key`, `agent_api_key`, `mcp_api_key`):

| File | Opens |
|------|-------|
| `cookie_secret` | Encrypts the UI's OIDC session cookie; regenerating it signs everyone out |
| `llm_api_key` | `/v1` and `/openrouter/v1`, for Open WebUI, which mounts this file alone: the cookie secret beside it signs admin sessions |
| `agent_api_key` | `/openrouter/v1` only, for tools on other machines, so revoking it leaves Open WebUI working |
| `trilium_llm_key`, `n8n_llm_key`, `digarr_llm_key` | `/v1`, one key per consumer so revoking one leaves the others working |
| `self_llm_key` | `/assistant/v1`, `/local/v1`, and `my-computer` on `/v1`, for the gateway itself when it serves [`auto`](AI.md#one-name-for-every-client-auto) and [`local`](AI.md#what-must-stay-home-local); no client holds it |
| `mcp_api_key` | `/mcp`, which reads and writes every note, so it is not a `/v1` key |
| `openclaw_llm_key` | The assistant's `/assistant/v1` route, and on `/v1` only the [`my-computer`](AI.md#a-model-on-your-own-computer) model that route tries first, so whatever a prompt talks the agent into, it reaches no other model |
| `trilium_etapi_token` | Trilium's API, presented by the MCP target; minted by `scripts/trilium-bootstrap.sh`. Paste one from *Options → ETAPI* if the owner password is not `PASSWORD` |

**How a secret reaches its container.** As a read-only file mount, a `*_FILE` variable, or a value the hook writes into the service's own configuration (Kavita's `appsettings.json`, Shelfmark's `plugins/security.json` and `settings.json`) or pushes through its API (Audiobookshelf) or its command line's standard input (Navidrome). Open WebUI, Trilium and Homepage have no `*_FILE` variant and read theirs from a mounted file in an entrypoint wrapper. A value in an `env_file` shows in `docker inspect`: for OIDC client secrets that is AIOStreams, AIOMetadata and digarr (environment-only upstream) and Agentgateway (distroless). Whoever can run `docker inspect` already controls every container.

**A file that carries a secret is `0600` from creation.** lib.sh's `write_secret_file` renders into a `mktemp` file and moves it into place, so no secret ever sits in a world-readable file between a write and a `chmod`.

**A credential the scripts hand to curl, jq, sed or htpasswd is not on a command line**, which any local account can read in the process table. curl gets its credential headers, and a URL that holds a key, on stdin or through a file descriptor; jq gets a value in its environment, which only its own account and root can read; sed gets its script, and htpasswd the password, on stdin.

**A few secrets are `0644`, each inside a `0700` directory**, because a non-root uid in the container reads them while the hook runs as root under systemd and as the project owner under `make update`, and no single owner suits both: `oidc_grafana_secret.txt` (Grafana, uid 472) and Yuvomi's (uid 1000), the two files under `${DATA_LOCATION}/redis` (Valkey, uid 999; Nextcloud's `www-data` re-reads the password), the Homepage widget keys (also read by Grafana's [API panels](MONITORING.md#panels-that-read-a-services-api)) and the Postgres role passwords (uid 999). The authoritative copy of the Redis password stays `0600`.

**Rotation.** `make rotate-password` and `make rotate-password-full` rotate `PASSWORD` and what derives from it ([Configuration](CONFIGURATION.md#changing-passwords)). `make rotate-secret TARGET=<name>` rotates an independent secret and reaches every consumer: `backrest-auth`, `restic-s3`, `restic-usb`, `s3-keys`, `beszel-token`, `n8n-runner`, `vaultwarden`, `ntfy`, `qbittorrent`, `redis-auth`, `postgres-roles`. A step that fails before the consumers have the new value restores the files it touched. After that the new value stays, each target ends on a check of its effect, and the command exits non-zero naming what failed. `make check-secrets` runs the checks alone, which also catches drift no rotation caused.

**The Google Drive import** ([Architecture](ARCHITECTURE.md#google-drive-folders-into-paperless)) stores two credentials per person in n8n's database: a Google refresh token with the full `drive` scope and a Paperless API token acting as that person. They are encrypted with n8n's key in its `n8n_data` volume, so that volume or its backup holds them, and anyone who administers n8n can use them. Revoke them in the Google account's third-party connections and by regenerating the Paperless token.

**The bank import** ([Architecture](ARCHITECTURE.md#bank-transactions-into-yuvomi)) stores there, in the same way, the key of an Enable Banking application, which opens nothing without an authorization given at the bank, a Yuvomi token that only reaches the budget, and an ntfy token that only reaches `monitoring`. n8n's database also holds, unencrypted, the date and amount of each recent transaction, with its reference or else its name, so that none is added twice, and the data of a failed run for as long as it keeps those; a successful one leaves none. Its address opens without a sign-in, to the `lan` allowlist alone: all it does is send the browser to the bank's page, or take the bank's answer to the last request it made. `make rotate-secret TARGET=ntfy` leaves that ntfy token as it is. To revoke, withdraw the authorization at the bank, remove the application from Enable Banking's control panel, and delete the two tokens: Yuvomi's in its settings, ntfy's with `docker compose exec ntfy ntfy token remove n8n <token>`.

## The shared Redis is authenticated

The one Valkey instance holds Authelia's sessions (database 1), Immich's and Nextcloud's caches, AIOMetadata's sign-in sessions and Paperless-ngx's task queue (database 2). Every container on `auth`, `immich`, `nextcloud`, `aiometadata` and `paperless` can open `redis:6379`, and one that could reach an unauthenticated session store could read or forge an SSO session. So `requirepass` is set on the `default` user; a per-service ACL user would protect nothing while `default` answered without a password.

The password is generated, not `PASSWORD`, so `rotate-password.sh` needs no multi-service restart. `make rotate-secret TARGET=redis-auth` recreates Valkey first, then every service that depends on it — by force, since for most of them only a bind-mounted file changed. A consumer left on the old password fails every call with `NOAUTH`; for AIOMetadata that means SSO down.

| Consumer | How it reads the password |
|----------|---------------------------|
| Valkey | `requirepass` in `${DATA_LOCATION}/redis/redis-auth.conf`, which `config/redis/valkey.conf` includes |
| Authelia | `session.redis.password`, from `redis_password` |
| Immich | `REDIS_PASSWORD_FILE` |
| Nextcloud | `REDIS_HOST_PASSWORD_FILE`, re-read per request by `www-data`, hence the `0644` copy |
| Paperless-ngx | `PAPERLESS_REDIS_FILE`, a whole URL under `paperless-secrets/` |
| AIOMetadata | `REDIS_URL` in its env file, the one consumer with no `*_FILE` variant |

The healthcheck authenticates and matches `PONG`, because `valkey-cli ping` exits 0 on a `NOAUTH` reply.

## The shared PostgreSQL

One cluster serves every Postgres-backed service, each with a role and database of its own (`config/postgres/init-databases.sh`), on each one's internal segment: `immich`, `nextcloud`, `auth`, `ai`, `vault`, `rss`, `forge`, `paperless` and `digarr`. Backrest reaches it over `immich`, `nextcloud` and `auth`.

**The superuser has no password.** `PASSWORD` is in the environment of most of those services and of Backrest, so a superuser accepting it would make any of them owner of every database. Without one, `scram-sha-256` refuses `postgres` over TCP, while `docker exec pi-postgres psql -U postgres` still gets in through the local socket — all that the bootstrap, a [major upgrade](POSTGRES-UPGRADE.md), `rotate-password.sh` and a [dump restore](BACKUP.md#postgresql-dumps) need. `init-databases.sh` drops it when the cluster is created, and `postgres-bootstrap.sh` on every boot, because a major upgrade's target cluster starts with one.

**Five roles have a password of their own**: `vaultwarden`, `authelia`, `lldap`, `paperless` and `digarr` (`OWN_PASSWORD_SERVICES`), so only their service and Backrest, among the containers without the Docker socket, can open the vault, the portal's second-factor secrets, the directory, every archived document's text, and digarr's accounts and sessions. `scripts/postgres-pre-start.sh` generates each into `${DATA_LOCATION}/postgres-secrets/roles/` before the cluster starts. Each service gets its own file and no other: Authelia and digarr mount theirs from `roles/`, Vaultwarden, LLDAP and Paperless read theirs through a file their pre-start hook renders under `${DATA_LOCATION}/<service>-secrets/`, and Backrest mounts the directory. `rotate-password.sh` leaves these roles alone; `make rotate-secret TARGET=postgres-roles` rotates them, and moves a newly listed role onto its own password.

## The Docker socket

The socket is root on the host: `:ro` protects the file, not the API behind it. Traefik, Homepage and Uptime Kuma only list and inspect containers and follow events, so they reach the API through `socket-proxy` on the internal `docker_api` network, which refuses every write and a container's logs, exec and archive endpoints. It still serves every container's labels and environment, some of which hold secrets: a compromised Traefik can read them, but cannot start, stop or exec into anything.

Five services mount the socket itself, each listed with its reason in `DOCKER_SOCKET` in `tests/compose-invariants.py`: socket-proxy; Dockhand, which manages containers; Headplane, which restarts Headscale; `beszel-agent`, on the host network outside `docker_api`; and `system-tools`, which reads container logs the proxy would otherwise serve to every `docker_api` member. Any other service that mounts it fails `make test`.

## Privileges inside a container

Every service runs with `no-new-privileges`, set in `x-service-defaults`: no process in it gains rights from a setuid binary or from file capabilities, whatever a compromised service manages to run. An image that starts as root and steps down to a user is not affected. Pi-hole goes without: its DNS server runs as a user and gets `SYS_NICE`, which its priority over the rest of the stack needs, from capabilities on its binary. The exceptions are listed with their reason in `GAINS_PRIVILEGES` in `tests/compose-invariants.py`; any other service without the option fails `make test`.

## Network segmentation

The full list of networks, subnets and members is in [Networking → Network isolation](NETWORKING.md#network-isolation). The security rules behind it:

- **A service with no east-west consumer gets its own segment with Traefik**, off `frontend`: `dockhand`, `vaultwarden_web`, the internal `openclaw_web`, `backup`, which Homepage's widget also joins, and `shelfmark`, which also seats the two services Shelfmark calls. The data segments behind the apps are `internal: true`, and each `egress_*` network gives one container internet access and no peer.
- **Inside `frontend` there is no isolation.** Any member can open any other member's `expose`d port with no `lan` middleware or forward-auth in the path. That is a property of a Docker bridge (`enable_icc=false` would also cut Traefik off from its backends), so services that need no east-west traffic keep moving onto segments of their own.
- **A network Traefik serves from must sit inside `ALLOW_IP_RANGES`**, or `lan` answers its requests with a bare 403. `install.sh` writes `/etc/docker/daemon.json` with a `172.30.128.0/17` address pool in `/24`s, inside `172.30.0.0/16` and above the subnets `compose.yaml` pins, and `"ip6tables": true`, which the `[::]` publishes depend on. On a host that already has a `daemon.json`, the installer only warns and prints the keys to add. The `egress_*` networks are pinned outside the range on purpose: with unrestricted egress, an address inside it would be a hairpin route to every LAN-only service.

## Accepted risks

Deliberate trade-offs, written down so they are not rediscovered as findings.

**`system-tools` answers without authentication on `frontend` and `ai`.** Its `/status/{topic}` endpoints disclose the tailnet inventory (device names and owners), and `/status/errors` the log tail of whatever is failing, which can include a connection string. Reaching it takes code execution in a container on those networks first; the assistant's `system_status` tool offers the diagnostic topics only to admins' agents and `errors` to nobody. A bearer token would close it, deferred for its integration cost.

**FreshRSS writes its environment to a world-readable file inside its container.** Setting `CRON_MIN`, which installs the feed-refresh crontab, makes the image's entrypoint dump the environment to `/var/www/FreshRSS/Docker/env.txt` (`0644`), so the OIDC client secret and the database password are readable by any process in that container. The file stays in the writable layer, never on the host disk or in a backup; the alternative is feeds refreshing only while the reader is open.

**Pi-hole's public upstreams see a share of normal traffic.** dnsmasq spreads queries across Unbound and the public resolvers, and `strict-order` would leave DNSSEC-bogus domains unanswered ([Networking](NETWORKING.md#the-dns-pipeline)). Both public resolvers validate DNSSEC, so the cost is privacy, not integrity.

**The download tooling is one-factor.** From the LAN or the VPN, a `household` password alone opens qBittorrent, Prowlarr, Kapowarr, Lidarr and yubal, where Prowlarr exposes indexer credentials and its API key. To change it, move those domains to a `two_factor` rule.

**`ALLOW_IP_RANGES` includes `172.30.0.0/16`.** Every container passes `lan`, so a compromised one reaches any `lan`-gated router through Traefik. Narrowing it means pinning addresses for Uptime Kuma's probes and the tailnet and host gateways; most services behind those routers have their own login, so the gain is judged smaller than the breakage risk. The Docker networks have no IPv6 counterpart in the list ([Configuration](CONFIGURATION.md#network)).

**`HOST_LAN_SUBNET6` allowlists a globally routable prefix.** It admits what the IPv4 LAN subnet admits: a source address cannot be forged through a TCP handshake, so only devices on the link present one from that range. It goes stale like `WAN_HAIRPIN_IP` below, bounded by the same timer.

**The IPv6 surface is one container.** Only Traefik has an IPv6 address, so no other container is reachable over IPv6 whatever the router allows ([Networking → IPv6](NETWORKING.md#ipv6)). The host's own `[::]` listeners (Tailscale's WireGuard, typically SSH) have no NAT in front of them, so a router rule for IPv6 must name port `443`, never the host.

**`WAN_HAIRPIN_IP` allowlists the line's own public address**, so a LAN client that resolves through the router rather than Pi-hole, and gets hairpinned with its source rewritten to that address, passes `lan`, and counts as inside for [Kavita and Audiobookshelf](#kavita-and-audiobookshelf-open-without-the-vpn) ([Networking](NETWORKING.md#routers-that-cannot-set-the-dhcp-dns-option)). On a line whose address is not shared it admits no new source. What remains is staleness: after the address moves, whoever inherits it passes `lan` until `pi-pcloud-wan-allowlist.timer` (every 15 minutes) updates it, or for as long as neither IP echo service answers. **On a shared line (CGNAT) it admits the other subscribers** wherever the provider forwards them a way in, and the script cannot tell: the echo services see the provider's public address. If your router's WAN address is not the one a "what is my IP" page shows, the line is shared, unless a second router of yours stands in between; where a provider splits one address by port ranges, the two are the same and only the provider can say. Set `WAN_HAIRPIN=false` in `.env` there, or anywhere to remove the risk: the timer clears the entry and leaves `HOST_LAN_SUBNET6` alone, and every LAN client then has to resolve through Pi-hole.

**Pi-hole does not block iCloud Private Relay** (`FTLCONF_dns_specialDomains_iCloudPrivateRelay: "false"`). Safari traffic on Apple devices then leaves through Apple's relay, unfiltered and resolved by Apple, though local names still resolve through Pi-hole. The block surfaces on Apple devices as a warning that invites router changes which would take every client off Pi-hole. The two other anti-bypass defaults stay on. Set the variable back to `"true"` in `compose/compose-network.yaml` to restore the block.

**Authelia binds to LLDAP as the directory's admin**, with `PASSWORD`. A dedicated account in `lldap_password_manager` would be tighter (password reset rules out a read-only one), but it needs its own bootstrap, secret and rotation path.

## Sessions

| Setting | Value |
|---------|-------|
| Portal session cookie | `authelia_session` on `<HOST_NAME>`, so every subdomain receives it; Secure, HttpOnly, `SameSite=Lax` |
| Inactivity timeout | 45 minutes |
| Absolute expiry | 12 hours; 1 month with "remember me" |
| OIDC lifespans | authorization code 1 minute, access and ID tokens 1 hour, refresh token 90 days |

Sessions live in Redis; persistent state (preferences, TOTP and WebAuthn credentials) lives in PostgreSQL.

## Operating it

- **After a leak**, rotate with `make rotate-password` (the LLDAP admin and Authelia, the SSO credential) or `make rotate-password-full` (also every Postgres role and every other service using `PASSWORD`). See [Configuration → Changing passwords](CONFIGURATION.md#changing-passwords).
- **Failed logins reach your phone.** The Authelia log watcher publishes failed logins, regulation bans and rejected OIDC grants to the ntfy `security` topic ([Monitoring](MONITORING.md#authelia-log-alerts)).
- **No service reports usage statistics.** n8n, Kavita, Navidrome, Grafana, Lidarr and Prowlarr collect them by default and have them turned off; Tailscale's node uploads no logs. Update checks are off too where a setting exists, since Dependabot bumps the images. Pi-hole and Audiobookshelf have none, and still ask GitHub for their latest release.
- **Data at rest is not encrypted by the stack.** TLS covers transport and restic encrypts the backups, but Postgres and Redis data on disk is plain; put `DATA_LOCATION` on an encrypted filesystem if that matters to you.
