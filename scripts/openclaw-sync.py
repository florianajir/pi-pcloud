#!/usr/bin/env python3
"""The assistant's Forgejo side: its account and two repositories there, kept
in step with its volume.

The memory itself always lives in OpenClaw's volume, the only place the agents
read it from; Forgejo holds a copy that follows it while Forgejo runs. Run by
openclaw-sync.timer every quarter hour, and by scripts/services.sh the moment
Forgejo is enabled or disabled - right after it starts, right before it stops -
so neither way waits for the next quarter hour. Never by the agent: the agent
has no git, no shell and no network, and the Forgejo token is mounted into
nothing but the throwaway container this starts.

First, whatever Forgejo still lacks: a local, restricted bot user, the two
repositories it pushes to and their branch protection, and the token it pushes
with. Then three passes:

- Memory: each person's workspace, and the family room agent's, is committed
  and pushed to its own branch of assistant-memory, directly - edits the owner
  makes on that branch in Forgejo are merged back, and win where both sides
  touched the same lines.
- Knowledge: the knowledge repository's main is checked out read-only beside
  the workspaces, where the agents' memory search indexes it.
- Proposals: whatever an agent wrote under knowledge-proposals/ in its
  workspace becomes one pull request per person, opened and then updated by an
  AGit push (refs/for/main), against a main nobody but the owner can push to.

Each pass also prunes the attachments OpenClaw copied into the workspaces
more than a week ago, Forgejo or not.

The git directories live outside the workspaces, so nothing an agent writes -
a hook, a config, a filter - is ever executed by this script's git, which also
runs with hooks disabled. Idempotent; a pass with nothing new pushes nothing,
and once the account and repositories exist it asks Forgejo nothing about them.

--strict, for services.sh prune, which removes Forgejo next: exit 1 unless the
pass brought back all that was edited there, within STRICT_SECONDS.
"""

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
from datetime import UTC, datetime

import pilib
from openclaw_lib import (
    FAMILY_AGENT,
    FAMILY_ROOM_FILE,
    OPENCLAW_UID,
    PEOPLE_FILE,
    assistant_data_dir,
    gateway_image_and_volume,
    hand_to_gateway,
)
from pilib import (
    die,
    docker,
    fix_ownership,
    get_env_value,
    has_secret_file,
    log,
    log_warn,
    read_stripped,
    safe_chmod,
)

CONTAINER = "pi-openclaw"
FORGEJO = "pi-forgejo"
HELPER = "pi-openclaw-sync"
BOT = "assistant"
MEMORY_REPO = "assistant-memory"
KNOWLEDGE_REPO = "knowledge"
PROVISIONING_TOKEN = "assistant-provisioning"
STATE = "/state"
GIT_DIRS = f"{STATE}/sync"
KNOWLEDGE_CLONE = f"{GIT_DIRS}/knowledge"
KNOWLEDGE_VIEW = f"{STATE}/knowledge"
PROPOSALS_DIR = "knowledge-proposals"
# Not memory, so never in a memory branch. .household/: the root-owned rules
# copy openclaw-bootstrap.py places - committed, any merge that had to rewrite
# it would fail on its permissions and stop that person's sync. media/: where
# OpenClaw copies every photo and document a person sends, which would
# otherwise be pushed to Forgejo with the notes.
MEMORY_EXCLUDES = "/.household/\n/media/\n"
# The family room's agent (scripts/openclaw-bootstrap.py), synced like a person
# once its room exists: its own branch, its own proposals.
FAMILY = {"agent": FAMILY_AGENT, "name": "Family"}
STAGED_MEDIA_DAYS = 7
# Out of the 300 s stack-up.sh gives the whole removal.
STRICT_SECONDS = 120
# Never copied into a proposal: repository machinery, not knowledge.
PROPOSAL_EXCLUDES = (".git", ".forgejo", ".gitea", ".github")
PROVENANCE_CHECK = "core/doctor/memory-provenance"
QUARANTINED_FILE = re.compile(r"/workspaces/([^/]+)/(.+)$")


def wait_for_other_passes(data_dir):
    """One pass at a time, held until this process exits. services.sh starts
    one whenever Forgejo is enabled or disabled, which can land on the timer's,
    and each pass starts its helper by removing any container of that name: a
    second pass would kill the first's mid-commit."""
    fcntl.flock(os.open(data_dir, os.O_RDONLY), fcntl.LOCK_EX)


# --- Forgejo's side ---


def forgejo_admin(*args):
    # As `git`: as root the CLI writes files under /data the server cannot read.
    return docker("exec", "-u", "git", FORGEJO, "forgejo", "admin", *args)


def forgejo_usernames(*flags):
    proc = forgejo_admin("user", "list", *flags)
    if proc.returncode != 0:
        die(f"forgejo admin user list failed: {proc.stderr.strip()}")
    # Space-padded columns here (`auth list` pads with tabs instead); a
    # username has no whitespace, so the second field is the username.
    return {line.split()[1].lower() for line in proc.stdout.splitlines()[1:] if len(line.split()) > 1}


def forgejo_owner(users):
    """Who owns the two repositories. ADMIN_USER is LLDAP's directory admin,
    which is not necessarily anyone's day-to-day account, so failing that the
    one Forgejo administrator - accounts come from LLDAP through SSO, and the
    LLDAP `admin` group is what makes one. Ambiguous with several: say so."""
    admin_user = (get_env_value("ADMIN_USER") or "").lower()
    if admin_user in users:
        return admin_user
    admins = forgejo_usernames("--admin") - {BOT}
    if len(admins) == 1:
        return admins.pop()
    if not admins:
        log("Forgejo has no administrator yet; sign in to it once, and the next pass provisions the repositories")
    else:
        log(f"Forgejo has {len(admins)} administrators and none is {admin_user}; not guessing who owns the repos")
    return ""


def forgejo_api(token, method, path, body=None):
    """One API call, as (status, parsed body); status 0 when Forgejo did not
    answer, None for an empty body."""
    status, parsed = pilib.bearer_api("http://forgejo:3000/api/v1", token, method, path, body)
    return status, parsed or None


def drop_provisioning_token(owner):
    """Forgejo has no CLI to delete a token and its API only deletes one under
    basic auth, which an SSO account does not have - so the row goes the way
    AGENTS.md allows when there is no API: through the database."""
    sql = (
        "DELETE FROM access_token WHERE name = :'token_name' "
        "AND uid = (SELECT id FROM \"user\" WHERE lower_name = lower(:'owner'));\n"
    )
    proc = pilib.postgres_sql("forgejo", sql, owner=owner, token_name=PROVISIONING_TOKEN)
    if proc.returncode != 0:
        log_warn(f"could not delete {owner}'s {PROVISIONING_TOKEN} token; revoke it in Forgejo's settings")


def provision_repositories(owner, bot):
    drop_provisioning_token(owner)
    proc = forgejo_admin(
        "user", "generate-access-token", "--username", owner, "--token-name", PROVISIONING_TOKEN,
        "--scopes", "write:repository,write:user", "--raw",
    )  # fmt: skip
    token = proc.stdout.strip()
    if proc.returncode != 0 or not token:
        die(f"could not mint a provisioning token for {owner}: {proc.stderr.strip()}")
    try:
        descriptions = {
            MEMORY_REPO: "The family assistant's memory: one branch per person, pushed by openclaw-sync",
            KNOWLEDGE_REPO: "The family's curated knowledge base: changes arrive as pull requests",
        }
        for repo, description in descriptions.items():
            if forgejo_api(token, "GET", f"/repos/{owner}/{repo}")[0] == 404:
                repository = {"name": repo, "private": True, "auto_init": True, "default_branch": "main"}
                status, _ = forgejo_api(token, "POST", "/user/repos", {**repository, "description": description})
                if status != 201:
                    die(f"creating {owner}/{repo} answered {status}")
                log(f"Created {owner}/{repo}")
            collaborator = f"/repos/{owner}/{repo}/collaborators/{bot}"
            if forgejo_api(token, "PUT", collaborator, {"permission": "write"})[0] != 204:
                die(f"adding {bot} to {owner}/{repo} failed")

        # The memory: every branch, pushed by the bot and the owner only, and
        # never rewritten - a force-push is how an agent's history would vanish.
        # The knowledge base: main takes the owner's pushes and reviewed pull
        # requests, which is all the bot can open (an AGit push to refs/for/main).
        protections = {
            MEMORY_REPO: {"rule_name": "*", "enable_push": True, "enable_push_whitelist": True,
                          "push_whitelist_usernames": [owner, bot], "enable_force_push": False},
            KNOWLEDGE_REPO: {"rule_name": "main", "enable_push": True, "enable_push_whitelist": True,
                             "push_whitelist_usernames": [owner], "enable_force_push": False,
                             "required_approvals": 1, "block_on_rejected_reviews": True},
        }  # fmt: skip
        for repo, rule in protections.items():
            status, existing = forgejo_api(token, "GET", f"/repos/{owner}/{repo}/branch_protections")
            if status != 200:
                die(f"reading {owner}/{repo}'s branch protection answered {status}")
            if any(item.get("rule_name") == rule["rule_name"] for item in existing or []):
                continue
            status, _ = forgejo_api(token, "POST", f"/repos/{owner}/{repo}/branch_protections", rule)
            if status != 201:
                die(f"protecting {owner}/{repo} answered {status}")
            log(f"Protected {owner}/{repo} ({rule['rule_name']})")
    finally:
        drop_provisioning_token(owner)


def ensure_forgejo(data_dir, token_file, host_name):
    """The repositories' owner once Forgejo has everything the passes need, or
    "" while it cannot have it yet. The owner recorded beside a token means it
    was all done, so a steady pass costs Forgejo nothing."""
    marker = data_dir / "forgejo-provisioned"
    recorded = read_stripped(marker)
    if recorded and has_secret_file(token_file):
        return recorded

    users = forgejo_usernames()
    owner = forgejo_owner(users)
    if not owner:
        return ""

    if BOT not in users:
        proc = forgejo_admin(
            "user", "create", "--username", BOT, "--email", f"{BOT}@{host_name}",
            "--random-password", "--must-change-password=false", "--restricted",
        )  # fmt: skip
        # stdout carries the generated password, which nothing needs: the bot
        # only ever authenticates with the token below.
        if proc.returncode != 0:
            die(f"could not create the Forgejo user {BOT}: {proc.stderr.strip()}")
        log(f"Created the restricted Forgejo user {BOT}")

    if recorded != owner:
        provision_repositories(owner, BOT)
        pilib.write_file_atomic(marker, owner + "\n")
        fix_ownership(marker)

    if not has_secret_file(token_file):
        # A fresh name each time: a lost file leaves its token behind, and the
        # CLI refuses a name that is already taken.
        name = f"openclaw-sync-{datetime.now(UTC):%Y%m%d%H%M%S}"
        proc = forgejo_admin(
            "user", "generate-access-token", "--username", BOT, "--token-name", name,
            "--scopes", "write:repository,write:issue", "--raw",
        )  # fmt: skip
        token = proc.stdout.strip()
        if proc.returncode != 0 or not token:
            die(f"could not mint the sync token: {proc.stderr.strip()}")
        token_file.parent.mkdir(parents=True, exist_ok=True)
        safe_chmod(0o700, token_file.parent)
        pilib.write_file_atomic(token_file, token)
        fix_ownership(token_file.parent)
        hand_to_gateway(token_file, "the sync token")
        log("Minted the Forgejo token the sync pushes with")
    return owner


# --- The passes ---


class Git:
    """git inside the helper container, with nothing a work tree can steer."""

    def __init__(self, host_name):
        self.base = [
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "safe.directory=*",
            "-c", f"user.name={BOT.capitalize()}",
            "-c", f"user.email={BOT}@{host_name}",
            # Read at use time from the mounted file, so the token is in no
            # URL, no .git/config and no argv.
            "-c", "credential.helper=",
            "-c", "credential.helper=!f() { echo username=" + BOT
            + '; printf "password=%s\\n" "$(cat /run/forgejo_token)"; }; f',
        ]  # fmt: skip

    def run(self, *args, env=None):
        cmd = ["exec", "-i"]
        for key, value in (env or {}).items():
            cmd += ["-e", f"{key}={value}"]
        return docker(*cmd, HELPER, "git", *self.base, *args)

    def ok(self, *args, env=None):
        return self.run(*args, env=env).returncode == 0


def shell(script, *args):
    return docker("exec", HELPER, "sh", "-c", script, "sh", *args)


def start_helper(image, volume, token_file):
    docker("rm", "-f", HELPER)
    proc = docker(
        "run", "-d", "--rm", "--name", HELPER, "--network", "assistant",
        "--user", f"{OPENCLAW_UID}:{OPENCLAW_UID}", "--read-only", "--tmpfs", "/tmp:mode=1777",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
        "-e", "HOME=/tmp",
        "-v", f"{volume}:{STATE}", "-v", f"{token_file}:/run/forgejo_token:ro",
        "--entrypoint", "sleep", image, "900",
    )  # fmt: skip
    if proc.returncode != 0:
        die(f"could not start the sync container: {proc.stderr.strip()}")
    # A git killed with an earlier helper, by --strict's time limit or a power
    # cut, leaves its lock, which fails every later pass. No other pass runs now.
    shell('find "$1" -path "*.git/*" -name "*.lock" -delete', GIT_DIRS)


def sync_memory(git, remote, person):
    """Whether the volume now holds all that was edited on the person's branch:
    a push goes through only once it does."""
    agent = person["agent"]
    env = {"GIT_DIR": f"{GIT_DIRS}/memory/{agent}.git", "GIT_WORK_TREE": f"{STATE}/workspaces/{agent}"}
    if shell('[ -d "$1" ]', env["GIT_WORK_TREE"]).returncode != 0:
        return True
    if shell('[ -d "$1" ]', env["GIT_DIR"]).returncode != 0:
        shell('mkdir -p "$(dirname "$1")"', env["GIT_DIR"])
        if not git.ok("init", "-q", "-b", agent, env=env):
            log_warn(f"could not initialise the memory repository of {agent}")
            return False
    exclude = shell('mkdir -p "$1/info" && printf "%s" "$2" > "$1/info/exclude"', env["GIT_DIR"], MEMORY_EXCLUDES)
    if exclude.returncode != 0:
        log_warn(f"could not write the excludes of {agent}'s memory repository; nothing was committed")
        return False
    git.run("add", "-A", env=env)
    if not git.ok("diff", "--cached", "--quiet", env=env):
        stamp = f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC"
        git.run("commit", "-q", "-m", f"memory: {person['name']}, {stamp}", env=env)

    if git.ok("fetch", "-q", remote, f"+refs/heads/{agent}:refs/remotes/origin/{agent}", env=env):
        # No local commit means an empty workspace: restore it from the branch.
        # A mixed reset would leave the files out of it, and the next pass
        # would commit and push their deletion.
        if not git.ok("rev-parse", "-q", "--verify", "HEAD", env=env):
            git.run("reset", "-q", "--hard", f"origin/{agent}", env=env)
        # Unrelated histories whenever the git directory is rebuilt beside an
        # existing branch: sync/ is excluded from Backrest, so after a restore.
        elif not git.ok("merge-base", "--is-ancestor", f"origin/{agent}", "HEAD", env=env) and not git.ok(
            "merge", "-q", "--no-edit", "--allow-unrelated-histories", "-X", "theirs", f"origin/{agent}", env=env
        ):
            git.run("merge", "--abort", env=env)
            log_warn(f"{agent}'s memory and its Forgejo branch conflict; resolve it there, nothing was pushed")
            return False
    if not git.ok("rev-parse", "-q", "--verify", "HEAD", env=env):
        # Nothing on either side, unless the branch exists (2: no such branch)
        # and the fetch or the reset above failed.
        listed = git.run("ls-remote", "--exit-code", remote, f"refs/heads/{agent}", env=env)
        if listed.returncode != 2:
            log_warn(f"could not restore {agent}'s memory from its Forgejo branch")
        return listed.returncode == 2
    push = git.run("push", "-q", remote, f"HEAD:refs/heads/{agent}", env=env)
    if push.returncode != 0:
        log_warn(f"pushing {agent}'s memory failed: {push.stderr.strip()[-300:]}")
    return push.returncode == 0


def memory_head(git, agent):
    return git.run("rev-parse", "-q", "--verify", "HEAD", env={"GIT_DIR": f"{GIT_DIRS}/memory/{agent}.git"}).stdout


def quarantined_memory():
    """{(agent, file): doctor's message} for each MEMORY.md or USER.md OpenClaw
    keeps out of automatic context because an agent wrote it after reading
    network-sourced content, or None when the check could not run."""
    try:
        proc = docker(
            "exec", CONTAINER, "openclaw", "doctor", "--lint", "--only", PROVENANCE_CHECK, "--json", timeout=120
        )  # fmt: skip
        report = json.loads(proc.stdout) if proc.returncode in (0, 1) else None
        failure = (proc.stderr or proc.stdout).strip()[-300:]
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        report, failure = None, str(exc)
    if not isinstance(report, dict):
        log_warn(f"the memory provenance check failed: {failure}")
        return None
    found = {}
    for finding in report.get("findings", []):
        match = QUARANTINED_FILE.search(finding.get("path", ""))
        if finding.get("checkId") != PROVENANCE_CHECK or not match:
            log_warn(f"memory provenance: {finding.get('message', finding)}")
            continue
        found[match.groups()] = finding.get("message", "")
    return found


def review_quarantined_memory(owner, token_file):
    """One open issue in assistant-memory per quarantined file, closed once the
    file is back in context. Editing the file on its branch is the fix
    OpenClaw documents: a write it did not track makes the file the owner's."""
    found = quarantined_memory()
    if found is None:
        return
    token = read_stripped(token_file)
    issues = f"/repos/{owner}/{MEMORY_REPO}/issues"
    status, listed = forgejo_api(token, "GET", f"{issues}?state=open&type=issues&created_by={BOT}&limit=50")
    if status == 403:
        log_warn(f"the sync token lacks write:issue: delete {token_file} and the next pass mints one that has it")
        return
    if status != 200:
        log_warn(f"listing the memory review issues answered {status}")
        return
    open_issues = {issue["title"]: issue["number"] for issue in listed or []}
    wanted = {}
    for (agent, path), message in found.items():
        wanted[f"Review {path} on {agent}: kept out of the assistant's context"] = (
            f"OpenClaw no longer puts `{path}` into {agent}'s conversations: an agent wrote it after reading "
            "web or tool results, so it is not trusted.\n\n"
            f"Read `{path}` on the `{agent}` branch, correct it, and commit any change, even a single character. "
            "The next sync brings it back into context and closes this issue; identical content does not count.\n\n"
            f"> {message}"
        )
    for title, body in wanted.items():
        if title in open_issues:
            continue
        status, issue = forgejo_api(token, "POST", issues, {"title": title, "body": body})
        if status == 201:
            log(f"Opened #{issue['number']}: {title}")
        else:
            log_warn(f"opening the issue '{title}' answered {status}")
    for title, number in open_issues.items():
        if (
            title.startswith("Review ")
            and title not in wanted
            and forgejo_api(token, "PATCH", f"{issues}/{number}", {"state": "closed"})[0] == 201
        ):
            log(f"Closed #{number}: the file is back in the assistant's context")


def sync_knowledge(git, remote):
    if shell('[ -d "$1/.git" ]', KNOWLEDGE_CLONE).returncode != 0:
        shell('mkdir -p "$1"', GIT_DIRS)
        clone = git.run("clone", "-q", remote, KNOWLEDGE_CLONE)
        if clone.returncode != 0:
            log_warn(f"cloning the knowledge base failed: {clone.stderr.strip()[-300:]}")
            return False
    if not git.ok("-C", KNOWLEDGE_CLONE, "fetch", "-q", "--prune", "origin"):
        log_warn("fetching the knowledge base failed")
        return False

    # A fresh export, swapped in whole, so the agents never index a half
    # checkout - and deleted files really disappear from their view.
    head = git.run("-C", KNOWLEDGE_CLONE, "rev-parse", "origin/main").stdout.strip()
    exported = shell('cat "$1/.exported" 2>/dev/null', KNOWLEDGE_VIEW).stdout.strip()
    if head and head != exported:
        script = """
            set -e
            rm -rf "$2.new" && mkdir -p "$2.new"
            # Through a file, not a pipe: sh has no pipefail, and a failed
            # archive would export an empty knowledge base as this commit.
            git -C "$1" -c safe.directory='*' archive -o "$1.tar" origin/main
            tar -x -C "$2.new" -f "$1.tar"
            rm -f "$1.tar"
            printf '%s\\n' "$3" > "$2.new/.exported"
            rm -rf "$2" && mv "$2.new" "$2"
        """
        proc = shell(script, KNOWLEDGE_CLONE, KNOWLEDGE_VIEW, head)
        if proc.returncode != 0:
            log_warn(f"exporting the knowledge base failed: {proc.stderr.strip()[-300:]}")
            return False
        log(f"The agents now read knowledge base {head[:10]}")
    return True


def settle_finished_proposal(owner, agent, source):
    """Empty an agent's proposals once its pull request is merged or closed.

    Left in place, a merged proposal would be compared with a main the owner
    may have edited during review, and reopened as a pull request reverting
    those edits. The number comes from the AGit push's own output.
    """
    marker = f"{GIT_DIRS}/proposal-{agent}.pr"
    number = shell('cat "$1" 2>/dev/null', marker).stdout.strip()
    if not number.isdigit():
        return
    proc = shell(
        # The header on stdin: in curl's argv the token is on the host's `ps`.
        'printf "Authorization: token %s\\n" "$(cat /run/forgejo_token)" | curl -fsS -H @- "$1"',
        f"http://forgejo:3000/api/v1/repos/{owner}/{KNOWLEDGE_REPO}/pulls/{number}",
    )
    try:
        pull = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return
    if pull.get("state") != "closed":
        return
    shell('rm -rf "$1" "$2" "$3"', source, marker, f"{GIT_DIRS}/proposal-{agent}.tree")
    log(f"{agent}'s proposal #{number} was {'merged' if pull.get('merged') else 'closed'}; emptied its folder")


def propose(git, owner, person):
    agent = person["agent"]
    source = f"{STATE}/workspaces/{agent}/{PROPOSALS_DIR}"
    settle_finished_proposal(owner, agent, source)
    # Regular files only: -type f skips symlinks, so a proposal cannot point
    # the copy at anything outside the workspace.
    script = r"""
        cd "$1" 2>/dev/null || exit 0
        find . -type f | while IFS= read -r path; do
            case "${path#./}" in .git/*|.git|.forgejo/*|.gitea/*|.github/*) continue ;; esac
            mkdir -p "$2/$(dirname "$path")" && cp -- "$path" "$2/$path"
        done
    """
    if not git.ok("-C", KNOWLEDGE_CLONE, "checkout", "-q", "-f", "-B", f"proposal-{agent}", "origin/main"):
        return
    git.run("-C", KNOWLEDGE_CLONE, "clean", "-q", "-fdx")
    shell(script, source, KNOWLEDGE_CLONE)
    git.run("-C", KNOWLEDGE_CLONE, "add", "-A")
    if git.ok("-C", KNOWLEDGE_CLONE, "diff", "--cached", "--quiet", "origin/main"):
        git.run("-C", KNOWLEDGE_CLONE, "checkout", "-q", "-f", "--detach", "origin/main")
        return
    # The same files as last pass make the same tree; pushing it again would
    # add a force-push to the pull request's timeline every quarter hour.
    tree_marker = f"{GIT_DIRS}/proposal-{agent}.tree"
    tree = git.run("-C", KNOWLEDGE_CLONE, "write-tree").stdout.strip()
    if tree and tree == shell('cat "$1" 2>/dev/null', tree_marker).stdout.strip():
        git.run("-C", KNOWLEDGE_CLONE, "checkout", "-q", "-f", "--detach", "origin/main")
        return
    title = f"Knowledge proposal from {person['name']}"
    git.run("-C", KNOWLEDGE_CLONE, "commit", "-q", "-m", title)
    # Same topic every time, so a revised proposal updates its open pull
    # request rather than opening another; force-push because each revision
    # is rebuilt on the current main.
    push = git.run(
        # Not -q: the pull request's URL arrives on the remote's own output.
        "-C", KNOWLEDGE_CLONE, "push", "origin", "HEAD:refs/for/main",
        "-o", f"topic=assistant-{agent}", "-o", f"title={title}",
        "-o", f"description=Written by {person['name']}'s assistant from its {PROPOSALS_DIR}/ folder. "
        "Merging is the only way it reaches what every agent reads.",
        "-o", "force-push=true",
    )  # fmt: skip
    if push.returncode != 0:
        log_warn(f"opening {agent}'s proposal failed: {push.stderr.strip()[-300:]}")
    else:
        shell('printf "%s\\n" "$2" > "$1"', tree_marker, tree)
        match = re.search(rf"/{KNOWLEDGE_REPO}/pulls/(\d+)", push.stderr)
        if match:
            shell('printf "%s\\n" "$2" > "$1"', f"{GIT_DIRS}/proposal-{agent}.pr", match.group(1))
        log(f"Pushed {agent}'s knowledge proposal" + (f" (#{match.group(1)})" if match else ""))
    git.run("-C", KNOWLEDGE_CLONE, "checkout", "-q", "-f", "--detach", "origin/main")


def prune_staged_media(image, volume):
    """OpenClaw copies every attachment a person sends into the receiving
    agent's workspace (media/inbound/openclaw-staged-*), and attachments.ttlHours
    prunes only its own copy outside the workspaces; the nextcloud and immich
    plugins put what they fetch in media/nextcloud/ and media/immich/. A week,
    like that setting."""
    proc = docker(
        "run", "--rm", "--network", "none", "--user", f"{OPENCLAW_UID}:{OPENCLAW_UID}", "-v", f"{volume}:{STATE}",
        "--entrypoint", "sh", image, "-c",
        f'find {STATE}/workspaces/*/media/inbound {STATE}/workspaces/*/media/nextcloud '
        f'{STATE}/workspaces/*/media/immich -mindepth 1 -maxdepth 1 '
        f'-type d -mtime +{STAGED_MEDIA_DAYS} -exec rm -rf {{}} + 2>/dev/null; true',
    )  # fmt: skip
    if proc.returncode != 0:
        log_warn(f"could not prune old attachments from the workspaces: {proc.stderr.strip()[-300:]}")


def sync():
    """One pass: whether the volume now holds all that was edited in Forgejo."""
    data_dir = assistant_data_dir()
    token_file = data_dir / "secrets" / "forgejo_token"
    if not pilib.container_is_running(CONTAINER):
        log("OpenClaw is not running; nothing to sync")
        return False
    wait_for_other_passes(data_dir)
    image, volume = gateway_image_and_volume(CONTAINER)
    prune_staged_media(image, volume)
    if not pilib.container_is_running(FORGEJO):
        log("Forgejo is not running; nothing to sync")
        return False
    # Starting - at boot, or restarted by its own OIDC bootstrap - it fails
    # every fetch and push, a warning each; the next pass finds it ready.
    if not pilib.container_is_healthy(FORGEJO):
        log("Forgejo is not healthy yet; nothing to sync")
        return False
    host_name = get_env_value("HOST_NAME") or "pi.lan"
    owner = ensure_forgejo(data_dir, token_file, host_name)
    if not owner:
        # Provisioned once, the repositories may hold edits this pass cannot reach.
        return not (data_dir / "forgejo-provisioned").exists()
    people = pilib.read_json(data_dir / PEOPLE_FILE, [])
    if (data_dir / FAMILY_ROOM_FILE).is_file():
        people.append(FAMILY)

    git = Git(host_name)
    start_helper(image, volume, token_file)
    try:
        memory_moved = False
        synced = True
        for person in people:
            before = memory_head(git, person["agent"])
            synced &= sync_memory(git, f"http://forgejo:3000/{owner}/{MEMORY_REPO}.git", person)
            memory_moved |= memory_head(git, person["agent"]) != before
        # A file's trust only changes with its content, so a pass that moved no
        # memory skips the check's eight seconds - but the first of each hour
        # runs it anyway, retrying a check or an issue call that failed.
        if memory_moved or datetime.now(UTC).minute < 15:
            review_quarantined_memory(owner, token_file)
        if sync_knowledge(git, f"http://forgejo:3000/{owner}/{KNOWLEDGE_REPO}.git"):
            for person in people:
                propose(git, owner, person)
        else:
            synced = False
        return synced
    finally:
        docker("rm", "-f", HELPER)


def main():
    if "--strict" not in sys.argv[1:]:
        sync()
        return 0
    signal.signal(signal.SIGALRM, lambda *_args: die(f"the sync took more than {STRICT_SECONDS} s"))
    signal.alarm(STRICT_SECONDS)
    return 0 if sync() else 1


if __name__ == "__main__":
    sys.exit(main())
