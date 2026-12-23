---
name: dependency-upgrade
description: Take a dependency bump that did not merge on its own — a Dependabot major, a digest-only bump, a grouped bump, or one whose CI went red — through release-note review, config compatibility, deprecation cleanup, merge and deployment, and report the useful new features and the follow-ups. Use whenever a Dependabot PR is still open after CI, when the maintainer names a bump PR or asks to upgrade a service to a new major, or asks whether a new version of a stack service is safe to take.
---

# Upgrading a dependency Dependabot could not merge alone

Patch and minor bumps merge once CI is green, and CI only proves the container
starts and answers its health check. The bumps that land here are the ones where
that is not enough: a major, an image whose minors change behaviour no check
sees, a service CI never starts, a migration that cannot be undone. The
questions CI cannot answer are yours: does every setting, path and endpoint the
stack relies on still mean the same thing, what did upstream deprecate that we
still use, and what does the new version offer that is worth taking.

The outcome is one PR (the bump plus whatever it requires), deployed after the
maintainer's go, and a short report in French with what to know and what to do
next. Work through the steps in order: each one feeds the next, and the report
is only as good as the inventory in step 2.

## 1. Triage the PR

```sh
gh pr view <N> --json title,body,files,headRefName,statusCheckRollup
gh pr diff <N>
```

Name the image(s), the current and target versions, and why the PR stayed
manual — the reason sets where to look first. The PR carries no label for it:
`gh pr view <N> --json autoMergeRequest` is `null` when auto-merge was not
enabled, and Dependabot's `update-type` is printed only in the log of the
"Enable auto-merge" job (`gh run view <run-id> --log | grep update-type`),
which is green even when it skipped the merge.

| Why it stayed open | Start with |
|---|---|
| Major (`semver-major`) | the upgrade guide and every breaking-change section |
| Digest-only, on a tag with a `v` or a suffix (empty `update-type`) | what was rebuilt: base image, bundled tools; usually the shortest path |
| CI red | the failing job: `gh run view <run-id> --log-failed` |
| Grouped with a major | each member separately |

Then check three things before reading any changelog:

- **The target itself.** Look up the newest stable release upstream. If a
  `x.0.1` already fixes regressions of the `x.0.0` Dependabot proposes, take it;
  if the major is days old, list the issues opened since its release
  (`gh issue list -R <owner>/<repo> --state all --search "created:>=<release date>"`)
  for regressions that would hit us. A newer Dependabot PR for the same image
  supersedes this one. Release tags and image tags may differ (`v3.0.0` on
  GitHub, `3.0.0` on the registry).
- **Siblings.** Dependabot groups only what `.github/dependabot.yml` lists
  (Immich, n8n), and `SIBLINGS` in `tests/compose-invariants.py` fails CI when
  it bumps one half alone: the log of its update job says why the other was not
  offered. Any other server/worker pair, a client image, a database extension or a
  plugin that must carry the same version has to move in the same PR, or the
  skew shows as a runtime API mismatch CI does not see.
- **arm64.** `docker buildx imagetools inspect <image>:<tag>` must list
  `linux/arm64`; CI's Image Architectures job checks the same, but a sibling you
  add by hand is not in Dependabot's diff yet.

## 2. Inventory what the stack relies on

Do this before reading the release notes. Notes are written for every user of
the project; read against a list of what this stack actually uses, forty bullets
become three that matter, and the list is what proves nothing was skipped. It
also goes into the PR description.

Search with `git grep` (tracked files only; a recursive grep walks into `.env`
and `secrets/`, and the guard refuses it):

- **The compose stanza** in `compose/compose-*.yaml`: `environment:` keys,
  `command`/`entrypoint`, mounted paths and their container targets, `user:`,
  the health check (does the image still ship the tool it calls?), Traefik
  labels (port, path prefixes, which routes are public), `depends_on`, and
  `mem_limit` with the figure its comment cites — a major that embeds a new
  runtime moves it.
- **`config/<service>/`**: templates, mounted config files, a Dockerfile built
  on the image.
- **`scripts/<service>-*`**: every endpoint, table, CLI command and internal
  path a bootstrap touches. Database writes, private endpoints and image paths
  are the last-resort surfaces AGENTS.md describes, and the first to break.
- **Consumers elsewhere**:
  `git grep -n '<service>' -- compose scripts config tests docs README.md .github`
  — Backrest mounts, Authelia OIDC client (redirect URIs, scopes, claims, token endpoint auth
  method), Homepage widget, Uptime Kuma monitor, Prometheus scrape target,
  OpenClaw plugins, n8n workflows, routing and share-surface tests.
- **Shared infrastructure the new version may require**: Postgres major and
  extensions, Redis, an external API version.
- **Workarounds**: `git grep -n 'github.com/<owner>/<repo>'` finds the comments
  that link an upstream issue. Each fixed in the target version is code to
  delete in this PR.
- **Agent memory** about the service: earlier bumps, traps, measurements. It
  holds what the repository does not, and the bump may make some of it false.

## 3. Read every release between the two versions

- **All of them, not only the target.** Dependabot's body is truncated and
  starts wherever it starts. List the releases in the range
  (`gh release list -R <owner>/<repo> --limit 50`, then `gh release view <tag>`)
  or read `CHANGELOG.md` at the target tag. For a major, also read the upgrade
  guide, the breaking-changes announcement the notes link to, and the beta notes:
  they often detail what the final notes summarize in one line.
- **Image wrappers have two changelogs.** A linuxserver.io image changes its own
  layer (base OS, s6 services, paths, `PUID`/`PGID` handling) independently of
  the application: read both.
- **Notes are incomplete.** OpenClaw has retired config keys without a word in
  its release notes; CI was the only thing that noticed. When the service has a
  bootstrap on private surfaces, a contract test, or a config the image rewrites
  on start, check the source between the two tags. In an empty directory under
  `/tmp`:
  `git init -q && git fetch --filter=blob:none --depth=1 <repo-url> tag <A> tag <B>`,
  then `git diff --name-only <A> <B> -- <paths>` on the config schema, env
  parsing, migrations and the endpoints you inventoried, and `git diff <A> <B>
  -- <file>` to read one: it fetches only those blobs. Never `git grep` across
  a blob-less clone: it fetches every blob.
- **Compare the images.** Pull the target now (the deploy reuses it, and an
  unpulled image stalls the restart) and diff what the stack depends on:
  `docker image inspect <image>:<tag> | jq '.[0].Config | {Entrypoint, Cmd, User, ExposedPorts, Healthcheck, Volumes, WorkingDir}'`
  for both tags.
- **Look inside the image** when the metadata is identical and the question is
  about content: the health-check tool, a route, a file a bootstrap reads, idle
  memory, the effect of a setting. A throwaway container touches nothing of the
  stack: `docker run --rm --network none --tmpfs <state dirs> --entrypoint sh <image>:<tag> -c '…'`
  (drop `--network none` only to probe its HTTP port from inside). The secret
  guard also applies in there: a recursive `grep` is refused, and BusyBox's has
  no `--exclude`, so read named files or walk with
  `find <dir> ! -name '*.env' ! -path '*/secrets/*'`.

## 4. Classify what you found

Sort every item that touches the inventory, each with its source link and the
stack file it concerns:

- **Breaks us**: a removed or renamed setting, variable, endpoint, path, CLI
  flag or health-check tool we use; a new hard requirement (Postgres version,
  extension, secret). Must be fixed in this PR.
- **Deprecated, still in use**: works today, removed later. Migrate now — it is
  cheapest while the notes are open in front of you.
- **Default changed under us**: a setting we never set whose behaviour moved,
  and a setting we do set that now equals the default (drop it: AGENTS.md wants
  only what must differ from upstream).
- **Security surface**: a new public endpoint behind a Traefik router, an auth
  method switched on by default, new telemetry or another call leaving the Pi
  (a row in README's "What leaves your network" table), a changed CSP.
- **One-way**: database migrations, state schema bumps, a config the service
  rewrites in place. Decide whether the old image can still read what the new
  one leaves behind; if not, the rollback is a restore, and the deploy needs a
  backup first. `git diff --name-only <A> <B> -- '*migration*'` in the
  source clone shows whether any migration landed in the range, and the
  project's migration runner whether it reverts on a downgrade.
- **Useful new feature**: something that removes a workaround, a bootstrap
  step, a private-endpoint call, or fills a gap the stack or its docs mention.
- **Not relevant here**: everything else, left out of the report.

When something is unclear (a note that might cover a path we use), check it
against the source or the image rather than guessing; say so in the report when
you could not.

## 5. Apply

- **Branch.** If the bump needs nothing beyond the tag, there is nothing to
  push: work on the Dependabot PR as it is. If it needs adaptations to the same
  bump (config, docs, a removed workaround), push them onto Dependabot's branch
  and replace the PR body with yours (`gh pr edit <N> --body-file …`): one PR to
  merge, reverting as a unit. Dependabot stops rebasing a branch it no longer
  owns, so never ask it to recreate one afterwards. When the scope changes (a
  sibling image, another target version), branch from `main`
  (`chore/<service>-<version>`) instead and open a PR whose body starts with
  `Supersedes #<N>.`; Dependabot closes its own PR once `main` has the version.
- **Fix every "breaks us" item, migrate every deprecation, delete every
  workaround** the target version makes obsolete, and drop settings that now
  equal the default. A change removes what it makes obsolete (AGENTS.md).
- **Adopt no new feature in this PR** unless the upgrade needs it. The bump has
  to revert alone; features go in the report as follow-ups.
- Update the docs that describe the changed behaviour, and any test whose
  expectation moved for a real reason. Fix the cause of a failing check, never
  loosen the check.

## 6. Verify

- When step 5 changed more than the tag, run `/code-review high --fix <branch>`
  before pushing. Adaptations made while reading release notes are written fast
  against a moving target, and a review that does not share your reading of the
  notes catches the mistake in them. It sees only the diff: consumers the diff
  leaves untouched stay the inventory's job. Skip it on a tag-only bump: there
  is no diff of ours to review.
- `make lint` and `make test`, after the review's fixes.
- The service's contract test against the target tag, if it has one:
  `make openclaw-check image=<ref>`, `make agentgateway-check image=<ref>`,
  `make qbittorrent-check image=<ref>`, `make gluetun-check image=<ref>`,
  `make shelfmark-check image=<ref>`, `make maigret-check image=<ref>`,
  `TRILIUM_CONTRACT_IMAGE=<ref> sh tests/trilium-api-contract.sh`. Immich's
  public routes are checked against the new OpenAPI document by
  `tests/immich-share-surface.py`, which the smoke test runs.
- CI on the PR, Smoke Test Stack Startup included. Dependabot's own run is
  already evidence on the new tag: its smoke log shows every bootstrap call the
  service made (`gh run view <run-id> --log | grep '<service>'`). The line
  "CI will start these profiles" in the same log says whether the service ran
  at all: those in the `ci-excluded` profile never do, so for them the deploy is
  the first boot — say that in the report and check them first after the
  deploy. Two of them, qBittorrent and gluetun, do run in their contract test;
  gluetun's opens an OpenVPN tunnel, so a WireGuard one is first tried on the
  host. CI starts from an empty install: an upgrade over existing data is
  never tested there.
- List what neither CI nor a contract test exercises (an OIDC sign-in, a web UI
  page, a mobile client version, a scheduled job): those become post-deploy
  checks.

## 7. Merge and deploy — ask first

Merging changes `main` for every install, and `make update` restarts services
the household uses. Ask the maintainer once, with everything they need to say
yes: the verdict, whether the bump is one-way, the backup step, the expected
downtime and the rollback. Proceed only on an explicit go.

Then, in order:

1. Backup when the bump is one-way: a Postgres database with
   `docker exec pi-backrest sh /hooks/db-backup.sh <database>`; other state with
   a copy you can restore. Say where it is.
2. `gh pr merge <N> --squash`, without `--delete-branch` (it moves the live
   checkout off `main`).
3. `make update ref=main` in the installed checkout: without `ref=main` it stops
   at the latest release, which does not have the bump yet. Do not `git pull`
   before it: it compares against the current checkout to decide what to
   recreate, so a pull first leaves it with nothing to do.
4. Check: the container is healthy (`docker compose ps <service>`), the first
   start's logs hold no error and no deprecation warning
   (`docker compose logs --since 15m <service>`; `journalctl -t pi-<service>`
   still has the previous container's, to tell a new message from an old one),
   its bootstrap ran clean, migrations finished, `make smoke` passes, and the
   post-deploy checks from step 6 that you can run yourself.

If a check fails, stop, report it, and propose the rollback rather than patching
the running container: the repository is the desired state.

## 8. Report

The PR description is in English and follows #958: a Versions table (image,
from, to, where you verified the tag), Changes, Release notes checked (the
inventory items and what each became), One-way, Tests.

The report to the maintainer is in French, short, and only about this stack —
generic changelog bullets stay out:

```markdown
**<service> <from> → <to> : <déployé | prêt à merger | bloqué>**
Réversible : <oui | non — sauvegarde : <où>>

### Modifié dans la stack
- <setting/fichier> : <quoi et pourquoi, lien vers la note>

### À savoir
- <comportement ou défaut qui change pour les utilisateurs ou l'admin>
- <vérification que seul le mainteneur peut faire : appli mobile, UI, SSO>

### Nouveautés utiles
- <fonctionnalité> — <ce qu'elle apporte ici> — <coût d'adoption>

### Suites proposées
1. <action concrète, une PR ou une issue chacune>

### Vérifié / non vérifié
- <tests, contrat, smoke, logs> / <ce qui n'a pas pu l'être et pourquoi>
```

Leave a section out when it is empty rather than filling it. Finally, update
agent memory: correct or retire the notes the bump made false, and save what
the next bump of this service will need and the repository does not record — an
undocumented break, a schema version and whether the previous image reads it, a
verification recipe.

## Other ecosystems

- **Dockerfile base images** (`config/*/Dockerfile`): the inventory is the
  Dockerfile itself — package names, interpreter version, paths it copies to.
  The rest of the steps apply unchanged.
- **GitHub Actions majors**: read the release notes for removed inputs and
  outputs and the runtime change (Node version); `make lint` checks the
  workflows. Nothing to deploy.
- **pip** (linters and test tooling): `make lint` and `make test` are the whole
  verification. Nothing to deploy.
