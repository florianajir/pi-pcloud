# Installation

## Before you start

The hardware, the Cloudflare domain and the router port forward are listed in the README's [Requirements](../README.md#requirements); [Networking → Ports](NETWORKING.md#ports) says what each port is for. IPv6 from the internet needs a firewall rule rather than a forward, then [`IPV6_PUBLIC_RECORDS`](CONFIGURATION.md#network). The installer installs Docker and the Compose plugin if they are missing.

## Guided install

```bash
curl -fsSL https://github.com/florianajir/pi-pcloud/releases/latest/download/install.sh | sh
```

The installer:

1. **Checks prerequisites** — `git`, `make`, `curl`, `jq`, `acl`, Docker and the Compose plugin — and offers to install the missing ones through `apt-get` and [get.docker.com](https://get.docker.com). After a fresh Docker install, log out and back in, then re-run it: the `docker` group only applies at the next login.
2. **Gives Docker an address pool.** When `/etc/docker/daemon.json` does not exist, it writes one with `default-address-pools` inside `172.30.0.0/16` and `ip6tables` on, and restarts Docker. An existing file is left alone, with a warning if it lacks either: networks allocated outside `ALLOW_IP_RANGES` get a bare 403 from Traefik.
3. **Clones the repository** into `~/pi-pcloud` (`/opt/pi-pcloud` as root), at the latest [release](https://github.com/florianajir/pi-pcloud/releases). `PI_PCLOUD_DIR=/path` overrides the directory; run from inside a clone, it reuses that checkout, fast-forwarded to the release.
4. **Builds `.env`** from `.env.dist`. It prompts for the [required variables](CONFIGURATION.md#required-variables), offering the detected timezone and LAN address, `admin` as the user, and a generated `PASSWORD` on Enter. The network layout is detected without asking (below).
5. **Asks which services to run**, with the `make config` picker and everything ticked ([Choosing which services run](CONFIGURATION.md#choosing-which-services-run)). Without `python3` or a terminal it keeps every service enabled.
6. **Runs `make preflight`, then `make install`.**

Prompts use `whiptail` dialogs when it is installed and fall back to plain terminal prompts otherwise.

### What it detects, and when it asks anyway

macvlan gives Pi-hole its own LAN address and needs a wired parent, so the layout is resolved before the first prompt:

| Situation | What happens |
|-----------|--------------|
| Parent interface is Wi-Fi, or a VPN tunnel owns the default route | Asks for confirmation |
| Subnet is not a `/24` | Asks for `PIHOLE_IP` |
| Something answers a ping at the candidate Pi-hole address (`.250`, then `.249`, `.248`, `.247`) | Skips it |
| Layout cannot be determined | Asks before falling back to every `192.168.1.0/24` default from `.env.dist` |

An unattended run stops instead of asking: export the value concerned (`HOST_LAN_PARENT`, `PIHOLE_IP`, or the whole layout) and re-run.

### Re-running and unattended installs

Re-running is safe: an existing clone is fast-forwarded, an existing `.env` is never modified, and `.env` only appears once fully configured, so an interrupted run starts over cleanly.

An exported variable answers its prompt: any required variable, the network values (`HOST_LAN_PARENT`, `HOST_LAN_SUBNET`, `HOST_LAN_GATEWAY`, `PIHOLE_IP`, `ALLOW_IP_RANGES`) instead of detection, and `COMPOSE_PROFILES` instead of the picker. Without a terminal and without `COMPOSE_PROFILES`, every service is enabled:

```bash
export HOST_NAME=pi.example.com EMAIL=admin@example.com ADMIN_USER=admin PASSWORD='…'
export CLOUDFLARE_DNS_API_TOKEN='…' CLOUDFLARE_ZONE_ID='…'
export COMPOSE_PROFILES=nextcloud,immich-server,immich-machine-learning
curl -fsSL https://github.com/florianajir/pi-pcloud/releases/latest/download/install.sh | sh
```

An unattended run needs passwordless sudo, since `make install` applies sysctl, `/etc/hosts` and systemd changes. Values must follow the [`.env` value syntax](CONFIGURATION.md). The optional settings (SMTP, S3 backups, `DEFAULT_LANGUAGE`) are left empty for you to fill in later.

## Manual install

```bash
sudo apt install git make curl jq acl   # and Docker with its Compose plugin
git clone https://github.com/florianajir/pi-pcloud.git
cd pi-pcloud
git reset --hard "$(git describe --tags --abbrev=0)"   # back from main's tip to the latest release
cp .env.dist .env && chmod 600 .env   # fill in the required variables
make preflight                        # .env, Docker, cgroup version, memory limits, kernel IPv6
make install                          # host files, systemd units, then the stack
make logs                             # the first start takes a few minutes
```

The variables are in [Configuration](CONFIGURATION.md#required-variables). Before `make install`, give Docker the address pool the installer would, unless `/etc/docker/daemon.json` already sets one, then `sudo systemctl restart docker`:

```json
{
  "default-address-pools": [
    { "base": "172.30.128.0/17", "size": 24 }
  ],
  "ip6tables": true
}
```

## First login

### 1. Create your users in LLDAP

Visit `https://lldap.<HOST_NAME>`. The page asks for two sign-ins, both as `admin` with your `PASSWORD`: Authelia's, which also wants a second factor, then LLDAP's own.

Authelia emails a code to `EMAIL` before it lets you enrol that factor. Without [SMTP](EMAIL.md), generate it on the Pi instead, and add the `otpauth://` address it prints to your authenticator app:

```bash
docker exec pi-authelia authelia storage user totp generate admin
```

Then, in LLDAP:

- Create users under **Admin → Users**.
- Add everyone who lives in the household to the **`household` group**, administrators included: it opens every service but the admin tools, and the family assistant answers its members alone. Like `admin`, it exists from the first start, with LLDAP's `admin` account in it.
- For someone outside the household, use the `app-` and `family-` groups instead: [People](PEOPLE.md) has the steps, and the usernames to avoid, for whoever you add, and for someone who leaves. An account in no group opens only the hub, which tells it to ask you.
- Add your admin accounts to the **`admin` group**, too. It opens the admin tools, with 2FA ([Security](SECURITY.md#access-control-policies)), and makes an account a Nextcloud, Immich and Paperless-ngx administrator. In Yuvomi, [an administrator appoints the others](#9-the-other-one-time-steps).
- Leave the built-in `lldap_*` groups to the accounts that administer the directory. They are filtered out of the `groups` claim, and `lldap_strict_readonly` grants read access to every user record.

Then run `make people`, or their devices join the VPN and reach nothing until the next morning.

### 2. Log in through the SSO portal

Visit `https://auth.<HOST_NAME>` and sign in with an LLDAP account. Admins are asked to enrol TOTP or a WebAuthn key the first time they open an admin tool; without SMTP, run the command above with their username.

### 3. Open your services

Give people one address, `https://hub.<HOST_NAME>`: it opens from anywhere, shows each person [their services](ARCHITECTURE.md#the-hub) and the apps to install, and walks their phone onto the VPN. The VPN accepts `household` and the `app-` groups whose service needs it ([who reaches what](TAILSCALE.md#who-reaches-what)).

`https://homepage.<HOST_NAME>` lists every service with live widgets. Each one at `https://<name>.<HOST_NAME>` sends you to the portal if it needs to; how each is protected is in [Security](SECURITY.md#per-service-protection).

### 4. Kavita — one manual step

`scripts/kavita-oidc-bootstrap.sh` configures Kavita's SSO through its settings API, which needs an admin account a fresh install does not have:

1. Visit `https://kavita.<HOST_NAME>` and create the **admin account** by normal registration, before you add anyone to `app-kavita`: the first visitor gets it.
2. Run `make update`, or wait for the next start. The hooks fill in the OIDC client and Kavita's own address, turn on auto-provisioning, keep role sync off so new SSO accounts get Kavita's default roles, and add the **Comics**, **Manga**, **Books** and **Magazines** libraries and the Homepage widget key. Promote another admin in **Settings → Users**.
3. Optionally, once an SSO login works, turn on **Disable password authentication** in **Settings → OpenID Connect**. The hook leaves it to you, since set too early it locks you out.

### 5. Shelfmark — optional sources

Sign-in, Prowlarr, qBittorrent, ntfy and SMTP are configured for you, and every Authelia user is provisioned on first sign-in, as an admin if they are in `admin`. Optionally:

- **Direct Download**, which fetches from websites instead of your indexers, is off and has no mirror: which sites to use is your choice. Turn it on under **Settings → Download Sources**, then add a mirror that can be searched under **Settings → Mirrors** ([which ones can](https://github.com/calibrain/shelfmark/blob/main/docs/troubleshooting.md)). A site behind a challenge page also needs a solver of your own, FlareSolverr or compatible, entered under **Settings → Cloudflare Bypass**: it fetches those pages from its own address, not through the VPN, and does not clear every kind of challenge.
- **Metadata keys**: [`HARDCOVER_API_KEY`](CONFIGURATION.md#third-party-api-keys) for audiobooks, `GOOGLE_API_KEY` for book summaries and editions.

The default search language is seeded once from `DEFAULT_LANGUAGE`; each user changes theirs under **Settings → Search Mode**.

### 6. Audiobookshelf — nothing to do

`scripts/audiobookshelf-bootstrap.sh` creates the root account (`ADMIN_USER` / `PASSWORD`), the SSO client and an **Audiobooks** library on `download/audiobooks/`, with the Audible storefront matching `DEFAULT_LANGUAGE` as its metadata provider. Worth knowing:

- **Local login is off**: SSO is the only way in, for the web and the mobile apps.
- **SSO matches the root account by email.** An LLDAP account whose address differs from `EMAIL` gets a second, plain account.
- **Do not revoke the `pi-web-bootstrap` API key** under **Settings → API Keys**: with local login off it is the only credential the scripts have. [Troubleshooting](TROUBLESHOOTING.md#books-and-audiobooks) has the way back in.

### 7. Chat — sign in yourself first

The first account to sign in to `https://chat.<HOST_NAME>` becomes the Matrix server's admin, so sign in before anyone else, with your own LLDAP account.

- **Accounts are created on the first SSO sign-in**, as `@<uid>:chat.<HOST_NAME>`. That server name is permanent: the database cannot move to another `HOST_NAME`.
- **On a phone, use Element X** with `chat.<HOST_NAME>` as the server, over the LAN or the tailnet. Calls need Element X 26.11 or later, or Element Web.
- **Federation is off**: nobody outside this server can join or message a room.

### 8. Music — artists, accounts and playlists

- **Lidarr** (`https://lidarr.<HOST_NAME>`) is wired to its `download/music/` folder, qBittorrent and Prowlarr. Follow artists there; each one's **Monitor** option decides which existing albums are searched for, and later releases are monitored.
- **Navidrome** (`https://music.<HOST_NAME>`) opens with SSO: a person's first sign-in creates their account, or opens the one that already has their LLDAP username. Its admin is the account named `ADMIN_USER`. [Subsonic and OpenSubsonic apps](https://www.navidrome.org/apps/), Trackhop and digarr need a password instead: each person chooses one on their own page in Navidrome, from the menu at the top right. The apps connect to the same address, over the LAN or the tailnet. Leave the admin's as it is: it is `PASSWORD`, which the hooks and [the rotation](CONFIGURATION.md#changing-passwords) rely on.
- **Trackhop** (`https://playlists.<HOST_NAME>`) copies each person's streaming playlists into their Navidrome account. Sign in as `ADMIN_USER` / `PASSWORD` (as `admin` if Trackhop refuses `ADMIN_USER`: letters, digits, `-` and `_` only, 32 at most), add each person under **Users** and send them the invitation link. Untick **Unofficial connectors**, which sign in with browser cookies that open the whole Google account, and keep **API and command line**, which links each person's Trackhop to Lidarr the next morning (or `make people` right away). Then each person connects **YouTube Music (Google API)** with a Google key of their own ([Trackhop's guide](https://github.com/xlollx/Trackhop/blob/main/docs/guide/youtube-google-key.md)), connects **Subsonic / Navidrome** at `http://pi-navidrome:4533` with their Navidrome account, and syncs each playlist to Navidrome daily.
- **yubal** (`https://ytdl.<HOST_NAME>`) downloads the songs of the playlists it follows on Monday and Thursday nights, at most 240 new songs an hour. Set a YouTube Music playlist to **Unlisted** and subscribe to its link in yubal; its songs join the person's playlist at the next Trackhop sync.
- **digarr** (`https://discover.<HOST_NAME>`) suggests artists and albums. Each person signs in with SSO, and their account is linked to Lidarr the next morning, or right away with `make people`: until then what they approve is not fetched. In **Settings → Connections**, each person connects a listening history: ListenBrainz or Last.fm for what they play, or Subsonic at `http://pi-navidrome:4533` with their Navidrome account, which gives only the artists they starred and the library, not their plays. A scan suggests artists only, and approving one downloads nothing unless the dialog is told which albums to monitor: turn on **Settings → Recommendations → Net-new album discovery** to be offered albums too. Leave **Auto-Approve** off, or choose what it monitors: the default is every album of the artist. The built-in weekly scan covers one account, the most recent admin; everyone else schedules their own under **Discover → Discovery Modes**.

### 9. The other one-time steps

- **Paperless-ngx**: each person of `household` can file, edit and delete documents from their first sign-in, and [sees theirs, and those nobody owns](SECURITY.md#who-sees-which-document). Share the ones the household needs, or set how new ones are shared, under **Settings → Permissions**, for each person who files them.
- **Trilium**: bind its SSO to your account once — see [Security](SECURITY.md#triliums-sso-has-to-be-enrolled-by-hand-once).
- **Yuvomi** (`https://family.<HOST_NAME>`): sign in to it, to Immich and to Paperless-ngx with your own account, one of the `admin` group, then run `make people` or wait for the next morning: Yuvomi is then connected to the other two. Its first administrator is LLDAP's `admin`: unless that is the account you use, sign in to Yuvomi with it once, and turn on **System admin** for your own under **Settings → Household → Members** ([why](ARCHITECTURE.md#the-household-organiser)). Then put photos in Immich's "Yuvomi" album to see them on the screensaver. To use someone else's account there, under **Settings → Household**: **Photos and weather** takes an Immich API key with the `asset.read` and `asset.view` permissions and the album's id, the last part of its address; in **Document management (DMS)**, replace the account by one at `https://docs.<HOST_NAME>` with the token in their Paperless profile.

  The [Family calendar](AI.md#the-family-calendar) is connected by itself when the assistant and Nextcloud run. For another calendar, create an app password in Nextcloud (**Settings → Security**), then, in Yuvomi's **Settings → Household → Calendar sync**, add a CalDAV account at `https://nextcloud.<HOST_NAME>/remote.php/dav` and turn on only the calendars the whole household may read. Each person then chooses, in their own settings, the calendar their new events go to.

  The household's tasks are [in Nextcloud too](ARCHITECTURE.md#the-household-organiser), in a list named "Family tasks". To tick them off in a phone's own app, such as Reminders on an iPhone or Tasks.org on Android, each person adds there a CalDAV account at `https://nextcloud.<HOST_NAME>/remote.php/dav`, with an app password of their own. For the tasks they add in Yuvomi to go there, they choose that list under **Settings → Modules → Tasks → Task defaults**.

  For Yuvomi to show the household some contacts, their owner shares the address book with "Family assistant" in Nextcloud Contacts.
- **Prowlarr** starts with no indexer: the ones you add at `https://prowlarr.<HOST_NAME>` reach the services that search through it.
- **Downloads** need the VPN credentials file — see [Configuration](CONFIGURATION.md#download-vpn-gluetun).

## Next steps

- **[Connect your devices to the VPN](TAILSCALE.md)** — one command per device.
- **[Set up off-site backups](CONFIGURATION.md#s3-storage)** — S3 credentials plus a repository password.
- **[Configure SMTP](EMAIL.md)** — password resets and alert emails.
- **[Subscribe to the ntfy topics](MONITORING.md#ntfy-topics)** — alerts on your phone.
- Something not working? **[Troubleshooting](TROUBLESHOOTING.md)**.
