#!/usr/bin/env python3
"""What surrounds the Claude session of .github/workflows/claude.yml, and what its
security rests on: nothing here relies on what the model was told.

  guard    decides whether the event may start a session, and records the attempt
  prepare  lays out the files the session reads and the rules it runs under
  package  turns what the session left in the checkout into one checked file
  apply    checks that file again and applies it to a clean checkout
  publish  does the same, then opens the pull request or reports why there is none

Each job runs the copy of main's commit, with `python3 -I`: no module planted next
to it can be imported. Hence a single file, which needs nothing but git and gh.
"""

import base64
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
SESSIONS_PER_DAY = 6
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
PIN = re.compile(
    r"""^[+-]\s*(?:[-{]\s*)?["']?image["']?\s*:"""
    r"""|^[+-]\s*(?i:from)\s+(?!\S+\s+import\b)"""
    r"""|^[+-]\s*(?i:arg)\s+\w*VERSION"""
    r"""|^[+-]\s*[\w.-]+(?:\[[\w,-]+\])?\s*[=~<>!]=\s*\d"""
    r"""|^[+-].*["'][\w.-]+(?:\[[\w,-]+\])?\s*[=~<>!]=\s*[\d$]"""
    r"""|^[+-].*@sha256:""",
    re.MULTILINE,
)
LIMITS = {"issue": (40, 3000), "repair": (8, 300)}  # files, lines
REGULAR_FILE = {"000000", "100644", "100755"}

LOG_LINES, LOG_CHARS, TEXT_CHARS = 250, 30_000, 20_000
FAILED_JOBS = 4


class Refusal(Exception):
    """The event may not start a session, or the session's change may not leave it."""


# --- GitHub ------------------------------------------------------------------


def run(*command, text=None):
    """What <command> prints, given <text>. Not in text mode, which would rewrite a patch's line endings."""
    data = None if text is None else text.encode(errors="surrogateescape")
    done = subprocess.run(command, check=True, capture_output=True, timeout=120, input=data)
    return done.stdout.decode(errors="surrogateescape")


def gh(path, *options, body=None):
    if body is not None:
        options += ("--input", "-")
    return run("gh", "api", path, *options, text=None if body is None else json.dumps(body))


def repo():
    return f"repos/{os.environ['GITHUB_REPOSITORY']}"


def get(path):
    return json.loads(gh(f"{repo()}/{path}"))


def get_all(path, key=None):
    pages = json.loads(gh(f"{repo()}/{path}", "--paginate", "--slurp"))
    return [item for page in pages for item in (page[key] if key else page)]


def job_log(job, part="--log-failed"):
    # `gh api` refuses a log's escape sequences, unless given a flag that older versions do not know.
    return run("gh", "run", "view", "--repo", os.environ["GITHUB_REPOSITORY"], "--job", str(job), part)


def site():
    return f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"


def run_url():
    return f"{site()}/actions/runs/{os.environ['GITHUB_RUN_ID']}"


def marker(mode):
    return f"<!-- claude-automation:{mode} -->"


def journal(mode, number):
    """The comment that holds the history of <number>'s sessions, or None."""
    return next(
        (
            comment
            for comment in get_all(f"issues/{number}/comments?per_page=100")
            if comment["user"]["id"] == GITHUB_ACTIONS and comment["body"].startswith(marker(mode))
        ),
        None,
    )


def record(mode, number, line):
    """Add <line> to that comment. For a repair, its existence is what spends the attempt."""
    comment = journal(mode, number)
    if comment:
        path, body, method = f"issues/comments/{comment['id']}", f"{comment['body']}\n- {line}", "PATCH"
    else:
        path, body, method = f"issues/{number}/comments", f"{marker(mode)}\n**Claude automation**\n\n- {line}", "POST"
    gh(f"{repo()}/{path}", "--method", method, body={"body": body})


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
SECRETS = (
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL),
        "[redacted]",
    ),
    (re.compile(r"\b(?:gh[a-z]_|github_pat_|sk-|xox[a-z]-|glpat-|tskey-|AKIA|AIza)[\w-]{10,}"), "[redacted]"),
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.?[\w-]*"), "[redacted]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}"), r"\1 [redacted]"),
    (re.compile(r"(://[^\s:/@]*):[^\s/@]+@"), r"\1:[redacted]@"),
    (
        re.compile(
            r"(?i)([\w-]{0,40}(?:passw(?:or)?d|secret|token|api[_-]?key|cookie|authorization|credential)[\w-]{0,40}[\"']?\s*[:=]\s*)"
            r"(?:\"[^\"\n]+\"|'[^'\n]+'|[^\s,;]+)"
        ),
        r"\1[redacted]",
    ),
    (re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){0,4}\.[A-Za-z]{2,24}\b"), "[email]"),
)


def sanitize(text, limit=TEXT_CHARS, keep_end=False):
    """<text> without what a reader would not see, nor what looks like a secret."""
    # A margin for what the next lines remove, without reading megabytes.
    text = (text or "")[-4 * limit :] if keep_end else (text or "")[: 4 * limit]
    text = INVISIBLE.sub("", text)
    text = re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.DOTALL)
    for pattern, replacement in SECRETS:
        text = pattern.sub(replacement, text)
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


def lines_of(log):
    # <job>\t<step>\t<time> <text>
    return [re.sub(r"^(?:[^\t]*\t){0,2}\ufeff?\d{4}-\S+Z ", "", line) for line in log.split("\n")]


def failure_of(log):
    """The end of a job's log up to its last error, without the timestamps and the clean-up that follows."""
    lines = lines_of(log)
    last = max((at for at, line in enumerate(lines) if "##[error]" in line), default=len(lines) - 1)
    return sanitize("\n".join(lines[max(0, last + 1 - LOG_LINES) : last + 1]), LOG_CHARS, keep_end=True)


def unhealthy_in(log):
    """The logs of the containers that failed, from a job's whole log: ci.yml prints them in a step that succeeds."""
    lines = lines_of(log)
    start = next((at for at, line in enumerate(lines) if line.startswith("##[error]not healthy:")), len(lines))
    end = next((at for at in range(start, len(lines)) if lines[at].startswith("##[group]")), len(lines))
    return sanitize("\n".join(lines[start:end]), LOG_CHARS, keep_end=True)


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


def authorize_issue(event, context):
    """The session a maintainer asked for by hand, its task written under <context>."""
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
    (context / "task.md").write_text(
        f"# Issue #{number}: {title}\n\nPaths you may change: {' '.join(scope) or 'any but the protected ones'}\n\n"
        + "\n\n---\n\n".join(texts),
        encoding="utf-8",
    )
    return {"mode": "issue", "number": number, "scope": scope}


def authorize_repair(event, context):
    """The session a failed bump of Dependabot's calls for, what failed written under <context>."""
    failed = event["workflow_run"]
    require(failed["path"] == CI_WORKFLOW and failed["event"] == "pull_request", "not the CI run of a pull request")
    require(failed["conclusion"] == "failure", "the CI run did not fail")
    require(failed["head_repository"] and failed["head_repository"]["id"] == REPOSITORY_ID, "the run comes from a fork")
    actors = {failed["actor"]["id"], failed["triggering_actor"]["id"]}
    require(actors == {DEPENDABOT}, "Dependabot did not start the CI run")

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

    spent = journal("repair", number)
    if spent:
        if failed["head_sha"] not in spent["body"]:
            again = f"CI failed again on {failed['head_sha']} ([run]({failed['html_url']}))."
            record("repair", number, f"{again} Not tried again: it needs a human.")
        raise Refusal(f"#{number} has had its one attempt")

    jobs = get_all(f"actions/runs/{failed['id']}/jobs?per_page=100", "jobs")
    jobs = [job for job in jobs if job["conclusion"] == "failure"]
    require(jobs, "no job of that run failed")
    failures = "\n\n".join(
        f"## {sanitize(job['name'], 200)}\n\n{failure_of(job_log(job['id']))}\n\n"
        f"{unhealthy_in(job_log(job['id'], '--log'))}".strip()
        for job in jobs[:FAILED_JOBS]
    )
    (context / "failures.md").write_text(failures, encoding="utf-8")
    (context / "pull-request.md").write_text(
        f"# {sanitize(pull['title'], 200)}\n\n{sanitize(pull['body'])}", encoding="utf-8"
    )
    bump = gh(f"{repo()}/pulls/{number}", "-H", "Accept: application/vnd.github.diff")
    (context / "bump.diff").write_bytes(bump.encode(errors="surrogateescape"))
    return {
        "mode": "repair", "number": number, "scope": [], "bump": bump, "title": sanitize(pull["title"], 200),
        "head_sha": failed["head_sha"], "failed_run": failed["html_url"],
        "failed_jobs": [sanitize(job["name"], 100) for job in jobs],
    }  # fmt: skip


def authorize(event, context):
    """What the session is about; raises Refusal unless every condition is met."""
    require(
        event["repository"]["id"] == REPOSITORY_ID == int(os.environ["GITHUB_REPOSITORY_ID"]), "not this repository"
    )
    require(os.environ["GITHUB_REF"] == f"refs/heads/{BASE_BRANCH}", f"the workflow does not run from {BASE_BRANCH}")
    require(os.environ["GITHUB_RUN_ATTEMPT"] == "1", "a run is never started again")
    authorizers = {"workflow_dispatch": authorize_issue, "workflow_run": authorize_repair}
    name = os.environ["GITHUB_EVENT_NAME"]
    require(name in authorizers, "no such trigger")
    session = authorizers[name](event, context)
    check_quota()
    return session


def digest_of(session):
    return hashlib.sha256(json.dumps(session).encode()).hexdigest()


def guard(folder):
    """Write the session and its context under <folder>, once the attempt is recorded."""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    context = folder / "context"
    context.mkdir(parents=True)
    try:
        session = authorize(event, context)
    except Refusal as refusal:
        summarize(f"No session: {refusal}.")
        # Someone is waiting for the one they asked for.
        sys.exit(1 if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch" else 0)
    (folder / "session.json").write_text(json.dumps(session), encoding="utf-8")
    about = f" on {session['head_sha']} ([failed run]({session['failed_run']}))" if session["mode"] == "repair" else ""
    record(session["mode"], session["number"], f"[Session started]({run_url()}){about}.")
    summarize(f"Session started: {session['mode']} #{session['number']}.")
    output(eligible="true", mode=session["mode"], number=session["number"], session=digest_of(session))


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


def prepare(folder):
    """Set up the checkout, and the files the session reads apart from those read after it."""
    session = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    temp = Path(os.environ["RUNNER_TEMP"])
    shutil.copytree(folder / "context", temp / "context")
    apply_bump(session)
    root = Path.cwd()
    # Spares the session an edit that package would refuse.
    deny = [f"Edit(/{root}/{pattern})" for pattern in protected_from(session)]
    settings = {"permissions": {"deny": [*deny, f"Edit(/{temp}/context/**)", "Read(//proc/**)"]}}
    (temp / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    prompt = Path(__file__).with_name(f"{session['mode']}.md").read_text(encoding="utf-8")
    output(prompt=prompt.replace("__CONTEXT__", str(temp / "context")))


def package(folder):
    """Write <folder>/change.json: the session, its patch and its report."""
    session = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    # Not from the environment, which the runner prints in the public log before this check.
    messages = json.loads(Path(os.environ["EXECUTION_FILE"]).read_text(encoding="utf-8"))
    report = next(message["structured_output"] for message in reversed(messages) if message["type"] == "result")
    for path in report.pop("delete", []):
        git("rm", "--quiet", "--force", "--", path)
    git("add", "--all")
    check_change(session)
    patch = git("diff", "--cached", "--binary", "--no-renames", "HEAD")
    token = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
    told = f"{patch}{json.dumps(report)}"
    leaked = not token or "sk-ant-" in told
    forms = (token, token[::-1], token.encode().hex(), base64.b64encode(token.encode()).decode().rstrip("="))
    require(not leaked and not any(form in told for form in forms), "the change holds a credential")
    change = json.dumps({"session": session, "patch": patch, "report": report}).encode()
    (folder / "change.json").write_bytes(change)
    output(digest=hashlib.sha256(change).hexdigest(), changed=str(bool(patch)).lower())


def apply(folder):
    """Stage the change on a clean checkout, and return it. The digest tells that no job
    in between, which ran what the session wrote, replaced it; the check is made again
    because the first one shared a machine with the session."""
    change = (folder / "change.json").read_bytes()
    require(hashlib.sha256(change).hexdigest() == os.environ["DIGEST"], "the change is not the one the session left")
    change = json.loads(change)
    # Its bump is applied unchecked, and its mode and scope are what the check goes by.
    started = digest_of(change["session"]) == os.environ["SESSION_DIGEST"]
    require(started, "the session is not the one the guard job started")
    if change["patch"]:
        apply_bump(change["session"])
        apply_patch(change["patch"])
        check_change(change["session"])
    return change


# --- publish ------------------------------------------------------------------


def title_of(report, session):
    title = " ".join(sanitize(str(report.get("title") or ""), 100).split()) or f"answer #{session['number']}"
    if not re.match(r"(?:build|chore|ci|docs|feat|fix|perf|refactor|style|test)(?:\([\w ,.-]+\))?!?: \S", title):
        title = f"{'fix' if session['mode'] == 'repair' else 'feat'}: {title}"
    return inert(title)


def body_of(report, session, checks):
    if session["mode"] == "issue":
        link = f"Closes #{session['number']}"
    else:
        jobs = ", ".join(inert(job) for job in session["failed_jobs"])
        link = (
            f"Holds the bump of #{session['number']} and what it takes to pass CI, so that the two merge and revert "
            f"together. Dependabot closes its own once this one is merged.\n\n"
            f"Failed: {jobs} ([run]({session['failed_run']}))."
        )
    results = "\n".join(f"- `{name}`: {outcome}" for name, outcome in checks.items())
    return f"""{inert(report.get("summary"))}

{link}

## Tested

{results}
- Not run: the other CI jobs. They start once a maintainer selects **Approve workflows to run** below.

{inert(report.get("tests"))}

## Uncertain

{inert(report.get("uncertainty")) or "Nothing reported."}

---
Written by Claude in [this run]({run_url()}), from text that may have tried to mislead it: review it as a stranger's.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
"""


def publish(folder):
    # From the guard job's outputs: an artifact could have been replaced since.
    mode, number = os.environ["MODE"], int(os.environ["NUMBER"])
    ended = f"[session]({run_url()})"
    if os.environ["AGENT_RESULT"] != "success" or os.environ["VERIFY_RESULT"] == "cancelled":
        record(mode, number, f"The {ended} did not finish, or its change was refused. Nothing was published.")
        return
    try:
        change = apply(folder)
    except (Refusal, subprocess.CalledProcessError):
        record(mode, number, f"The change of the {ended} was refused. Nothing was published.")
        raise
    session, report = change["session"], change["report"]
    if not change["patch"]:
        record(mode, number, f"The {ended} proposes no change:\n\n{indent(inert(report.get('summary')), '  ')}")
        return
    outcomes = {"success": "passed", "failure": "**failed**"}
    checks = {
        name: outcomes.get(os.environ[key], "not run") for name, key in (("make lint", "LINT"), ("make test", "TEST"))
    }
    title, branch = title_of(report, session), f"claude/{mode}-{number}-{os.environ['GITHUB_RUN_ID']}"
    if mode == "repair":
        git("reset", "--quiet", "--soft", os.environ["GITHUB_SHA"])
    login = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")
    try:
        commit(f"{title}\n\n{inert(report.get('summary'))}\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n")
        git(*login, "push", "--quiet", f"{site()}.git", f"HEAD:refs/heads/{branch}")
        pull = json.loads(gh(f"{repo()}/pulls", body={
            "title": title, "body": body_of(report, session, checks), "head": branch, "base": BASE_BRANCH,
            "draft": set(checks.values()) != {"passed"},
        }))  # fmt: skip
    except subprocess.SubprocessError:
        record(mode, number, f"The {ended} made a change, but pushing `{branch}` or opening its pull request failed.")
        raise
    record(mode, number, f"The {ended} opened #{pull['number']}.")
    summarize(f"Opened {pull['html_url']}")


def main():
    commands = {"guard": guard, "prepare": prepare, "package": package, "apply": apply, "publish": publish}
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
