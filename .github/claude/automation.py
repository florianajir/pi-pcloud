#!/usr/bin/env python3
"""What surrounds the Claude session of .github/workflows/claude.yml, and what its
security rests on: nothing here relies on what the model was told.

  guard    decides whether the event may start a session, and records the attempt
  prepare  lays out what the session reads, upstream's source included, and its rules
  package  turns what the session left in the checkout into one checked file
  apply    checks that file again and applies it to a clean checkout
  review   does the same, then lays out what a second session reads to judge a repair
  verdict  hands over what that one decided
  publish  does the same, then opens the pull request or reports why there is none

Each job runs the copy of main's commit, with `python3 -I`: no module planted next
to it can be imported. Hence a single file, which needs nothing but git, gh and docker.
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from textwrap import indent
from urllib.parse import quote

# Numeric ids: a login can be renamed, then taken by someone else.
REPOSITORY_ID = 998582135
MAINTAINERS = {3715903}  # florianajir
DEPENDABOT = 49699333
GITHUB_WEB_FLOW = 19864447  # commits what Dependabot authors, and signs it
GITHUB_ACTIONS = 41898282

BASE_BRANCH = "main"
CI_WORKFLOW = ".github/workflows/ci.yml"
WORKFLOW = "claude.yml"
ENVIRONMENT = "claude"
SESSIONS_PER_DAY = 12
GUARD_TO_AGENT = timedelta(minutes=10)

# No session changes these: what runs with a token, what reviews the code, what
# instructs the agents. In fnmatch as in Claude Code's rules, `**` crosses directories.
PROTECTED = (
    ".github/**", ".claude/**", ".agents/**", "**/AGENTS.md", "**/CLAUDE.md", "**/.mcp.json",
    "**/CODEOWNERS", "**/.gitattributes", "**/.gitignore", "**/.gitmodules", ".gitleaks*",
    "scripts/lint.sh", "scripts/security-release.py", "scripts/sarif-merge.py", "scripts/image-staleness.py",
    "tests/claude-automation-test.py",
)  # fmt: skip
# Nor does a repair change what told that the bump was broken.
PROTECTED_FROM_REPAIRS = (
    "tests/**", "compose.test.yaml", "Makefile", "requirements-lint.txt", ".yamllint", ".hadolint.y*ml", "zizmor.y*ml",
    "**/ruff.toml", "**/.ruff.toml", "**/pyproject.toml", "**/.shellcheckrc", "**/shellcheckrc",
)  # fmt: skip
# The manifests .github/dependabot.yml covers, but for the workflows.
BUMPED_FILE = re.compile(
    r"compose/compose-[\w-]+\.yaml|config/[\w-]+/Dockerfile|(config/[\w-]+/)?requirements[\w-]*\.txt"
)
PIN = re.compile(r"^[+-]\s*(?:image:|FROM |ARG \w+_VERSION=|.*[\w\]]==[\d$]|.*@sha256:)", re.MULTILINE)
IMAGE = re.compile(r"^([+-])\s*(?:image:|FROM)\s+((?:[\w.-]+/)*[\w.-]+):([\w.-]+)(@sha256:[0-9a-f]{64})?", re.MULTILINE)
SOURCE = re.compile(r"https://(?:github\.com|codeberg\.org)/[\w.-]+/[\w.-]+")
# Left out of upstream's source: written to instruct an agent.
INSTRUCTIONS = ("CLAUDE*.md", "AGENTS*.md", ".claude/**", ".agents/**", ".mcp.json")
LIMITS = {"issue": (40, 3000), "repair": (8, 300)}  # files, lines
REGULAR_FILE = {"000000", "100644", "100755"}

TEXT_CHARS, FAILED_JOBS, BUMPED_IMAGES = 20_000, 4, 2
MARKER = "<!-- claude-automation -->"
HELD = "They start once a maintainer selects **Approve workflows to run** below."


class Refusal(Exception):
    """The event may not start a session, or the session's change may not leave it."""


# --- GitHub ------------------------------------------------------------------


def run(*command, text=None, env=None):
    """What <command> prints, given <text>. Not in text mode, which would rewrite a patch's line endings."""
    data = None if text is None else text.encode(errors="surrogateescape")
    done = subprocess.run(command, check=True, capture_output=True, timeout=120, input=data, env=env)
    return done.stdout.decode(errors="surrogateescape")


def gh(path, *options, body=None):
    if body is not None:
        options += ("--input", "-")
    text = None if body is None else json.dumps(body)
    return run("gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", *options, text=text)


def get(path):
    return json.loads(gh(path))


def get_all(path, key=None):
    pages = json.loads(gh(path, "--paginate", "--slurp"))
    return [item for page in pages for item in (page[key] if key else page)]


def job_log(job, part):
    # `gh api` refuses a log's escape sequences, unless given a flag that older versions do not know.
    return run("gh", "run", "view", "--repo", os.environ["GITHUB_REPOSITORY"], "--job", str(job), part)


def site():
    return f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"


def run_url():
    return f"{site()}/actions/runs/{os.environ['GITHUB_RUN_ID']}"


def journal(number):
    """The comment that holds the history of <number>'s sessions, or None."""
    for comment in get_all(f"issues/{number}/comments?per_page=100"):
        if comment["user"]["id"] == GITHUB_ACTIONS and comment["body"].startswith(MARKER):
            return comment


def record(number, line):
    """Add <line> to that comment. For a repair, its existence is what spends the attempt."""
    comment = journal(number)
    if comment:
        body = f"{comment['body']}\n- {line}"
        gh(f"issues/comments/{comment['id']}", "--method", "PATCH", body={"body": body})
    else:
        gh(f"issues/{number}/comments", body={"body": f"{MARKER}\n**Claude automation**\n\n- {line}"})


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
        for name, value in values.items():
            end = f"end-{os.urandom(8).hex()}"
            file.write(f"{name}<<{end}\n{value}\n{end}\n")


def summarize(text):
    print(text)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
        file.write(f"{text}\n")


# --- text from outside --------------------------------------------------------

INVISIBLE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"
    r"|[\x00-\x08\x0b-\x1f\x7f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\U000e0000-\U000e007f\ud800-\udfff]"
)
SECRETS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\b(?:gh[a-z]_|github_pat_|sk-|xox[a-z]-|glpat-|tskey-|AKIA|AIza|eyJ)[\w.-]{10,}"
    r"|(?i:(?<=password)|(?<=secret)|(?<=token)|(?<=[_-]key)|(?<=apikey)|(?<=authorization))[\"']?\s*[:=]\s*"
    r"(?:(?i:bearer|basic)\s+)?(?:\"[^\"\n]+\"|'[^'\n]+'|[^\s,;]+)",
    re.DOTALL,
)


def sanitize(text, limit=TEXT_CHARS, keep_end=False):
    """<text> without what a reader would not see, nor what looks like a secret."""
    # A margin for what the next lines remove, without reading megabytes.
    text = (text or "")[-4 * limit :] if keep_end else (text or "")[: 4 * limit]
    text = INVISIBLE.sub("", text)
    text = re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.DOTALL)
    text = SECRETS.sub("[redacted]", text)
    if len(text) > limit:
        text = f"[truncated]\n{text[-limit:]}" if keep_end else f"{text[:limit]}\n[truncated]"
    return text


def inert(text, limit=6000):
    """The model's words, fit for GitHub: they mention nobody, close nothing, skip no CI, and hold neither
    markup nor image."""
    text = sanitize(str(text or ""), limit)
    return re.sub(
        r"[@#](?=\w)|<(?=[\w/!?])|!(?=\[)|\bgithub(?=\.com/)|\bgh(?=-\d)"
        r"|\[(?=(?:skip ci|ci skip|no ci|skip actions|actions skip)\])",
        lambda found: f"{found[0]}\u200b",
        text,
        flags=re.IGNORECASE,
    ).strip()


def failure_of(job):
    """What the log of a failed job tells: its end, up to the last error, then the logs of
    the containers that failed, which ci.yml prints in a step that succeeds."""
    prefix = re.compile(r"^(?:[^\t\n]*\t){0,2}\ufeff?\d{4}-\S+Z ", re.MULTILINE)  # <job>\t<step>\t<time>
    failed, whole = (prefix.sub("", job_log(job["id"], part)) for part in ("--log-failed", "--log"))
    end = re.match(r".*##\[error\][^\n]*", failed, re.DOTALL)
    containers = re.search(r"^##\[error\]not healthy:.*?(?=^##\[group\]|\Z)", whole, re.DOTALL | re.MULTILINE)
    parts = [end[0] if end else failed, containers[0] if containers else ""]
    return "\n\n".join(
        [f"## {sanitize(job['name'], 200)}", *(sanitize(part, 2 * TEXT_CHARS, keep_end=True) for part in parts)]
    ).strip()


# --- guard --------------------------------------------------------------------


def require(condition, reason):
    if not condition:
        raise Refusal(reason)


def check_quota():
    now = datetime.now(UTC)
    # Every job that receives the Claude token enters the environment, which GitHub
    # records as a deployment.
    spent = [
        deployment
        for deployment in get(f"deployments?environment={ENVIRONMENT}&per_page=100")
        if datetime.fromisoformat(deployment["created_at"]) > now - timedelta(days=1)
    ]
    # A run that came just before may have passed this check and not be there yet.
    # Counting one twice refuses a session too many, never the reverse.
    lately = f"{now - GUARD_TO_AGENT:%Y-%m-%dT%H:%M:%SZ}"
    runs = get_all(f"actions/workflows/{WORKFLOW}/runs?created=%3E%3D{lately}&per_page=100", "workflow_runs")
    ahead = [run for run in runs if run["status"] != "completed" and run["id"] < int(os.environ["GITHUB_RUN_ID"])]
    sessions = len(spent) + len(ahead)
    require(sessions < SESSIONS_PER_DAY, f"{sessions} sessions in the last 24 hours, the most allowed")


def authorize_issue(event):
    """The session a maintainer asked for by hand."""
    actors = {int(os.environ["GITHUB_ACTOR_ID"]), event["sender"]["id"]}
    require(actors <= MAINTAINERS, "only a listed maintainer may start a session")
    permission = get(f"collaborators/{quote(event['sender']['login'])}/permission")
    require(permission["permission"] in ("admin", "write"), "the maintainer no longer has write access")

    asked = event["inputs"]
    require(re.fullmatch(r"[1-9]\d{0,6}", asked["issue"] or ""), "the issue is not a number")
    number = int(asked["issue"])
    issue = get(f"issues/{number}")
    require("pull_request" not in issue, f"#{number} is a pull request")
    require(issue["state"] == "open", f"#{number} is not open")
    for pull in get_all("pulls?state=open&per_page=100"):
        ours = pull["head"]["repo"] and pull["head"]["repo"]["id"] == REPOSITORY_ID
        answers = ours and pull["head"]["ref"].startswith(f"claude/issue-{number}-")
        require(not answers, f"#{pull['number']} already answers #{number}")

    # The repository is public: what others wrote is left out, and the maintainer
    # states in a comment what to do on an issue that is not theirs.
    texts = [issue, *get_all(f"issues/{number}/comments?per_page=100")]
    texts = [sanitize(text["body"]).strip() for text in texts if text["user"]["id"] in MAINTAINERS]
    texts = [text for text in texts if text]
    require(texts, f"no maintainer wrote anything on #{number}: say in a comment what to do")
    title = sanitize(issue["title"], 200) if issue["user"]["id"] in MAINTAINERS else "(written by someone else)"
    scope = (asked.get("paths") or "").split()
    paths = " ".join(scope) or "any but the protected ones"
    task = f"# Issue #{number}: {title}\n\nPaths you may change: {paths}\n\n" + "\n\n---\n\n".join(texts)
    return {"mode": "issue", "number": number, "scope": scope, "context": {"task.md": task}}


def authorize_repair(event):
    """The session a failed bump of Dependabot's calls for."""
    failed = event["workflow_run"]
    require(failed["path"] == CI_WORKFLOW and failed["event"] == "pull_request", "not the CI run of a pull request")
    require(failed["conclusion"] == "failure", "the CI run did not fail")
    require(failed["head_repository"] and failed["head_repository"]["id"] == REPOSITORY_ID, "the run comes from a fork")
    require(failed["actor"]["id"] == DEPENDABOT, "the CI run is not Dependabot's")
    # Who started it again, or Dependabot: a run started again keeps its first actor and commit.
    require(failed["triggering_actor"]["id"] in {DEPENDABOT, *MAINTAINERS}, "no maintainer started the CI run again")

    head = quote(f"{os.environ['GITHUB_REPOSITORY_OWNER']}:{failed['head_branch']}")
    pulls = get(f"pulls?state=open&head={head}")
    require(len(pulls) == 1, "the run has no open pull request of its own")
    pull = pulls[0]
    number = pull["number"]
    require(pull["user"]["id"] == DEPENDABOT, f"#{number} is not Dependabot's")
    require(pull["head"]["repo"] and pull["head"]["repo"]["id"] == REPOSITORY_ID, f"#{number} comes from a fork")
    require(pull["base"]["ref"] == BASE_BRANCH, f"#{number} does not target {BASE_BRANCH}")
    require(pull["head"]["sha"] == failed["head_sha"], f"#{number} has moved since that run")
    commits = get_all(f"pulls/{number}/commits?per_page=100")
    for commit in commits:
        people = ((commit["author"] or {}).get("id"), (commit["committer"] or {}).get("id"))
        signed = commit["commit"]["verification"]["verified"]
        require(
            signed
            and people == (DEPENDABOT, GITHUB_WEB_FLOW)
            and "updated-dependencies:" in commit["commit"]["message"],
            f"#{number} holds a commit that Dependabot did not sign",
        )
    require(commits and commits[-1]["sha"] == failed["head_sha"], f"#{number} has moved since that run")
    files = [file["filename"] for file in get_all(f"pulls/{number}/files?per_page=100")]
    require(files and all(BUMPED_FILE.fullmatch(file) for file in files), f"#{number} changes more than versions")

    spent = journal(number)
    if spent:
        if failed["head_sha"] not in spent["body"]:
            again = f"CI failed again on {failed['head_sha']} ([run]({failed['html_url']}))."
            record(number, f"{again} Not tried again: it needs a human.")
        raise Refusal(f"#{number} has had its one attempt")

    jobs = get_all(f"actions/runs/{failed['id']}/jobs?per_page=100", "jobs")
    jobs = [job for job in jobs if job["conclusion"] == "failure"]
    require(jobs, "no job of that run failed")
    title = sanitize(pull["title"], 200)
    bump = gh(f"pulls/{number}", "-H", "Accept: application/vnd.github.diff")
    context = {
        "failures.md": "\n\n".join(map(failure_of, jobs[:FAILED_JOBS])),
        "pull-request.md": f"# {title}\n\n{sanitize(pull['body'])}",
        "bump.diff": bump,
    }
    return {
        "mode": "repair", "number": number, "scope": [], "context": context, "bump": bump, "title": title,
        "head_sha": failed["head_sha"], "failed_run": failed["html_url"],
    }  # fmt: skip


def authorize(event):
    """What the session is about; raises Refusal unless every condition is met."""
    require(
        event["repository"]["id"] == REPOSITORY_ID == int(os.environ["GITHUB_REPOSITORY_ID"]), "not this repository"
    )
    require(os.environ["GITHUB_REF"] == f"refs/heads/{BASE_BRANCH}", f"the workflow does not run from {BASE_BRANCH}")
    require(os.environ["GITHUB_RUN_ATTEMPT"] == "1", "a run is never started again")
    authorizers = {"workflow_dispatch": authorize_issue, "workflow_run": authorize_repair}
    name = os.environ["GITHUB_EVENT_NAME"]
    require(name in authorizers, "no such trigger")
    session = authorizers[name](event)
    check_quota()
    return session


def digest(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def guard(folder):
    """Write the session under <folder>, once the attempt is recorded."""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    folder.mkdir(parents=True)
    try:
        session = authorize(event)
    except Refusal as refusal:
        summarize(f"No session: {refusal}.")
        # Someone is waiting for the one they asked for.
        sys.exit(1 if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch" else 0)
    (folder / "session.json").write_text(json.dumps(session), encoding="utf-8")
    about = f" on {session['head_sha']} ([failed run]({session['failed_run']}))" if session["mode"] == "repair" else ""
    record(session["number"], f"[Session started]({run_url()}){about}.")
    summarize(f"Session started: {session['mode']} #{session['number']}.")
    output(eligible="true", mode=session["mode"], number=session["number"], session=digest(session))


# --- the change ---------------------------------------------------------------


def git(*arguments, text=None):
    return run("git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", *arguments, text=text)


def commit(message):
    bot = f"{GITHUB_ACTIONS}+github-actions[bot]@users.noreply.github.com"
    git("-c", "user.name=github-actions[bot]", "-c", f"user.email={bot}", "commit", "--quiet", "--file=-", text=message)


def protected_from(session):
    return PROTECTED + (PROTECTED_FROM_REPAIRS if session["mode"] == "repair" else ())


def matches(path, patterns):
    """Whether one of <patterns> names <path>, a directory above it, or its name in any directory."""
    return any(
        fnmatchcase(path, pattern)
        or fnmatchcase(path, pattern.removeprefix("**/"))
        or path.startswith(f"{pattern.rstrip('/')}/")
        for pattern in patterns
    )


def check_change(session):
    """Raise Refusal unless what is staged is a change that <session> may make."""
    raw = git("diff", "--cached", "--raw", "-z", "--no-renames", "HEAD").split("\0")[:-1]
    for entry, path in zip(raw[::2], raw[1::2], strict=True):
        require(set(entry.lstrip(":").split()[:2]) <= REGULAR_FILE, f"{path} is not a regular file")
        require(not matches(path, protected_from(session)), f"{path} is protected")
        require(not session["scope"] or matches(path, session["scope"]), f"{path} is out of the paths allowed")
    most_files, most_lines = LIMITS[session["mode"]]
    stat = git("diff", "--cached", "--numstat", "--no-renames", "HEAD").splitlines()
    counts = [count for line in stat for count in line.split("\t")[:2]]
    require("-" not in counts, "a binary file changed")
    lines = sum(map(int, counts))
    require(len(stat) <= most_files and lines <= most_lines, f"{len(stat)} files and {lines} lines are too many")
    if session["mode"] == "repair":
        diff = git("diff", "--cached", "--unified=0", "--no-renames", "HEAD")
        require(not PIN.search(diff), "a repair changes a version")


def apply_patch(patch):
    git("apply", "--index", "--whitespace=nowarn", "-", text=patch)


def apply_bump(session):
    if session["mode"] == "repair":
        apply_patch(session["bump"])
        commit(session["title"])


# --- upstream's source ----------------------------------------------------------


def source_of(image, tag):
    """The repository <image> says it was built from, and the refs that may name its version there."""
    platforms = json.loads(run("docker", "buildx", "imagetools", "inspect", image, "--format", "{{json .Image}}"))
    built = platforms if "config" in platforms else platforms["linux/arm64"]
    labels = built["config"].get("Labels") or {}
    source = SOURCE.match(labels.get("org.opencontainers.image.source") or "")
    require(source, "the image does not name its source")
    revision = labels.get("org.opencontainers.image.revision") or ""
    if re.fullmatch(r"[0-9a-f]{40}", revision):
        return source[0], [revision]
    return source[0], [f"refs/tags/{name}" for name in (tag, f"v{tag}")]


def fetch_source(images, folder):
    """Write under <folder> the source of both <images>, given as (image, tag), and which files differ."""
    store = folder / "git"
    # Without the machine's settings, whose LFS filter would run on what it fetches, nor any link.
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
    store.mkdir(parents=True)
    run("git", "init", "--quiet", str(store), env=env)
    left_out = [f":(exclude,glob)**/{pattern}" for pattern in INSTRUCTIONS]
    commits = []
    for side, (image, tag) in zip(("old", "new"), images, strict=True):
        source, refs = source_of(image, tag)
        for ref in refs:
            with contextlib.suppress(subprocess.CalledProcessError):
                run("git", "-C", str(store), "fetch", "--quiet", "--depth=1", "--no-tags", source, ref, env=env)
                break
        else:
            raise Refusal(f"{source} has no tag for {tag}")
        commits.append(run("git", "-C", str(store), "rev-parse", "FETCH_HEAD^{commit}", env=env).strip())
        (folder / side).mkdir()
        worktree = ("-c", "core.symlinks=false", f"--git-dir={store}/.git", f"--work-tree={folder / side}")
        run("git", *worktree, "checkout", "--quiet", "--force", commits[-1], "--", ":/", *left_out, env=env)
    changed = run("git", "-C", str(store), "diff", "--name-status", "--no-renames", *commits, env=env)
    (folder / "changed-files.txt").write_text(changed, encoding="utf-8", errors="replace")
    shutil.rmtree(store)
    return source


def fetch_upstream(bump, folder):
    """Lay out the source of the images <bump> moves. A session can do without: what is missing is told."""
    sides = {"-": {}, "+": {}}
    for side, name, tag, pinned in IMAGE.findall(bump):
        sides[side][name] = (f"{name}:{tag}{pinned}", tag)
    lines = []
    for name in sorted(sides["-"].keys() & sides["+"].keys())[:BUMPED_IMAGES]:
        images = sides["-"][name], sides["+"][name]
        place = folder / name.rpartition("/")[2]
        try:
            source = fetch_source(images, place)
            lines.append(f"- {name}: {source} at {images[0][1]} in {place}/old, at {images[1][1]} in {place}/new")
        except (Refusal, KeyError, ValueError, subprocess.SubprocessError) as error:
            shutil.rmtree(place, ignore_errors=True)
            lines.append(f"- {name}: no source ({error if isinstance(error, Refusal) else type(error).__name__})")
    folder.mkdir(exist_ok=True)
    told = "\n".join(lines) or "No image moved."
    (folder / "README.md").write_text(f"{told}\n", encoding="utf-8")
    summarize(f"Upstream's source:\n\n{told}")


def lay_out(session, files, prompt):
    """Write what Claude reads apart from the checkout, its settings, and its <prompt>."""
    temp = Path(os.environ["RUNNER_TEMP"])
    context = temp / "context"
    context.mkdir()
    for name, text in files.items():
        (context / name).write_bytes(text.encode(errors="surrogateescape"))
    if session["mode"] == "repair":
        fetch_upstream(session["bump"], context / "upstream")
    # Spares the session an edit that package would refuse.
    deny = [f"Edit(/{Path.cwd()}/{pattern})" for pattern in protected_from(session)]
    settings = {"permissions": {"deny": [*deny, f"Edit(/{context}/**)", "Read(//proc/**)"]}}
    (temp / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    text = Path(__file__).with_name(f"{prompt}.md").read_text(encoding="utf-8")
    output(prompt=text.replace("__CONTEXT__", str(context)))


def prepare(folder):
    """Set up the checkout and the files of the session that makes the change."""
    session = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    apply_bump(session)
    lay_out(session, session["context"], session["mode"])


def report_of_session():
    """The report a session ended with. Of an error, only its kind is told: the log and the comment are public."""
    # Not from the environment, which the runner prints in the public log before the check for a credential.
    messages = json.loads(Path(os.environ["EXECUTION_FILE"]).read_text(encoding="utf-8"))
    result = next((message for message in reversed(messages) if message["type"] == "result"), {})
    status = result.get("api_error_status")
    require(status not in (401, 403), f"the Claude token was refused (HTTP {status})")
    require(status != 429, "a usage limit of the Claude subscription was reached (HTTP 429)")
    require(not status, f"the Claude API failed (HTTP {status})")
    require(result.get("subtype") != "error_max_turns", "the session used all its turns")
    require(not result.get("is_error") and result.get("structured_output"), "the session ended without a report")
    return result["structured_output"]


def check_credential(told):
    token = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
    require(token and token not in told and "sk-ant-" not in told, "the session's output holds a credential")


def package(folder):
    """Write <folder>/change.json, or tell the publish job why there is none."""
    try:
        change = collect(folder)
    except Refusal as refusal:
        output(reason=refusal)
        raise
    (folder / "change.json").write_text(json.dumps(change), encoding="utf-8")
    output(digest=digest(change), changed=str(bool(change["patch"])).lower())


def collect(folder):
    """The session, its patch and its report."""
    session = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    report = report_of_session()
    for path in report.pop("delete", []):
        git("rm", "--quiet", "--force", "--", path)
    git("add", "--all")
    check_change(session)
    patch = git("diff", "--cached", "--binary", "--no-renames", "HEAD")
    check_credential(f"{patch}{json.dumps(report)}")
    return {"session": session, "patch": patch, "report": report}


def apply(folder):
    """Stage the change on a clean checkout, and return it. The digest tells that no job
    in between, which ran what the session wrote, replaced it; the check is made again
    because the first one shared a machine with the session."""
    change = json.loads((folder / "change.json").read_text(encoding="utf-8"))
    require(digest(change) == os.environ["DIGEST"], "the change is not the one the session left")
    # Its bump is applied unchecked, and its mode and scope are what the check goes by.
    started = digest(change["session"]) == os.environ["SESSION_DIGEST"]
    require(started, "the session is not the one the guard job started")
    if change["patch"]:
        apply_bump(change["session"])
        apply_patch(change["patch"])
        check_change(change["session"])
    return change


def review(folder):
    """Set up the checkout and the files of the session that judges a repair, without the first one's explanations."""
    change = apply(folder)
    session = change["session"]
    lay_out(session, {**session["context"], "repair.diff": change["patch"]}, "review")


def verdict(folder):
    report = report_of_session()
    check_credential(json.dumps(report))
    output(approved=str(report["approved"] is True).lower(), review=inert(report["review"], 700))


# --- publish ------------------------------------------------------------------


def review_of(mode):
    """What the pull request tells of the second session's review, and whether it approves the change."""
    if mode != "repair":
        return "", True
    approved = os.environ["REVIEW_RESULT"] == "success" and os.environ["APPROVED"] == "true"
    told = os.environ["REVIEW"] or "There was none: the tests failed, or the session did not finish."
    return f"## Review by a second session\n\n**{'Approved' if approved else 'Not approved'}.** {told}\n", approved


def start_ci(branch):
    """Start CI on <branch>, and tell whether it did: GitHub holds the run that the pull request itself starts."""
    try:
        gh(f"actions/workflows/{Path(CI_WORKFLOW).name}/dispatches", body={"ref": branch})
    except subprocess.SubprocessError:
        return False
    return True


def body_of(report, session, results, review):
    link = f"Closes #{session['number']}"
    if session["mode"] == "repair":
        link = (
            f"Holds the bump of #{session['number']} and its repair, to merge and revert together: Dependabot then "
            f"closes its own pull request. CI failed in [this run]({session['failed_run']})."
        )
    words = {name: inert(report.get(name)) or "Nothing reported." for name in ("summary", "tests", "uncertainty")}
    template = Path(__file__).with_name("pull-request.md").read_text(encoding="utf-8")
    return template.format(link=link, run=f"[this run]({run_url()})", review=review, **words, **results)


def publish(folder):
    # From the guard job's outputs: an artifact could have been replaced since.
    mode, number = os.environ["MODE"], int(os.environ["NUMBER"])
    ended = f"[session]({run_url()})"
    cancelled = "cancelled" in (os.environ["VERIFY_RESULT"], os.environ["REVIEW_RESULT"])
    if os.environ["AGENT_RESULT"] != "success" or cancelled:
        # It may name a file, and the session chose that name.
        reason = inert(" ".join(os.environ["REASON"].split()), 300) or "it did not finish"
        record(number, f"Nothing was published from the {ended}: {reason}.")
        return
    try:
        change = apply(folder)
    except (Refusal, subprocess.CalledProcessError):
        record(number, f"The change of the {ended} was refused. Nothing was published.")
        raise
    session, report = change["session"], change["report"]
    if not change["patch"]:
        record(number, f"The {ended} proposes no change:\n\n{indent(inert(report.get('summary')), '  ')}")
        return
    outcomes = {"success": "passed", "failure": "**failed**"}
    results = {name: outcomes.get(os.environ[name.upper()], "not run") for name in ("lint", "test")}
    title = inert(" ".join(str(report.get("title") or "").split()), 100) or f"Answer #{number}"
    branch = f"claude/{mode}-{number}-{os.environ['GITHUB_RUN_ID']}"
    if mode == "repair":
        git("reset", "--quiet", "--soft", os.environ["GITHUB_SHA"])
    login = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")
    try:
        commit(f"{title}\n\n{inert(report.get('summary'))}\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n")
        git(*login, "push", "--quiet", f"{site()}.git", f"HEAD:refs/heads/{branch}")
        told, approved = review_of(mode)
        draft = set(results.values()) != {"passed"} or not approved
        results["ci"] = HELD if draft or not start_ci(branch) else "They run on this branch."
        body = {"title": title, "body": body_of(report, session, results, told), "head": branch, "base": BASE_BRANCH}
        pull = json.loads(gh("pulls", body={**body, "draft": draft}))
    except subprocess.SubprocessError:
        record(number, f"The {ended} made a change, but pushing `{branch}` or opening its pull request failed.")
        raise
    judged = f", which a second session {'approved' if approved else 'did not approve'}" if mode == "repair" else ""
    record(number, f"The {ended} opened #{pull['number']}{judged}.")
    summarize(f"Opened {pull['html_url']}")


def main():
    commands = {
        "guard": guard, "prepare": prepare, "package": package, "apply": apply, "review": review,
        "verdict": verdict, "publish": publish,
    }  # fmt: skip
    if len(sys.argv) != 3 or sys.argv[1] not in commands:
        sys.exit(f"usage: automation.py {'|'.join(commands)} <folder>")
    try:
        commands[sys.argv[1]](Path(sys.argv[2]))
    except Refusal as refusal:
        sys.exit(f"Refused: {refusal}.")
    except subprocess.CalledProcessError as error:
        sys.exit(f"{' '.join(error.cmd[:3])} failed: {sanitize(error.stderr.decode(errors='replace'), 2000)}")


if __name__ == "__main__":
    main()
