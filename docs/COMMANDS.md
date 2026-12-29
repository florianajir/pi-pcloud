# Commands

Everything is a `make` target run from the project directory. `make install` also puts a **`pi-pcloud` command** on your `PATH` that forwards to the same targets from anywhere, with the same arguments, output and exit code:

```bash
pi-pcloud status             # make status
pi-pcloud enable kavita      # make enable kavita
pi-pcloud                    # the command list, as make help
```

It is a symlink to `scripts/pi-pcloud` in the checkout, so `make update` updates it; `PI_PCLOUD_DIR` points it at another checkout. Completion covers the commands and, after `enable` / `disable`, the service names, in bash and zsh from the next shell. Targets that take a service or a key take it positionally; `make` also accepts `s=<service>`.

## Reference

### Lifecycle

| Command | What it does |
|---------|--------------|
| `make preflight` | Validate `.env`, then check that Docker answers, which cgroup version runs, that memory limits are enforced and that the kernel has IPv6 |
| `make install` | `check-env`, `install-system`, then start the stack under systemd; `SKIP_START=1` skips the start |
| `make install-system` | `check-env`, then re-apply only the host files: sysctl, kernel module and journald drop-ins, swap size, kernel command line, `/etc/hosts`, systemd units and timers, the `pi-pcloud` command and its completions |
| `make start` / `make stop` / `make restart` | Start the systemd unit / `docker compose down` and stop the unit / both, a full restart |
| `make update [ref=main]` | Move to the latest release, or to `main`'s tip with `ref=main`; pull the images, rebuild, re-apply the host files, apply in place — [below](#what-make-update-does) |
| `make update-images` | The same on the current commit, without the host files or the watcher restart: pull, rebuild, recreate the containers whose image moved |
| `make pg-upgrade to=<image>` | Move the shared Postgres cluster to a new major (dump and restore, old data kept). One step of a procedure: read [Postgres upgrades](POSTGRES-UPGRADE.md) first |
| `make uninstall` | After a typed `yes`, remove the stack, the volumes of the enabled services and every volume Backrest backs up (a disabled service's included), its state directories and any database dump in them, the credentials and markers of the assistant's accounts, the Postgres cluster wherever `POSTGRES_DATA_LOCATION` puts it, the generated configs and everything `install-system` put on the host. **Destructive**: what people entered in the services goes too, the Vaultwarden vault included: [back it up first](BACKUP.md#before-an-uninstall). `.env`, the media libraries (`nextcloud`, `immich`, `comics`, `manga`, `download`) and the other directories under `DATA_LOCATION` stay; the end of the run lists the libraries and any [database dump](BACKUP.md#databases) left |

### Day to day

| Command | What it does |
|---------|--------------|
| `make help` | List every command |
| `make status` | `systemctl status` of the stack unit and the Authelia log watcher |
| `make logs` | Follow the stack's logs |
| `make doctor` | Report what is outside its threshold (through `system-tools`, skipped while it is disabled), which memory ceilings bind ([Monitoring](MONITORING.md#ceilings-and-what-psi-cannot-see)), and whether each secret agrees with its consumers |
| `make services` | List the optional services, which are enabled, the RAM the containers hold and the ceilings of the selection |
| `make enable <service>` | Add it to `COMPOSE_PROFILES`, start it with its dependencies and run their hooks, then show what it costs ([details](CONFIGURATION.md#managing-the-selection)) |
| `make disable <service>` | Remove it from `COMPOSE_PROFILES`, stop it with whatever only it started (gluetun with qbittorrent), and show what that frees |
| `make config` | Interactive checklist of the optional services |
| `make people` | Apply LLDAP's groups at once, after adding, moving or removing someone: the VPN, Nextcloud's families, the assistant. Also gives the accounts created since the last run what the hooks set up for each. A timer runs it every morning ([People](PEOPLE.md)) |
| `make check-env` | Validate the required `.env` variables |
| `make recovery-kit` | Print the five values that open the off-site backup, as two sheets to store apart ([Backups](BACKUP.md#the-recovery-kit)) |
| `make api-keys` | Print the gateway base URLs and the keys that open them, for a client on another machine ([AI](AI.md#the-key-that-is-not-password)) |

### VPN and credentials

| Command | What it does |
|---------|--------------|
| `make headscale-register <key>` | Register a device to the VPN under the stack's own account, with the household's access ([VPN](TAILSCALE.md#connecting-a-device)) |
| `make headscale-reset` | Delete every VPN node, pre-auth key and IP allocation, then enrol the Pi again; every other device has to sign in again. **Destructive** |
| `make rotate-password` | Rotate the LLDAP admin password and Authelia's bind secret after a `PASSWORD` leak; `.env` is not changed ([procedure](CONFIGURATION.md#changing-passwords)) |
| `make rotate-password-full` | The same, plus every Postgres role and service that uses `PASSWORD`, and `.env` |
| `make rotate-secret TARGET=<name>` | Rotate one independent secret and propagate it to every consumer; without `TARGET`, list them ([Security](SECURITY.md#secrets)) |
| `make check-secrets` | Report which secrets have drifted from their consumers; changes nothing |

### Checks

| Command | What it does |
|---------|--------------|
| `make lint` | Every static check CI runs: shell syntax and `shellcheck -s dash`, `yamllint`, `ruff`, the docs invariants, `hadolint`, `actionlint`, `zizmor` (workflow and Dependabot security, offline) and a `gitleaks` history scan. A gate whose tool is missing is skipped; `LINT_STRICT=1` makes a skip fail. The `gitleaks` gate also fails when it scans no commit, in a shallow clone, or when git cannot read the whole history |
| `make test` | The test suites, against temporary copies and throwaway containers; changes neither the host nor the running stack |
| `make smoke` | Probe the running stack through Traefik: every router loaded, LAN admitted and outside refused, forward-auth routers redirecting to the portal without a session, TLS ciphers, Immich's share links. Attaches Traefik to a temporary network; restarts and writes nothing |
| `make authelia-check [image=<ref>]` | Contract test of who opens what: Authelia's pinned image or a candidate, and the pinned LLDAP, with the configuration and the groups the hooks make and one throwaway account per group, against every OIDC client and every gated host, of the quotas Nextcloud and Immich read ([Security](SECURITY.md#access-control-policies)), and of the [alerts](MONITORING.md#authelia-log-alerts) made from Authelia's log. Pulls the images |
| `make hub-check [image=<ref>]` | Contract test of the [hub](ARCHITECTURE.md#the-hub) against Caddy's pinned image or a candidate: what each kind of account is shown, in both languages, names escaped, the list and the template never served. Pulls the image |
| `make maigret-check [image=<ref>]` | Contract test of the scan API the assistant's maigret plugin drives, against the pinned image or a candidate ([AI](AI.md#maigret)). Pulls the image and reaches github.com |
| `make qbittorrent-check [image=<ref>]` | Contract test of `scripts/qbittorrent-pre-start.sh` and `scripts/qbittorrent-bootstrap.sh` against qBittorrent's pinned image or a candidate: the rendered config is loaded, the WebUI login, categories and ntfy notification are set, a second run changes nothing. Pulls the image |
| `make kapowarr-check [image=<ref>]` | Contract test of `scripts/kapowarr-bootstrap.sh` against Kapowarr's pinned image or a candidate, next to the pinned qBittorrent: the root folders, the settings and the qBittorrent client are read back from Kapowarr's API, a second run changes nothing. Pulls both images |
| `make yubal-check [image=<ref>]` | Contract test of the yt-dlp plugin that paces yubal's downloads, in the pinned image or a candidate: the wait before each song, the stop after three refusals in a row, the resumption. Runs without network |
| `make gluetun-check [image=<ref>]` | Contract test of the `gluetun` service and `config/gluetun/` against Gluetun's pinned image or a candidate, with an OpenVPN server and credentials made for the test: the health check follows the tunnel, traffic from its namespace and its HTTP proxy leaves by it, nothing leaves once it is cut (IPv4, IPv6, DNS), `shelfmark` reaches ports 8080 and 8888 alone, the control server gives the public IP. Pulls the image |
| `make headscale-check [image=<ref>]` | Contract test of who reaches what on the VPN: Headscale's pinned image or a candidate, and the pinned Tailscale, with the policy the hooks write, a stand-in for the Pi and the devices of two people, on networks with no way out ([VPN](TAILSCALE.md#who-reaches-what)). Pulls the images |
| `make speech-check` | Contract test of `config/piper/` and `config/parakeet/`: both images build, then Parakeet transcribes what Piper says, in WAV and Opus, on a network with no way out ([AI](AI.md#text-to-speech-piper)). A first build downloads about 840 MB of voices and weights |
| `make agentgateway-check [image=<ref>]` | Contract test of `config/agentgateway/config.yaml` against agentgateway's pinned image or a candidate, with fake providers and throwaway keys on a network with no way out, then on a database the committed version filled ([AI](AI.md#checking-a-new-version)). Pulls the image |
| `make openclaw-check [image=<ref>]` | Check the config `scripts/openclaw-pre-start.py` renders against OpenClaw's pinned image or a candidate: valid, untouched by its `doctor --fix`, a tool loop completes, every tool denied or accepted, every module the plugins import present ([AI](AI.md#isolated-rather-than-sandboxed)). Pulls the image |

## What `make update` does

`scripts/update.sh`, while the stack keeps running:

1. Fast-forward `main` to the latest release tag, then `check-env`, so a variable newly required upstream stops it before anything is applied. A checkout already past that release, after `ref=main` for instance, stays where it is; one on another branch is refused; a fork without releases follows its own `main`.
2. Pull the images the selected profiles need. Pulls that fail are retried up to six attempts over about eight minutes; an image already local at the requested tag is kept. Then rebuild the local images against their updated bases.
3. Re-apply the host files (`make install-system`) and restart the Authelia log watcher.
4. Apply with `scripts/stack-up.sh`, what `pi-pcloud.service` runs at boot: the pre-start hooks, `docker compose up -d --remove-orphans`, which recreates only the containers whose image or spec changed, a wait of up to 300 s for every container to be healthy, with a warning naming those that are not, then the bootstraps. It ends by removing the containers of the services `COMPOSE_PROFILES` [no longer selects](CONFIGURATION.md#managing-the-selection).
5. Recreate the services whose files the pull changed, since `up -d` does not compare bind-mounted contents: `scripts/changed-services.sh` maps `config/<service>/` and `scripts/<service>-*` (`<service>_*` for a Python module) to their owner, plus the containers tied to it (qBittorrent and Kapowarr with Gluetun, for instance). It waits up to 180 s for them and warns about any that are not healthy.
6. `docker image prune -f`.

**The whole stack restarts instead** when the pull changes a file no single service owns (`scripts/lib.sh`, `run-hooks.sh`, a systemd unit), or when a network or volume definition moved, which `up -d` refuses. A config edited by hand is not seen: run `make restart`.

**Output.** A run with nothing to apply prints its phases and any warning. `make update LOG_LEVEL=debug` shows everything, including how long each hook took; `LOG_LEVEL=warn` keeps only the problems; `NO_COLOR=1` drops the colours. Under systemd, `journalctl -u pi-pcloud -p warning` lists the warnings alone.

**Nothing is atomic.** A failure after step 1 leaves the checkout on the new commit, with no rollback. The failure message says how far it got and prints the commands that go back. Running `make update` again after fixing the cause resumes from the commit the failed run started from, recorded under `.git/` at every step, so the changes of the first pull are still applied. Do not go back with `make update`, which moves forward again.

## Everyday tasks

**After editing `.env`:** `make restart`.

**One service's logs:**

```bash
docker compose logs -f traefik      # or authelia, nextcloud, pihole, …
journalctl -t pi-traefik            # the same lines, kept across container recreations
```

**Add a device to the VPN:** see [VPN](TAILSCALE.md#connecting-a-device).
