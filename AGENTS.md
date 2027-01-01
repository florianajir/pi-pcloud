# Pi Pcloud

Pi Pcloud is a self-hosted personal cloud for the Raspberry Pi (arm64): Nextcloud, Immich, n8n, monitoring and more, run by Docker Compose behind Traefik and Authelia and reached remotely through Tailscale and Headscale. The repository is a public open-source distribution.

A systemd unit runs `scripts/stack-up.sh`, which wraps `docker compose up` between the pre-start and post-start hooks listed in `scripts/run-hooks.sh`; `make update` and CI run the same sequence. `make lint` and `make test` run CI's static checks and test suites without touching the running stack: run both before proposing a change. CI also validates the Compose files, checks new images for arm64, boots the stack, and runs `make openclaw-check` when OpenClaw's config or image changes.

Container logs go to journald: `docker logs` shows only the current container, `journalctl -t pi-<service>` also the ones an update replaced.

## Ground rules

- **Secrets never reach your output.** Never read, edit or print `.env`, any `*.env` file, a `secrets/` directory, `data/`, or a rendered config that holds credentials (Backrest's `config.json`, Headscale's and Headplane's `config.yaml`, the VPN profile), and never log a password, token or key. [Secrets](#secrets) describes the guard and how to work with it.
- **The repository is the desired state.** Every long-running container is a Compose service. Fix a problem in `compose.yaml`, `compose/`, `config/` or `scripts/`, never by hand in a running container: a fresh install and a `make update` must both converge to the same result.
- **Never develop in the installed checkout**, the `WorkingDirectory` of `pi-pcloud.service`: its files are mounted into running containers, and it moves only with `make update`, on `main`. Work in another clone or a worktree, on a branch from `origin/main` (the installed `main` is the last release). Compose names its project after the directory: when yours has the installed one's name, every `docker compose` command there acts on the running stack.
- **Destroy nothing outside the project.** Never run `make uninstall`, nor a destructive command on a path outside the project directory.

## Design principles

The aim: an image bump is a tag change, and a new service is its own files plus one entry in each integration it joins. When a principle would cost far more than the change itself, say so and ask instead of working around it.

### Depend only on what upstream supports

- Configure a service through its documented interfaces, in this order: environment variables, a mounted config file, its public API. Its database, private endpoints and the image's internal paths are a last resort: confine that code to the service's own bootstrap, and make a bump that moves them fail CI — the bootstrap exits non-zero when it cannot apply its settings, and a contract test against the pinned image covers what the CI boot cannot (`tests/trilium-api-contract.sh`, `tests/openclaw-config-contract.py`).
- Set only what must differ from upstream defaults. Every copied default is one more value to re-check on each bump, and it keeps upstream fixes out.
- Use images as published. A `build:`, an `entrypoint:` override or a copy of an upstream script carries a comment naming the extension point the image lacks (a `*_FILE` variable, a config mount, a hook directory).
- A workaround for an upstream bug links the upstream issue or release, so the bump that fixes it can delete it.

### Shared mechanisms, fed by data

- A service owns `config/<service>/` and `scripts/<service>-*.sh|.py`, or `scripts/<service>_*.py` for a module several scripts import, whose name takes no hyphen. The prefix is load-bearing: `scripts/changed-services.sh` maps changed files to the containers `make update` recreates, and a file matching no service recreates the whole stack (`tests/compose-test.sh` fails on it).
- A service joins an integration by adding data — a Compose label, or one entry in an existing list (hooks, OIDC clients, Postgres roles, monitor groups) — never a new branch on its name in a shared script. When a mechanism cannot express what a service needs, extend it for every service in its own commit, then use it. Four shared scripts still carry per-service code: `rotate-password.sh`, `rotate-secret.sh` and `homepage-widgets-bootstrap.sh`, where a new service follows the existing pattern, and `services.sh`, whose `sync_assistant_memory` runs the OpenClaw sync when Forgejo starts or stops. Add no fifth. The `add-service` skill lists the registration points.
- A helper moves into `scripts/lib.sh` or `scripts/pilib.py` once a second script needs it; check both before writing one. Code that serves a single service stays in that service's script, or in its module when several scripts need it (`scripts/openclaw_lib.py`): a change there recreates that service, one in `lib.sh` or `pilib.py` the whole stack.
- Declare a list or value once and derive the rest: `scripts/run-hooks.sh` is the only hook list, and `make help` is generated from the Makefile.

### Simple, convergent, loud on failure

- Use the fewest moving parts: no container just to run a script (write a hook), no abstraction with a single caller, no option nobody asked for, no configuration for a hypothetical need. Prefer a declarative Compose or config entry to a script.
- Hooks are idempotent: read the current state, compare it with the desired one by meaning (parsed and normalized, because services rewrite their own config), and write or restart only on a real difference.
- A hook exits 0 when there is nothing to do or the instance is not the stack's to configure, and non-zero when it should have configured the service and could not. CI runs post-start hooks blocking, so this is what turns a breaking bump into a red build rather than a silently unconfigured service.
- No code for older installs: the repository assumes a clean host. Leftovers of an earlier version of this repository (renamed files, stale keys, old drop-ins) are cleaned up by hand on the host concerned and reported, never migrated in code.
- A change removes what it makes obsolete (dead code, unused keys, stale test exceptions, outdated docs) in the same change.
- A convention that can be checked belongs in a test — `tests/compose-invariants.py`, `tests/stack-up-test.sh`, `tests/docs-invariants.py` — not only in this file, and a deliberate exception is listed there with its reason. A test asserts what the stack relies on, not incidental details (a status class rather than an exact code), so an upstream tidy-up is not a false alarm. When a check fails, fix the cause; never weaken the check to pass.

## Secrets

- `.claude/settings.json` denies reads of the files listed above, and the `PreToolUse` hook `.claude/hooks/no-secret-reads.sh` refuses shell commands that could print one: on the host, inside a container, or through an interpreter fed a heredoc. It also refuses `docker compose config` without `--quiet` (the render inlines every `env_file`), a `docker inspect` that prints `.Config` or the whole document, `env`/`printenv` dumps, credential-named variables, reads under a data directory, and a recursive `grep`/`rg`/`find` that does not exclude both `*.env` and `secrets/` in the same command — refused even then over the repository root or `config/`. It fails closed, and `make lint` runs its cases.
- Search with `git grep` (tracked files only) or a walk restricted to source files (`--include='*.sh'`). When the hook blocks you, do not rephrase the command to get past it: read key names only (`grep -oE '^[A-Za-z_][A-Za-z0-9_]*=' FILE`, `jq -r 'keys[]' FILE`) or ask the maintainer.
- Never dot-source `.env`: a value containing `;` or `#` runs as code. Read keys with `get_env_value` (lib.sh, pilib.py).
- A new `.env` key is only for a value the operator must supply (a host setting, a third-party credential). Services authenticate with `ADMIN_USER` and `PASSWORD`; any other secret is generated by a hook (lib.sh `ensure_env_secrets`). Never name a key `USER`: an interactive shell's `$USER` overrides `.env` in any manual `docker compose` run.
- Render templates injection-safely: substitute values with lib.sh `render_template`, or pass each one given to `sed "s|…|…|g"` through `sed_escape`, and build JSON with `jq --arg`, never `sed`.
- A credential never goes on a command line, which any local account can read: `NAME="$value" jq … $ENV.NAME` instead of `--arg`, `render_template` instead of `sed`, stdin for curl's headers and htpasswd. `tests/argv-credentials-test.py` checks all of them but curl.

## Scripts

- POSIX sh by default; Python as soon as a script parses or builds JSON, or passes about 400 lines. A `python3 -c` or heredoc block over ~10 lines inside a `.sh` means the script has already changed language: ruff cannot see that code, and a `sed` regex over JSON matches a key at any depth.
- sh: `#!/bin/sh`, run by dash, `set -eu`, no bashisms (`local` is tolerated; initialize it: `local x=""`). `make lint` runs `dash -n` and `shellcheck -s dash -x --severity=warning`; a bashism is an `SC3xxx` error. dash has no `pipefail`, so check every `$(a | b)` result (non-empty, parseable) before writing it anywhere. `rotate-password.sh` runs without `set -e` on purpose: read its header before changing that.
- Python: stdlib only, 3.11-compatible (Raspberry Pi OS bookworm's interpreter), helpers from `scripts/pilib.py` (lib.sh's counterpart), checked by ruff.
- Log with lib.sh's `log_debug`, `log`, `log_warn` and `log_error` (pilib.py's in Python): `log` for what a hook changed, `log_debug` for what it found already in place, so a start with nothing to do prints only its phases. `LOG_LEVEL` selects what is shown; `tests/stack-up-test.sh` refuses a level spelled into the message.
- `.github/claude/automation.py` decides what starts a Claude session on GitHub and what gets out of one. It lives outside `scripts/` because those sessions cannot change `.github/`, and imports nothing of the repository. Add any script that a workflow runs with a token that can write to its `PROTECTED` list, and run a Python one with `-I`, or a module added next to it runs too (`tests/claude-automation-test.py` fails otherwise).
- Hook entries in `scripts/run-hooks.sh` carry the real extension; lib.sh `run_script` picks the interpreter from it. A bootstrap whose target answers only inside a container's network namespace (Kapowarr, behind gluetun) keeps a thin `.sh` wrapper that runs its `.py` in there.
- A script mounted into a container (the Backrest hooks under `/hooks/`) cannot source lib.sh, which is not there: it stays self-contained.
- A hook that writes a host file hands it back with `fix_ownership` (lib.sh, pilib.py). Hooks run as root, and a root-owned 0600 file breaks the next non-root `make update` and cannot be read by `docker compose up` as an `env_file`. `tests/stack-up-test.sh` enforces it.

## Compose and images

- Services live in `compose/compose-<domain>.yaml`. `compose.yaml` holds only `include:`, networks, volumes and the `x-` anchors; build each service on those anchors (`*service-defaults`, `x-healthcheck-*`, `x-cpu-prio-*`, `x-oom-score-*`) instead of restating their values.
- A bind-mounted directory needs no hook: `scripts/bind-sources.py` creates each missing one, owned by the `user:` (else `PUID`/`PGID`) of the services writing into it, else by the project owner. Bind a file a hook renders with `<<: *generated-file`, so `up` refuses to start without it instead of mounting a directory. `tests/compose-invariants.py` (BIND) reports an untracked bind that looks like such a file (under `config/`, a `/run/secrets/` target, an extension); a directory that only looks like one is listed in its `BIND_DIRECTORIES` with the reason.
- Pin every image to an explicit version after checking upstream for the newest stable release (registry tag list, GitHub releases, `docker buildx imagetools inspect`): never `latest`, never a tag copied from another service, no pre-release unless the feature needed exists only there (say so). Record the version and where you verified it in the PR description.
- Pull from Docker Hub when upstream publishes the same digest there and leaves version tags alone once pushed: it is the only registry whose push dates Dependabot's cooldown reads. LinuxServer re-pushes its tags, which would restart the cooldown each time, so its images stay on `lscr.io`.
- Dependabot's patch and minor bumps merge on their own once CI passes, an image's minor bump after four days under the `cooldown` label unless its release notes cite a CVE or GHSA, so CI is the only review most bumps get. For a bump you handle: read upstream's release notes between the two versions for every setting, variable, endpoint and path the stack relies on; run the service's contract test against the new tag; keep the bump in its own PR so it reverts alone; and state whether it is one-way (a database migration means a backup first).
- `tests/compose-test.sh` checks the compose conventions (health dependencies, pinned tags, middlewares and `tls` on public routers, `extra_hosts` addresses, Postgres roles, memory limits, bind sources, backup coverage, file naming); its message names the rule that failed.

## Makefile

The Makefile is a table of short targets that call `scripts/`. A recipe may guard an argument or echo a line; a loop, a pipeline or anything that needs lib.sh goes in a script, where `make lint` can read it. Every public target carries a `## description` (`## <args> | description` when it takes arguments): `make help` and the `pi-pcloud` completion are generated from it, and `tests/cli-test.sh` fails on a target without one.

## Comments and language

- Code explains itself: explicit names, small functions, no commented-out code. A comment gives only a non-obvious why (a workaround, an upstream bug, an ordering constraint, a security implication) in one to three lines — never what the line does, its history, or a version note on a pin. Before committing, re-read the diff and cut your comments to that bar.
- Everything that lands on git or GitHub is in English: commits, PR titles and descriptions, PR and issue comments, review replies, code comments, docs and this file. Conversation with the maintainer is in French, and nothing else is.

## Documentation

- Docs change with the code, in the same change: touching `compose.yaml`, `compose/`, `Makefile`, `config/` or `scripts/` means updating the affected `docs/` pages, and the README, `docs/ARCHITECTURE.md` and `docs/SECURITY.md` tables for anything user-visible. Check every port, IP, variable, default, middleware and client list against the files; never write from memory or invent a value.
- Docs describe the stack as it is, in the present tense, for the people who install, run or audit it: its non-obvious decisions in one to three sentences, and the numbers an operator needs. Leave out generic how-tos, project history ("used to", "renamed from"), incident narratives and dates, household anecdotes and personal devices, third-party quotas and prices (link the provider instead), and how a conclusion was measured. That goes in the PR description; measurements and incidents worth keeping go in agent memory.
- Use `<HOST_NAME>`-style placeholders, never a real domain. Never name a torrent tracker, shadow library or torrent-scraper add-on in docs or code comments; only an identifier that must match an upstream definition may contain one.
- Anything new that sends user data off the Pi gets a row in the README's "What leaves your network" table. `.github/SECURITY.md` is the disclosure policy and `docs/SECURITY.md` the security design; keep them apart.
- `make lint` runs `tests/docs-invariants.py` (dead links and anchors, ISO dates in prose, named piracy sources).

## Skills

- `add-service` (`.agents/skills/add-service/SKILL.md`): vet a candidate and add it, or wire a standard integration (Traefik, Authelia OIDC, Postgres, Redis, ntfy, Uptime Kuma, Backrest, Homepage, hooks) into an existing service.
- `implement-issue` (`.agents/skills/implement-issue/SKILL.md`): take an issue to a green pull request (implementation, `/simplify`, `/code-review`, CI; auto-merge with `--merge`), then report what the deployment needs and the follow-ups worth an issue.
- `docs-audit` (`.agents/skills/docs-audit/SKILL.md`): the periodic documentation sweep.
- `dependency-upgrade` (`.agents/skills/dependency-upgrade/SKILL.md`): take a bump that did not auto-merge (a major, a digest-only bump, a red CI) through release notes, config compatibility, deprecation cleanup and deployment, and report what is new and worth taking.
