#!/usr/bin/env python3
"""OpenClaw's config, as scripts/openclaw-pre-start.py renders it, checked
against the image compose.yaml pins.

The gateway reads that config read-only, so the migrations `openclaw doctor
--fix` applies on an upgrade never run here, and a release's notes do not
reliably announce them. A key the schema no longer knows stops the gateway at
boot, which CI's smoke test reports only as an unhealthy container. Worse, a
setting the release now reads elsewhere can be accepted and silently ignored:
nothing refuses it, only doctor would move or drop it.

So each config is validated, then handed to the image's own doctor on a copy,
offline. It passes when it is valid and doctor would neither drop nor change
anything render_config() sets; what doctor only adds - migration markers,
plugins it enables anyway - is printed, not failed. This only reports: the
read-only config is a security boundary, and a migration can change behaviour,
so a person carries it over. And each lets nobody but its people message the
assistant, or command it in the family room.

Then one agent turn runs a tool loop against tests/openclaw-fake-upstream.mjs,
a stand-in for agentgateway's Gemini route. Gemini refuses a tool loop whose
tool-call id comes back without the thought signature agentgateway put in it,
and only config/openclaw/plugins/agentgateway keeps OpenClaw from rewriting
that id; a release that stops honouring the plugin fails here rather than in
every conversation.

The tools that turn offers the model, and every tool a gateway of this image
lists in its catalog, must each be denied in render_config() or accepted in
ACCEPTED_TOOLS. The policy is a deny list, so a tool a release adds is open to
an agent that reads untrusted text until someone decides otherwise, and bumps
merge on this check. The turn shows what the deny list really removes; the
catalog, the tools a turn outside a Matrix room is not offered.

A second turn asks for a reminder for someone outside the
family: config/openclaw/plugins/reminder-guard must refuse it, and a release
that stops calling its hook would let any reminder land in any conversation.
The guard's rules themselves - who may be reminded, and the isolated, toolless
run that names its creator - are checked against its handler. room-threads is
checked the same way: the family room lets every message in, so that plugin
alone keeps the assistant out of the family's own conversation. A third turn
calls immich_search against tests/openclaw-fake-immich.mjs: the tool sends the
photos itself, and a release that hands its reply back to the model instead
would leave the person with links and no photos. The Paperless tools run
against a stubbed fetch: who gets them, whose token they send, and that a
document's text reaches the model as untrusted content. A spoken reply is
synthesized against a stand-in for Piper, at a private address as on the `ai`
network: a release that stops honouring the base URL, refuses that address or
asks for another format would send spoken replies nowhere, or as files rather
than voice messages. And one person's `//tts on` must stay with their own
assistant, not speak every reply in the household.

The stack's own plugins (config/openclaw/plugins) also import modules from the
image by absolute path. A release that moves or renames one breaks that tool at
its first call while the gateway starts as before, so none of the checks above
sees it: each one is imported from the image too.

Touches nothing of the running stack: throwaway containers with no network -
the voice check's has an internal network of its own - and no volumes. A
candidate image can be checked before the bump is committed:
  make openclaw-check image=openclaw/openclaw:<tag>
"""

import ast
import copy
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from testlib import ensure_image, load_script, pinned_image

ROOT = Path(__file__).resolve().parent.parent
pre_start = load_script("openclaw-pre-start.py")

CONFIG_PATH = f"{pre_start.OPENCLAW_STATE_DIR}/openclaw.json"
SECRET_ENV = [pre_start.GATEWAY_PASSWORD, pre_start.MATRIX_PASSWORD, pre_start.LLM_KEY]
PLUGINS_DIR = ROOT / "config" / "openclaw" / "plugins"
# The mounts compose gives the gateway, without which the Nextcloud plugin's
# load path is reported missing.
MOUNTS = [
    (ROOT / "config" / "openclaw" / "skills", "/opt/household-skills"),
    (PLUGINS_DIR, pre_start.HOUSEHOLD_PLUGINS),
]
# Doctor tries to install the npm plugins the bootstrap provides; offline, npm
# fails at once instead of retrying DNS for minutes.
DOCTOR_ENV = ["npm_config_offline=true"]
DOCTOR_TIMEOUT = 600
FAKE_UPSTREAM = ROOT / "tests" / "openclaw-fake-upstream.mjs"
FAKE_UPSTREAM_PORT = 4000
FAKE_IMMICH = ROOT / "tests" / "openclaw-fake-immich.mjs"
FAKE_IMMICH_PORT = 4001
TOOL_LOOP_DONE = "TOOL-LOOP-OK"
TOOL_LOOP_TIMEOUT = 300
CATALOG_TIMEOUT = 240
# What an agent may be offered besides the tools of the stack's own plugins.
# Before adding a name, find out what the tool reaches: another person's agent,
# the network, the host, the config.
ACCEPTED_TOOLS = {
    *("apply_patch", "edit", "ls", "read", "write"),
    *("web_search",),
    *("memory_get", "memory_search", "intent"),
    *("session_status", "sessions", "sessions_history", "sessions_list", "sessions_search", "transcripts"),
    *("automations", "message", "ask_user"),
    *("create_goal", "get_goal", "update_goal", "progress_card"),
    *("skill_workshop", "skills_read", "skills_search"),
    *("dispatch_action", "tool_describe", "tool_search"),
}


# A reminder for a Matrix user, through Tool Search's dispatcher as the model
# reaches a deferred tool. OpenClaw saves a job only once the same turn has
# declared it with `plan`.
def reminder_for(matrix_id):
    def automations(args):
        return {"name": "dispatch_action", "arguments": {"id": "automations", "args": args}}

    job = {
        "name": "contract",
        "schedule": {"kind": "at", "in": "10m"},
        "payload": {"kind": "agentTurn", "message": "contract"},
        "delivery": {"channel": "matrix", "to": matrix_id},
    }
    return [automations({"action": "plan", "names": ["contract"]}), automations({"action": "add", "job": job})]


OUTSIDER_REMINDER = reminder_for("@mallory:chat.test.local")
REMINDER_REFUSED = "Automation refused"
# Stamped on every write, so they would show in every diff.
NOISE_PREFIXES = ("meta.lastTouchedVersion", "wizard.")
# Each module the plugins import from the image (a `*_MODULE` constant), and
# the export they call. The probe resolves them as the plugins do, through the
# image's package.
IMAGE_EXPORTS = {
    "linkedom": "DOMParser",
    "openclaw/plugin-sdk/security-runtime": "wrapExternalContent",
    "/app/dist/extensions/document-extract/document-extractor.runtime.js": "extractPdfContent",
}
IMPORT_PROBE = """
import { createRequire } from "node:module";
const openclaw = createRequire("/app/package.json");
const failures = [];
for (const [module, name] of Object.entries(JSON.parse(process.env.IMAGE_EXPORTS))) {
  try {
    const exported = (await import(openclaw.resolve(module)))[name];
    if (typeof exported !== "function") failures.push(`${module}: no function ${name}`);
  } catch (error) {
    failures.push(`${module}: ${error.code ?? error.message}`);
  }
}
console.log(JSON.stringify(failures));
"""

PEOPLE = [
    {"id": "alice", "agent": "alice", "name": "Alice", "email": "alice@example.com", "admin": True},
    {"id": "bob.k", "agent": "bob-k", "name": "Bob"},
]
# LLDAP's admin group, which need not be a subset of the people.
ADMINS = ["admin", "alice"]
# Before the first bootstrap nobody is listed and there is no family room,
# which renders a different config: both have to start.
FIXTURES = {
    "fresh install": ([], "", {}),
    "household with a family room": (PEOPLE, "!family:chat.test.local", {"admins": ADMINS}),
    "household with every optional service": (
        PEOPLE,
        "!family:chat.test.local",
        {
            "admins": ADMINS,
            "maigret": True,
            "parakeet": True,
            "piper": True,
            "system_tools": True,
            "immich": True,
            "paperless": True,
            "yuvomi": True,
            "prometheus": True,
            "nextcloud": True,
        },
    ),
}


def docker_args(env=(), entrypoint="node", mounts=MOUNTS, network="none"):
    args = ["--network", network, "--entrypoint", entrypoint]
    for name in SECRET_ENV:
        args += ["-e", f"{name}=contract-test"]
    for item in env:
        args += ["-e", item]
    for source, target in mounts:
        args += ["-v", f"{source}:{target}:ro"]
    return args


def validate(image, config):
    """The schema issues that make the gateway refuse this config.
    Warnings are not issues: the npm plugins are only installed by the
    bootstrap, so they are always reported missing here."""
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "openclaw.json"
        path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        # The container's node user is not the runner's uid.
        path.chmod(0o644)
        Path(work).chmod(0o755)
        mount = ["-v", f"{path}:{CONFIG_PATH}:ro", "-e", "OPENCLAW_CONFIG_READONLY=1"]
        result = subprocess.run(
            ["docker", "run", "--rm", *docker_args(), *mount, image, "openclaw.mjs", "config", "validate", "--json"],
            capture_output=True,
            text=True,
        )
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError:
        return [f"config validate printed no report (exit {result.returncode}): {result.stderr.strip()[-500:]}"]
    if report.get("valid"):
        return []
    return [f"{issue.get('path')}: {issue.get('message')}" for issue in report.get("issues", [])] or [
        report.get("error", {}).get("message", "invalid, with no issue listed")
    ]


def copy_out(container, path):
    """A file of the container, running or stopped, or None. Through docker cp
    rather than a bind mount, whose files would belong to the container's uid."""
    result = subprocess.run(["docker", "cp", f"{container}:{path}", "-"], capture_output=True)
    if result.returncode != 0:
        return None
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        member = archive.next()
        return archive.extractfile(member).read().decode("utf-8") if member else None


def doctor_fix(image, config):
    """The config `doctor --fix` writes back, or None when it wrote none.
    Doctor goes on to repair plugins and state for minutes once the config is
    written, so the container is removed as soon as the file settles."""
    container = f"openclaw-contract-{os.getpid()}"
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "openclaw.json"
        path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        # docker cp keeps the host's owner, and doctor, running as node, rewrites it.
        path.chmod(0o666)
        doctor = ["openclaw.mjs", "doctor", "--fix", "--non-interactive", "--no-workspace-suggestions"]
        subprocess.run(
            ["docker", "create", "--name", container, *docker_args(DOCTOR_ENV), image, *doctor],
            capture_output=True,
            check=True,
        )
        try:
            subprocess.run(["docker", "cp", str(path), f"{container}:{CONFIG_PATH}"], capture_output=True, check=True)
            subprocess.run(["docker", "start", container], capture_output=True, check=True)
            return wait_for_rewrite(container)
        finally:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)


def wait_for_rewrite(container):
    deadline = time.monotonic() + DOCTOR_TIMEOUT
    previous = None
    while time.monotonic() < deadline:
        running = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", container], capture_output=True, text=True
        ).stdout.strip()
        if copy_out(container, f"{CONFIG_PATH}.bak") is not None:
            current = copy_out(container, CONFIG_PATH)
            if current is not None and current == previous:
                return json.loads(current)
            previous = current
        elif running != "true":
            return None
        time.sleep(3)
    # Not None: "doctor changed nothing" would pass a config it never finished reading.
    raise TimeoutError(f"doctor neither wrote the config nor exited within {DOCTOR_TIMEOUT // 60} min")


def flatten(value, prefix=""):
    if isinstance(value, dict) and value:
        flat = {}
        for key, child in value.items():
            flat.update(flatten(child, f"{prefix}.{key}" if prefix else key))
        return flat
    return {prefix: value}


def compare(before, after):
    """What doctor dropped, changed and added, each as printable lines."""
    old, new = flatten(before), flatten(after)
    dropped, changed, added = [], [], []
    for path in sorted(old.keys() | new.keys()):
        if path.startswith(NOISE_PREFIXES) or old.get(path) == new.get(path):
            continue
        if path not in new:
            dropped.append(f"    - {path} = {json.dumps(old[path])}")
        elif path not in old:
            added.append(f"    + {path} = {json.dumps(new[path])}")
        else:
            changed.append(f"    ~ {path}: {json.dumps(old[path])} -> {json.dumps(new[path])}")
    return dropped, changed, added


def check(name, image, config):
    """True when the gateway takes this config as rendered."""
    issues = validate(image, config)
    try:
        migrated = doctor_fix(image, config)
    except TimeoutError as exc:
        issues.append(str(exc))
        migrated = None
    dropped, changed, added = compare(config, migrated) if migrated else ([], [], [])
    passed = not (issues or dropped or changed)
    lines = [f"{'PASS' if passed else 'FAIL'} {name}"]
    if issues:
        lines += ["  refused at boot:", *(f"    {issue}" for issue in issues)]
    if dropped or changed:
        lines += ["  `doctor --fix` would drop or change what render_config() sets:", *dropped, *changed]
    if added and not passed:
        lines += ["  and add (carry over what the lines above need, then re-run):", *added]
    elif added:
        lines.append(f"  doctor would only add {len(added)} setting(s) of its own, e.g. {added[0].strip()[2:]}")
    print("\n".join(lines), flush=True)
    if not passed:
        write_summary(image, lines)
    return passed


def check_who_is_let_in(name, config, people):
    """True when the people listed, and nobody else, may message the assistant
    and command it in the family room."""
    matrix, dm = config["channels"]["matrix"], config["channels"]["matrix"]["dm"]
    listed = pre_start.matrix_ids(people, "chat.test.local")
    routed = [binding["match"]["peer"] for binding in config.get("bindings", [])]
    let_in = {
        "in a direct chat": dm["allowFrom"],
        "as the owner of a command": [user.removeprefix("matrix:") for user in config["commands"]["ownerAllowFrom"]],
        "to an agent of their own": [peer["id"] for peer in routed if peer["kind"] == "direct"],
        **{f"in the room {room}": rules["users"] for room, rules in matrix.get("groups", {}).items()},
    }
    wrong = [f"{where}: {users}" for where, users in let_in.items() if users != listed]
    if dm["policy"] != "allowlist" or matrix["groupPolicy"] != ("allowlist" if matrix.get("groups") else "disabled"):
        wrong.append(f"by policy: {dm['policy']} for direct chats, {matrix['groupPolicy']} for rooms")
    lines = [f"{'FAIL' if wrong else 'PASS'} {name}: only its people are let in", *(f"  {line}" for line in wrong)]
    print("\n".join(lines), flush=True)
    return not wrong


def image_modules_in_plugins():
    found = set()
    for source in sorted(PLUGINS_DIR.rglob("*.js")):
        text = source.read_text(encoding="utf-8")
        found.update(re.findall(r'^const \w+_MODULE = "([^"]+)";', text, re.MULTILINE))
        found.update(re.findall(r"""["'](/app/[^"']+\.m?js)["']""", text))
    return found


def check_image_imports(image):
    """True when the image still provides what the plugins import from it."""
    named, listed = image_modules_in_plugins(), IMAGE_EXPORTS.keys()
    problems = [f"{module}: imported by a plugin, missing from IMAGE_EXPORTS" for module in sorted(named - listed)]
    problems += [f"{module}: in IMAGE_EXPORTS, imported by no plugin" for module in sorted(listed - named)]
    probe = ["--network", "none", "--entrypoint", "node", "-e", f"IMAGE_EXPORTS={json.dumps(IMAGE_EXPORTS)}"]
    result = subprocess.run(
        ["docker", "run", "--rm", *probe, image, "--input-type=module", "-e", IMPORT_PROBE],
        capture_output=True,
        text=True,
    )
    try:
        problems += json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        stderr = result.stderr.strip()[-500:]
        problems.append(f"the import probe printed no report (exit {result.returncode}): {stderr}")
    passed = not problems
    lines = [f"{'PASS' if passed else 'FAIL'} what the stack's plugins import from the image"]
    lines += [f"    {problem}" for problem in problems]
    print("\n".join(lines), flush=True)
    if not passed:
        write_summary(image, lines)
    return passed


def write_summary(image, lines):
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"### OpenClaw config contract\n\n{image}\n\n```\n" + "\n".join(lines) + "\n```\n\n")


def copy_in_as_root(container, entries):
    """Copies (source, target) pairs into a container with every file owned by
    root. Plain docker cp keeps the owner the files have on the host."""
    archive_bytes = io.BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w") as archive:
        for source, target in entries:
            archive.add(source, arcname=str(target).lstrip("/"), filter=owned_by_root)
    subprocess.run(
        ["docker", "cp", "-", f"{container}:/"], input=archive_bytes.getvalue(), capture_output=True, check=True
    )


def owned_by_root(member):
    member.uid = member.gid = 0
    member.uname = member.gname = "root"
    return member


@contextmanager
def openclaw_container(image, config, purpose, command, files=()):
    """The name of a created container, with no network, that runs a shell
    command on this config once started.

    The plugins are copied in as root's, not mounted: OpenClaw refuses a
    plugin whose files belong to neither its own uid nor root, and a CI
    runner's checkout belongs to neither."""
    container = f"openclaw-contract-{purpose}-{os.getpid()}"
    args = docker_args([*DOCTOR_ENV, "OPENCLAW_CONFIG_READONLY=1"], entrypoint="sh", mounts=())
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "openclaw.json"
        path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        path.chmod(0o644)
        subprocess.run(
            ["docker", "create", "--name", container, *args, image, "-c", command], capture_output=True, check=True
        )
        try:
            copy_in_as_root(container, [*MOUNTS, (path, CONFIG_PATH), *files])
            yield container
        finally:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)


def agent_turn(image, config, agent, calls=None, expected_result="", before="", files=()):
    """One agent turn against the stand-in for agentgateway's Gemini route, or
    None when it gave no answer in time. The stand-in, and whatever `before`
    starts from `files`, listen on the loopback of the agent's own container,
    which still has no network."""
    config = copy.deepcopy(config)
    config["models"]["providers"]["agentgateway"]["baseUrl"] = f"http://127.0.0.1:{FAKE_UPSTREAM_PORT}/assistant/v1"
    upstream = f"node /opt/fake-upstream.mjs {FAKE_UPSTREAM_PORT} {TOOL_LOOP_DONE}"
    if calls:
        upstream += f" {shlex.quote(json.dumps(calls))} {shlex.quote(expected_result)}"
    turn = f"node openclaw.mjs agent --local --agent {agent} --message hello --json --timeout {TOOL_LOOP_TIMEOUT}"
    files = [(FAKE_UPSTREAM, "/opt/fake-upstream.mjs"), *files]
    with openclaw_container(image, config, "loop", f"{before}{upstream} & {turn}", files) as container:
        try:
            return subprocess.run(
                ["docker", "start", "--attach", container],
                capture_output=True,
                text=True,
                timeout=TOOL_LOOP_TIMEOUT + 60,
            )
        except subprocess.TimeoutExpired:
            return None


def tool_loop_failure(result):
    """None when an agent turn completed its tool loop, else why it did not."""
    if result is None:
        return f"no answer within {(TOOL_LOOP_TIMEOUT + 60) // 60} min"
    if result.returncode == 0 and TOOL_LOOP_DONE in result.stdout:
        return None
    try:
        error = json.loads(result.stdout).get("error")
    except (json.JSONDecodeError, AttributeError):
        error = None
    if isinstance(error, dict) and error.get("message"):
        return error["message"]
    return f"exit {result.returncode}: {result.stderr.strip()[-500:]}"


def check_tool_loop(image, turn):
    """True when a tool loop survives the round trip through agentgateway."""
    failure = tool_loop_failure(turn)
    if failure is None:
        print("PASS tool loop through agentgateway's Gemini route", flush=True)
        return True
    lines = [
        "FAIL tool loop through agentgateway's Gemini route",
        f"  {failure}",
        "  The thought signature inside the tool-call id did not come back intact: check that",
        "  config/openclaw/plugins/agentgateway still loads and that its replay policy is honoured.",
    ]
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


def offered_tools(turn):
    """The tools a turn's first request offered the model, and why they could
    not be read."""
    line = next((line for line in (turn.stderr if turn else "").splitlines() if line.startswith("OFFERED ")), None)
    if line is None:
        return set(), ["the agent turn reached the model with no request to read its tools from"]
    offered = json.loads(line.removeprefix("OFFERED "))
    if "tool_search" in offered["direct"] and not offered["deferred"]:
        return set(), ["the prompt no longer lists the deferred tools the way openclaw-fake-upstream.mjs reads them"]
    return {*offered["direct"], *offered["deferred"]}, []


def tool_catalog(image, config, agent):
    """Every tool a gateway of this image knows, denied ones included, with
    its catalog group, and why there are none."""
    call = ["node", "openclaw.mjs", "gateway", "call", "tools.catalog", "--json"]
    call += ["--params", json.dumps({"agentId": agent})]
    deadline = time.monotonic() + CATALOG_TIMEOUT
    with openclaw_container(image, config, "gateway", "exec node openclaw.mjs gateway run") as container:
        subprocess.run(["docker", "start", container], capture_output=True, check=True)
        while True:
            answer = subprocess.run(["docker", "exec", container, *call], capture_output=True, text=True)
            if answer.returncode == 0:
                break
            if time.monotonic() > deadline:
                return {}, [f"the gateway gave no tool catalog: {answer.stderr.strip()[-500:]}"]
            time.sleep(2)
    groups = json.loads(answer.stdout).get("groups", [])
    catalog = {tool["id"]: group["id"] for group in groups for tool in group["tools"]}
    return catalog, [] if catalog else ["the gateway's tool catalog is empty"]


def check_tool_policy(image, config, agent, turn):
    """True when each tool of the image is denied or accepted, and the turn was
    offered accepted ones only."""
    accepted = set(ACCEPTED_TOOLS)
    for manifest in PLUGINS_DIR.glob("*/openclaw.plugin.json"):
        accepted.update(json.loads(manifest.read_text(encoding="utf-8")).get("contracts", {}).get("tools", []))
    deny = config["tools"]["deny"]
    offered, problems = offered_tools(turn)
    problems += [f"{tool}: offered to the model, not in ACCEPTED_TOOLS" for tool in sorted(offered - accepted)]
    catalog, unread = tool_catalog(image, config, agent)
    problems += unread
    problems += [
        f"{tool}: in the image's catalog (group {group}), neither denied nor in ACCEPTED_TOOLS"
        for tool, group in sorted(catalog.items())
        if tool not in accepted and tool not in deny and f"group:{group}" not in deny
    ]
    if not problems:
        print(f"PASS tool policy ({len(offered)} tools offered, {len(catalog)} in the catalog)", flush=True)
        return True
    lines = [
        "FAIL tool policy",
        *(f"    {problem}" for problem in problems),
        "  Deny a new tool in scripts/openclaw-pre-start.py, or accept it here once you know what it reaches.",
    ]
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


# reminder-guard's rules, run against its before_tool_call handler with the
# image's node: what each call becomes, or why it is refused.
GUARD_PROBE = """
const { default: plugin } = await import(process.env.GUARD);
let handler;
plugin.register({ pluginConfig: JSON.parse(process.env.GUARD_CONFIG), on: (_name, fn) => (handler = fn) });
const results = {};
for (const [name, { agent, params }] of Object.entries(JSON.parse(process.env.GUARD_CASES))) {
  results[name] = handler({ params }, { agentId: agent }) ?? { params };
}
console.log(JSON.stringify(results));
"""


def guard_job(delivery=None, **fields):
    job = {
        "name": "contract",
        "schedule": {"kind": "at", "at": "2030-01-01T08:00"},
        "payload": {"kind": "agentTurn", "message": "take the bins out"},
        **fields,
    }
    return {**job, "delivery": delivery} if delivery is not None else job


# name: (agent, params, check on the handler's answer)
GUARD_CASES = {
    "a family member is reminded in their DM, isolated, without tools, from its creator": (
        "alice",
        {"action": "add", "job": guard_job({"to": "user:@bob.k:chat.test.local"})},
        lambda r: (
            r.get("params", {}).get("job", {}).get("delivery", {}).get("to") == "@bob.k:chat.test.local"
            and r["params"]["job"]["sessionTarget"] == "isolated"
            and r["params"]["job"]["toolsAllow"] == []
            and "Alice asked you to remind Bob of this: take the bins out" in r["params"]["job"]["payload"]["message"]
        ),
    ),
    "a family member can be named by their first name": (
        "alice",
        {"action": "add", "job": guard_job({"to": "bob"})},
        lambda r: r["params"]["job"]["delivery"]["to"] == "@bob.k:chat.test.local",
    ),
    "a delay becomes a time from the gateway's clock": (
        "alice",
        {"action": "add", "job": guard_job(schedule={"kind": "at", "in": "10m"})},
        lambda r: (
            9 * 60
            <= (datetime.fromisoformat(r["params"]["job"]["schedule"]["at"]) - datetime.now(UTC)).total_seconds()
            <= 11 * 60
        ),
    ),
    "a time without an offset is home time": (
        "alice",
        {"action": "add", "job": guard_job(schedule={"kind": "at", "at": "2030-01-01T08:00"})},
        lambda r: r["params"]["job"]["schedule"]["at"] == "2030-01-01T07:00:00.000Z",
    ),
    "a time in a zone the person names is read in that zone": (
        "alice",
        {
            "action": "add",
            "job": guard_job(schedule={"kind": "at", "at": "2030-01-01T08:00", "tz": "America/New_York"}),
        },
        lambda r: r["params"]["job"]["schedule"] == {"kind": "at", "at": "2030-01-01T13:00:00.000Z"},
    ),
    "a cron job keeps the zone the person names": (
        "alice",
        {
            "action": "update",
            "jobId": "j",
            "job": {"schedule": {"kind": "cron", "expr": "0 7 * * *", "tz": "Asia/Tokyo"}},
        },
        lambda r: r["params"]["job"]["schedule"]["tz"] == "Asia/Tokyo",
    ),
    "a time with an offset is refused with the shape expected": (
        "alice",
        {"action": "add", "job": guard_job(schedule={"kind": "at", "at": "2030-01-01T08:00:00Z"})},
        lambda r: r["block"] is True and "schedule.at" in r["blockReason"] and "Expected job:" in r["blockReason"],
    ),
    "a payload field outside its allowlist is refused": (
        "alice",
        {
            "action": "add",
            "job": guard_job(payload={"kind": "agentTurn", "message": "x", "sessionTarget": "session:agent:alice"}),
        },
        lambda r: r["block"] is True and "payload fields are not allowed: sessionTarget" in r["blockReason"],
    ),
    "an unknown zone is refused": (
        "alice",
        {"action": "add", "job": guard_job(schedule={"kind": "at", "at": "2030-01-01T08:00", "tz": "Mars/Olympus"})},
        lambda r: r["block"] is True and "schedule.tz" in r["blockReason"] and "Expected job:" in r["blockReason"],
    ),
    "an interval drops a zone it has no clock for": (
        "alice",
        {"action": "add", "job": guard_job(schedule={"kind": "every", "everyMs": 7200000, "tz": "Asia/Tokyo"})},
        lambda r: r["params"]["job"]["schedule"] == {"kind": "every", "everyMs": 7200000},
    ),
    "a missing sessionTarget becomes isolated": (
        "alice",
        {"action": "add", "job": guard_job()},
        lambda r: r["params"]["job"]["sessionTarget"] == "isolated",
    ),
    "a job without a payload is refused with the shape expected": (
        "alice",
        {"action": "add", "job": {"name": "contract", "schedule": {"kind": "at", "in": "10m"}}},
        lambda r: r["block"] is True and '"payload": {"kind": "agentTurn"' in r["blockReason"],
    ),
    "a reminder to oneself loses its route": (
        "alice",
        {"action": "add", "job": guard_job({"channel": "matrix", "to": "@alice:chat.test.local"})},
        lambda r: "delivery" not in r.get("params", {}).get("job", {"delivery": True}),
    ),
    "someone outside the family is refused": (
        "alice",
        {"action": "add", "job": guard_job({"to": "@mallory:chat.test.local"})},
        lambda r: r.get("block") is True,
    ),
    "the family room's agent cannot remind one person": (
        pre_start.FAMILY_AGENT,
        {"action": "add", "job": guard_job({"to": "@bob.k:chat.test.local"})},
        lambda r: r.get("block") is True,
    ),
    "an update cannot retarget a job": (
        "alice",
        {"action": "update", "jobId": "j", "job": {"delivery": {"to": "@bob.k:chat.test.local"}}},
        lambda r: r.get("block") is True,
    ),
    "an update cannot change what a job runs": (
        "alice",
        {"action": "update", "jobId": "j", "job": {"payload": {"kind": "agentTurn", "message": "x"}}},
        lambda r: r.get("block") is True,
    ),
    "a job cannot be run on demand": (
        "alice",
        {"action": "run", "jobId": "j", "runMode": "force"},
        lambda r: r.get("block") is True,
    ),
}


def holds(check, answer):
    try:
        return bool(check(answer))
    except (KeyError, TypeError, AttributeError):
        return False


def check_guard_rules(image):
    """True when reminder-guard's handler answers each case as expected."""
    people, family_room, _ = FIXTURES["household with a family room"]
    # A zone off UTC, so reading a time in it shows.
    config = pre_start.render_config(people, "test.local", "Europe/Paris", family_room)
    env = {
        "GUARD": f"{pre_start.HOUSEHOLD_PLUGINS}/reminder-guard/index.js",
        "GUARD_CONFIG": json.dumps(config["plugins"]["entries"]["reminder-guard"]["config"]),
        "GUARD_CASES": json.dumps({name: {"agent": a, "params": p} for name, (a, p, _) in GUARD_CASES.items()}),
    }
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            *docker_args([f"{k}={v}" for k, v in env.items()]),
            image,
            "--input-type=module",
            "-e",
            GUARD_PROBE,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    try:
        answers = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        answers = None
    if answers is None:
        failed = [f"the probe printed no answers (exit {result.returncode}): {result.stderr.strip()[-500:]}"]
    else:
        failed = [
            f"{name}: {json.dumps(answers.get(name))[:300]}"
            for name, (*_, ok) in GUARD_CASES.items()
            if not holds(ok, answers.get(name) or {})
        ]
    if not failed:
        print(f"PASS reminder-guard's rules ({len(GUARD_CASES)} cases)", flush=True)
        return True
    lines = ["FAIL reminder-guard's rules", *(f"  {line}" for line in failed)]
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


# system-status's tool as each agent gets it: the topics it offers, and what it
# answers `backups`, an admin topic: refused at once for anyone else, sent on
# for an admin (and failed, as nothing answers here).
STATUS_PROBE = """
const plugin = await import(process.env.STATUS);
let factory;
plugin.default.register({ pluginConfig: JSON.parse(process.env.STATUS_CONFIG), registerTool: (fn) => (factory = fn) });
const results = {};
for (const agent of JSON.parse(process.env.STATUS_AGENTS)) {
  const tool = factory({ agentId: agent });
  let refusal = null;
  try {
    await tool?.execute("probe", { topic: "backups" });
  } catch (error) {
    refusal = String(error.message);
  }
  const refused = Boolean(refusal?.startsWith("Unknown topic"));
  let bare = null;
  try {
    await tool?.execute("probe", {});
  } catch (error) {
    bare = String(error.message);
  }
  const bareRefused = Boolean(bare?.startsWith("Unknown topic"));
  results[agent] = tool ? { description: tool.description, refused, bareRefused } : null;
}
const topics = [plugin.TOPICS, plugin.ADMIN_TOPICS].flatMap(Object.keys);
console.log(JSON.stringify({ results, topics: [...topics, ...plugin.WITHHELD] }));
"""

# agent: (what it should get, check on the probe's answer)
STATUS_CASES = {
    "alice": (
        "an admin gets the diagnostic topics",
        lambda r: "backups (" in r["description"] and not r["refused"],
    ),
    "bob-k": (
        "anyone else gets the vital signs only, and the overview when no topic is given",
        lambda r: (
            "memory (" in r["description"]
            and "backups (" not in r["description"]
            and r["refused"]
            and not r["bareRefused"]
        ),
    ),
    pre_start.FAMILY_AGENT: (
        "the family room never gets the diagnostic topics",
        lambda r: "disk (" in r["description"] and r["refused"],
    ),
    "stranger": ("an agent outside the household gets no tool", lambda r: r is None),
}


def system_tools_topics():
    """The topics config/system-tools/app.py serves, from its Topic literal."""
    tree = ast.parse((ROOT / "config" / "system-tools" / "app.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "Topic" for t in node.targets):
            return {element.value for element in node.value.slice.elts}
    return set()


def check_system_status(image):
    """True when system-status offers each agent the topics it should."""
    people, family_room, _ = FIXTURES["household with a family room"]
    config = pre_start.render_config(people, "test.local", "UTC", family_room, system_tools=True)
    env = {
        "STATUS": f"{pre_start.HOUSEHOLD_PLUGINS}/system-status/index.js",
        "STATUS_CONFIG": json.dumps(config["plugins"]["entries"]["system-status"]["config"]),
        "STATUS_AGENTS": json.dumps(list(STATUS_CASES)),
    }
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            *docker_args([f"{k}={v}" for k, v in env.items()]),
            image,
            "--input-type=module",
            "-e",
            STATUS_PROBE,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    try:
        answers = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        answers = None
    if answers is None:
        failed = [f"the probe printed no answers (exit {result.returncode}): {result.stderr.strip()[-500:]}"]
    else:
        failed = [
            f"{rule}: {json.dumps(answers['results'].get(agent))[:300]}"
            for agent, (rule, ok) in STATUS_CASES.items()
            if not holds(ok, answers["results"].get(agent))
        ]
        served, sorted_out = system_tools_topics(), set(answers["topics"])
        if served != sorted_out:
            failed.append(f"the plugin sorts {sorted(sorted_out)}, system-tools serves {sorted(served)}")
    if not failed:
        print(f"PASS system-status's topics per agent ({len(STATUS_CASES)} cases)", flush=True)
        return True
    lines = ["FAIL system-status's topics per agent", *(f"  {line}" for line in failed)]
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


# room-threads' rules, run against its handlers with the image's node, on a
# stand-in for the plugin store: one room's messages in order, and whether each
# one reaches the model.
THREADS_PROBE = """
const { default: plugin } = await import(process.env.THREADS);
const hooks = {};
const rows = new Map();
const store = { lookup: async (key) => rows.get(key), register: async (key, value) => void rows.set(key, value) };
const start = () => plugin.register({
  pluginConfig: JSON.parse(process.env.THREADS_CONFIG),
  runtime: { state: { openKeyedStoreV2: () => store } },
  on: (name, fn) => (hooks[name] = fn),
});
start();
const results = [];
for (const { restart, ...said } of JSON.parse(process.env.THREADS_SAID)) {
  if (restart) start();
  const ctx = { Provider: "matrix", SenderName: "Alice", SessionKey: said.MessageThreadId, ...said };
  const stopped = await hooks.reply_dispatch({ ctx });
  const context = stopped ? "" : hooks.before_prompt_build({}, { sessionKey: ctx.SessionKey })?.prependContext;
  results.push({ answered: stopped?.handled !== true, context: context ?? "" });
}
console.log(JSON.stringify(results));
"""


FAMILY_ROOM = FIXTURES["household with a family room"][1]


def said(message, body, thread=None, room=FAMILY_ROOM, **fields):
    return {
        "GroupId": room,
        "MessageSid": message,
        "MessageThreadId": thread or message,
        "BodyForAgent": body,
        "WasMentioned": False,
        **fields,
    }


# (what is checked, the message, whether it is answered, what its context must
# hold, what it must not)
THREADS_SAID = [
    ("a message of the room", said("$1", "pasta tonight?"), False, (), ()),
    ("a message in a thread without the assistant", said("$2", "yes please", "$1"), False, (), ()),
    ("a mention", said("$3", "add a dinner", WasMentioned=True), True, ("pasta tonight?",), ("yes please",)),
    ("a message added to the mention's thread", said("$4", "at 8 pm", "$3"), True, (), ("pasta",)),
    (
        "a mention in a thread that already runs",
        said("$5", "remind us", "$1", WasMentioned=True),
        True,
        ("pasta tonight?", "yes please"),
        (),
    ),
    ("the room after that", said("$6", "who has the keys?"), False, (), ()),
    ("a command", said("$7", "/tts on", CommandSource="text"), True, (), ()),
    ("a message added to the command's thread", said("$10", "in French", "$7"), True, (), ()),
    ("a message added to the thread after a restart", {**said("$8", "thanks", "$3"), "restart": True}, True, (), ()),
    ("a private conversation", said("$9", "hello", room=None), True, (), ()),
]
THREADS_HOOKS = {"reply_dispatch", "before_prompt_build"}


def threads_failures(image, config):
    env = {
        "THREADS": f"{pre_start.HOUSEHOLD_PLUGINS}/room-threads/index.js",
        "THREADS_CONFIG": json.dumps(config["plugins"]["entries"]["room-threads"]["config"]),
        "THREADS_SAID": json.dumps([message for _, message, *_ in THREADS_SAID]),
    }
    args = docker_args([f"{k}={v}" for k, v in env.items()])
    result = subprocess.run(
        ["docker", "run", "--rm", *args, image, "--input-type=module", "-e", THREADS_PROBE],
        capture_output=True,
        text=True,
        timeout=120,
    )
    try:
        answers = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return [f"the probe printed no answers (exit {result.returncode}): {result.stderr.strip()[-500:]}"]
    return [
        f"{name}: {json.dumps(answer)[:300]}"
        for (name, _, answered, present, absent), answer in zip(THREADS_SAID, answers, strict=True)
        if answer["answered"] != answered
        or any(text not in answer["context"] for text in present)
        or any(text in answer["context"] for text in absent)
    ]


def unregistered_threads_hooks(image, config):
    """The hooks room-threads needs that this image does not register for it."""
    inspect = "node openclaw.mjs plugins inspect room-threads --runtime --json"
    with openclaw_container(image, config, "inspect", inspect) as container:
        result = subprocess.run(["docker", "start", "--attach", container], capture_output=True, text=True, timeout=240)
    try:
        registered = {hook["name"] for hook in json.loads(result.stdout)["typedHooks"]}
    except (json.JSONDecodeError, KeyError, TypeError):
        return [f"the image could not inspect the plugin: {result.stderr.strip()[-500:]}"]
    return [f"the image does not register its {hook} hook" for hook in sorted(THREADS_HOOKS - registered)]


def check_room_threads(image):
    """True when the family room's agent answers mentions and their threads
    only."""
    people, family_room, _ = FIXTURES["household with a family room"]
    config = pre_start.render_config(people, "test.local", "UTC", family_room)
    failed = threads_failures(image, config) + unregistered_threads_hooks(image, config)
    if not failed:
        print(f"PASS room-threads' rules ({len(THREADS_SAID)} cases)", flush=True)
        return True
    lines = ["FAIL room-threads' rules", *(f"  {line}" for line in failed)]
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


def check_reminder_guard(image):
    """True when the guard refuses a reminder for someone outside the family.
    A local turn has no Gateway to save a job, so this proves the hook runs;
    check_guard_rules() covers what it rewrites."""
    people, family_room, _ = FIXTURES["household with a family room"]
    config = pre_start.render_config(people, "test.local", "UTC", family_room)
    turn = agent_turn(image, config, people[0]["agent"], OUTSIDER_REMINDER, REMINDER_REFUSED)
    failure = tool_loop_failure(turn)
    if failure is None:
        print("PASS reminder for someone outside the family refused", flush=True)
        return True
    lines = [
        "FAIL reminder for someone outside the family refused",
        f"  {failure}",
        "  config/openclaw/plugins/reminder-guard did not block it: check that its before_tool_call",
        "  hook still runs for `automations` and that the job's fields are still where it reads them.",
    ]
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


IMMICH_PROBE = """
import { mkdirSync, readdirSync, writeFileSync } from "node:fs";
const plugin = await import(process.env.IMMICH);
const config = { ...JSON.parse(process.env.IMMICH_CONFIG), keyDir: "/tmp/keys", locale: "fr-FR" };
mkdirSync("/tmp/keys", { recursive: true });
for (const agent of ["alice", "family"]) writeFileSync(`/tmp/keys/${agent}`, `key-of-${agent}\\n`);
const factories = {};
const hooks = {};
plugin.default.register({
  pluginConfig: config,
  registerTool: (fn, { names }) => (factories[names[0]] = fn),
  on: (name, handler, options) => (hooks[name] = { handler, options }),
});
const factory = factories.immich_on_this_day;
const offered = {};
const offeredSearch = {};
for (const agent of ["alice", "bob-k", "family", "stranger"]) {
  offered[agent] = Boolean(factory({ agentId: agent, workspaceDir: `/tmp/ws-${agent}` }));
  offeredSearch[agent] = Boolean(factories.immich_search({ agentId: agent, workspaceDir: `/tmp/ws-${agent}` }));
}
// The photos of whichever day is asked for: the search window opens the day before it.
const ALICE = "u-alice";
const shots = (day, before) => [
  {
    id: "burst-plain",
    localDateTime: `${day}T09:00:00.000Z`,
    people: [{ name: "Alice" }],
    exifInfo: { city: "Paris" },
  },
  { id: "burst-favourite", localDateTime: `${day}T09:03:00.000Z`, isFavorite: true, exifInfo: {} },
  { id: "screenshot", localDateTime: `${day}T12:00:00.000Z`, originalFileName: "Screenshot_1.png", isFavorite: true },
  {
    id: "rated",
    localDateTime: `${day}T15:00:00.000Z`,
    people: [{ name: "Bob" }, { name: "Hidden", isHidden: true }],
    exifInfo: { rating: 4, city: "Lyon", country: "France" },
  },
  { id: "day-before", localDateTime: `${before}T23:30:00.000Z`, isFavorite: true },
  { id: "evening", localDateTime: `${day}T18:00:00.000Z` },
  { id: "night", localDateTime: `${day}T20:00:00.000Z` },
  { id: "late", localDateTime: `${day}T21:00:00.000Z` },
].map((shot) => ({ ownerId: ALICE, ...shot })).concat({
  // A partner's, shared into Alice's timeline: the search returns it too.
  id: "partner",
  ownerId: "u-partner",
  localDateTime: `${day}T11:00:00.000Z`,
  isFavorite: true,
  people: [{ name: "Zoé" }],
  exifInfo: { city: "Marseille" },
});
const seen = { keys: new Set(), searches: [], smart: [] };
// As Immich answers: by trigram similarity, so "Marie" finds a lone "Maria".
const PEOPLE = {
  "léa": [
    { id: "p-lea", name: "Léa" },
    { id: "p-lea-m", name: "Léa Martin" },
    { id: "p-hidden", name: "Léa H", isHidden: true },
  ],
  "lea martin": [{ id: "p-lea-m", name: "Léa Martin" }],
  marie: [{ id: "p-maria", name: "Maria" }],
  tom: [{ id: "p-tom-1", name: "Tom" }, { id: "p-tom-2", name: "Tom" }],
  jo: [{ id: "p-josh", name: "Josh" }, { id: "p-jo-anne", name: "Jo-Anne" }],
};
const FOUND = [
  {
    id: "s1",
    type: "IMAGE",
    localDateTime: "2024-07-14T18:32:00.000Z",
    isFavorite: true,
    exifInfo: { city: "Biarritz", country: "France" },
  },
  { id: "s2", type: "VIDEO", localDateTime: "2024-08-01T10:05:00.000Z", exifInfo: {} },
  // Its preview is not made yet.
  { id: "s3", type: "IMAGE", localDateTime: "2024-08-02T09:00:00.000Z", exifInfo: {} },
];
let empty = false;
let onlyYear = null;
let bare = false;
globalThis.fetch = async (url, init = {}) => {
  seen.keys.add(init.headers?.["x-api-key"]);
  const { pathname, searchParams } = new URL(url);
  if (pathname === "/api/search/metadata") {
    const body = JSON.parse(init.body);
    seen.searches.push(body);
    const before = body.filter.takenAt.gte.slice(0, 10);
    const day = new Date(Date.parse(body.filter.takenAt.gte) + 86400000).toISOString().slice(0, 10);
    const none = empty || (onlyYear && !day.startsWith(onlyYear));
    const items = none ? [] : shots(day, before);
    // A day Immich placed nowhere and recognised no one in.
    const shown = bare ? items.map(({ people, exifInfo, ...shot }) => shot) : items;
    return Response.json({ assets: { items: shown, nextCursor: null } });
  }
  if (pathname === "/api/users/me") return Response.json({ id: ALICE, name: "Alice Martin" });
  if (pathname === "/api/search/person") {
    return Response.json(PEOPLE[searchParams.get("name").toLowerCase()] ?? []);
  }
  if (pathname === "/api/search/smart") {
    const body = JSON.parse(init.body);
    seen.smart.push(body);
    const items = { nothing: [], videos: [FOUND[1]], unmade: [FOUND[2]] }[body.query] ?? FOUND;
    return Response.json({ assets: { items } });
  }
  if (pathname === "/api/albums") {
    return Response.json(searchParams.get("assetId") === "rated" ? [{ albumName: "Lyon trip" }] : []);
  }
  if (pathname === "/api/assets/s3/thumbnail") return new Response("", { status: 404 });
  if (pathname.endsWith("/thumbnail")) return new Response("jpeg", { headers: { "content-type": "image/jpeg" } });
  return new Response("", { status: 404 });
};
const day = "2025-06-14";
const result = await factory({ agentId: "alice", workspaceDir: "/tmp/ws-alice" }).execute("probe", { date: day });
const searchTool = factories.immich_search({ agentId: "alice", workspaceDir: "/tmp/ws-alice" });
const replies = { canDeliverSourceReply: searchTool.canDeliverSourceReply, catalogMode: searchTool.catalogMode };
const search = async (params) => {
  try {
    const answer = await searchTool.execute("probe", params);
    return {
      text: answer.content.map((item) => item.text ?? "").join("\\n"),
      onlyText: answer.content.every((item) => item.type === "text"),
      reply: answer.details?.sourceReply ?? null,
    };
  } catch (error) {
    return { error: error.message };
  }
};
const found = await search({ query: "la plage", from: "2024-06-01", to: "2024-09-30", people: ["léa"] });
const foundBody = seen.smart[0];
const asString = await search({ query: "Noël", people: "Léa, lea martin" });
const asStringBody = seen.smart[1];
const smartBefore = seen.smart.length;
const unknown = await search({ query: "la plage", people: ["Zoé"] });
const ambiguous = await search({ query: "la plage", people: ["Jo"] });
const duplicated = await search({ query: "la plage", people: ["Tom"] });
const lookalike = await search({ query: "la plage", people: ["Marie"] });
const searchedForNames = seen.smart.length - smartBefore;
await search({ query: "la plage", people: ["Léa", "léa"] });
const namedTwiceBody = seen.smart.at(-1);
const nothing = await search({ query: "nothing" });
const videos = await search({ query: "videos" });
const unmade = await search({ query: "unmade" });
const refused = [
  await search({}),
  await search({ query: "x", from: "2024-13-01" }),
  await search({ query: "x", from: "2024-09-01", to: "2024-06-01" }),
];
const text = result.content.map((item) => item.text ?? "").join("\\n");
const morningHook = hooks.before_agent_reply;
const cron = (agent) => ({ trigger: "cron", agentId: agent, workspaceDir: `/tmp/ws-${agent}` });
const body = { cleanedBody: `Scheduled job: ${plugin.MORNING_MARKER}` };
const morning = await morningHook.handler(body, cron("alice"));
const other = await morningHook.handler({ cleanedBody: "Remind me to call the plumber" }, cron("alice"));
const keyless = await morningHook.handler(body, cron("bob-k"));
// Nothing a year ago: the hook looks back year by year, and finds three years ago.
const now = new Date();
const threeYearsAgo = String(now.getUTCFullYear() - 3);
onlyYear = threeYearsAgo;
const before = seen.searches.length;
const back = await morningHook.handler(body, cron("alice"));
const searchesBack = seen.searches.length - before;
onlyYear = null;
bare = true;
const nowhere = await morningHook.handler(body, cron("alice"));
bare = false;
empty = true;
const emptyBefore = seen.searches.length;
const quiet = await morningHook.handler(body, cron("alice"));
const searchesEmpty = seen.searches.length - emptyBefore;
console.log(JSON.stringify({
  offered,
  offeredSearch,
  replies,
  found,
  foundBody,
  asStringBody,
  unknown,
  ambiguous,
  duplicated,
  lookalike,
  searchedForNames,
  namedTwiceBody,
  nothing,
  videos,
  unmade,
  refused,
  picked: [...text.matchAll(/filePath "media\\/immich\\/[^/]+\\/([^.]+)\\./g)].map((match) => match[1]),
  text,
  onlyText: result.content.every((item) => item.type === "text"),
  files: readdirSync(`/tmp/ws-alice/media/immich/${day}`).sort(),
  keys: [...seen.keys],
  window: seen.searches[0]?.filter?.takenAt,
  leapDay: [plugin.yearsBefore("2028-02-29", 1), plugin.yearsBefore("2028-02-29", 4)],
  searchesBack,
  backText: back?.reply?.text ?? null,
  nowhereText: nowhere?.reply?.text ?? null,
  triggers: morningHook.options?.eligibleTriggers,
  morning,
  other: other ?? null,
  keyless,
  quiet,
  searchesEmpty,
}));
"""
IMMICH_CASES = {
    "only the agents of people with a key get the tool": lambda r: (
        r["offered"] == {"alice": True, "bob-k": False, "family": False, "stranger": False}
    ),
    "favourites and ratings first, one per moment, no screenshot, that day only": lambda r: (
        r["picked"] == ["burst-favourite", "rated", "evening", "night"]
    ),
    "who, where and which album, hidden people left out": lambda r: (
        "with Bob" in r["text"]
        and "Hidden" not in r["text"]
        and "in Lyon, France" in r["text"]
        and 'album "Lyon trip"' in r["text"]
    ),
    "the model gets text, the photos land in the workspace": lambda r: r["onlyText"] and len(r["files"]) == 4,
    "the calling person's own key": lambda r: r["keys"] == ["key-of-alice"],
    "a day either side of the photographer's day": lambda r: (
        r["window"] == {"gte": "2025-06-13T00:00:00.000Z", "lt": "2025-06-16T00:00:00.000Z"}
    ),
    "29 February is the 28th in a year without one, the 29th in a leap year": lambda r: (
        r["leapDay"] == ["2027-02-28", "2024-02-29"]
    ),
    "a year without photos looks a year further back, and says how far": lambda r: (
        r["searchesBack"] == 3 and (r["backText"] or "").startswith("Il y a 3 ans, ")
    ),
    "ten years without photos, ten searches, then silence": lambda r: r["searchesEmpty"] == 10,
    "the morning hook answers scheduled runs only": lambda r: r["triggers"] == ["cron"],
    "only the person's own photos, not those a partner shares into their timeline": lambda r: (
        "partner" not in r["picked"] and "Zoé" not in r["text"] and "Marseille" not in r["morning"]["reply"]["text"]
    ),
    "the morning job gets the photos under one line in the stack's language, without the model": lambda r: (
        r["morning"]["handled"] is True
        and len(r["morning"]["reply"]["mediaUrls"]) == 4
        and all(url.startswith("/tmp/ws-alice/media/immich/") for url in r["morning"]["reply"]["mediaUrls"])
        and len(r["morning"]["reply"]["text"].split("\n")) == 2
    ),
    "where the day was spent and with whom, the person themself left out": lambda r: (
        r["morning"]["reply"]["text"].startswith("Il y a un an, tu étais à Paris et à Lyon avec Bob.\n")
    ),
    "a day with neither place nor company says only how far back": lambda r: (
        (r["nowhereText"] or "").startswith("Tes photos d'il y a un an\n")
    ),
    "the day's date links to the rest of the day in Immich's timeline": lambda r: re.search(
        r"\n\[Voir les photos de la journée du [^\]]+\]\(https://immich\.test\.local/photos\?at=burst-favourite\)$",
        r["morning"]["reply"]["text"],
    ),
    "any other scheduled run goes to the model": lambda r: r["other"] is None,
    "only the agents of people with a key get the search": lambda r: (
        r["offeredSearch"] == {"alice": True, "bob-k": False, "family": False, "stranger": False}
    ),
    "the search asks for the timeline only, in that period, with every person named": lambda r: (
        r["foundBody"]
        == {
            "query": "la plage",
            "filter": {
                "visibility": {"eq": "timeline"},
                "takenAt": {"gte": "2024-06-01T00:00:00.000Z", "lt": "2024-10-01T00:00:00.000Z"},
                "personIds": {"all": ["p-lea"]},
            },
            "withExif": True,
            "size": 10,
        }
    ),
    "an exact name wins over those it starts, accents and case aside; a list may come as text": lambda r: (
        r["asStringBody"]["filter"] == {"visibility": {"eq": "timeline"}, "personIds": {"all": ["p-lea", "p-lea-m"]}}
    ),
    "the search sends the closest photos itself, under what was asked in the stack's language, and a link": lambda r: (
        r["replies"] == {"canDeliverSourceReply": True, "catalogMode": "direct-only"}
        and [url.split("/")[-1] for url in r["found"]["reply"]["mediaUrls"]] == ["s1.jpg"]
        and all(
            re.fullmatch(r"/tmp/ws-alice/media/immich/search-\d{4}-\d{2}-\d{2}/s\d\.jpg", url)
            for url in r["found"]["reply"]["mediaUrls"]
        )
        and r["found"]["reply"]["text"].split("\n")[0]
        == "Tes photos les plus proches de « la plage » avec léa du 1 juin 2024 au 30 septembre 2024"
        and "Toute la recherche dans Immich : https://immich.test.local/search?query=" in r["found"]["reply"]["text"]
        and "Sent to the person as photos: 1, with the link" in r["found"]["text"]
    ),
    "a video stays a link, and a preview Immich has not made costs that photo, not the search": lambda r: (
        r["videos"]["reply"] is None
        and "give the person the links" in r["videos"]["text"]
        and "Immich answered 404" in r["unmade"].get("error", "")
    ),
    "nothing found, or a name to ask about, goes back to the model": lambda r: all(
        r[name]["reply"] is None for name in ("nothing", "unknown", "ambiguous", "duplicated", "lookalike")
    ),
    "the model gets links, when and where, never the photos": lambda r: (
        r["found"]["onlyText"]
        and "2024-07-14 18:32 - Biarritz, France - a favourite - https://immich.test.local/photos/s1"
        in r["found"]["text"]
        and "2024-08-01 10:05 - a video - https://immich.test.local/photos/s2" in r["found"]["text"]
    ),
    "a link to the same search in Immich's web app": lambda r: (
        "The whole search in Immich: https://immich.test.local/search?query=" in r["found"]["text"]
        and urllib.parse.quote('"personIds":["p-lea"]', safe="") in r["found"]["text"]
        and urllib.parse.quote('"takenAfter":"2024-06-01T00:00:00.000Z"', safe="") in r["found"]["text"]
        and urllib.parse.quote('"takenBefore":"2024-09-30T23:59:59.999Z"', safe="") in r["found"]["text"]
    ),
    "an unknown, ambiguous, duplicated or merely similar name is said, and nothing searched": lambda r: (
        r["searchedForNames"] == 0
        and 'no one named "Zoé"' in r["unknown"]["text"]
        and 'no one named "Marie"' in r["lookalike"]["text"]
        and "Josh, Jo-Anne" in r["ambiguous"]["text"]
        and 'Immich has 2 people named "Tom"' in r["duplicated"]["text"]
    ),
    "a person named twice is asked for once": lambda r: (
        r["namedTwiceBody"]["filter"]["personIds"] == {"all": ["p-lea"]}
    ),
    "nothing found says so": lambda r: r["nothing"]["text"].startswith('No photo found for "nothing"'),
    "no query, a bad date or dates the wrong way round are refused": lambda r: all(
        "error" in answer for answer in r["refused"]
    ),
    "a morning without photos, or without a key, sends nothing and costs no model call": lambda r: (
        r["quiet"]["handled"] is True
        and "reply" not in r["quiet"]
        and r["keyless"]["handled"] is True
        and "reply" not in r["keyless"]
    ),
}


def check_immich(image):
    """True when the Immich tools reach only their person's photos: the best of a
    day, and a search that gives links, never the photos."""
    people, family_room, _ = FIXTURES["household with a family room"]
    config = pre_start.render_config(people, "test.local", "UTC", family_room, immich=True)
    env = {
        "IMMICH": f"{pre_start.HOUSEHOLD_PLUGINS}/immich/index.js",
        "IMMICH_CONFIG": json.dumps(config["plugins"]["entries"]["immich"]["config"]),
    }
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            *docker_args([f"{k}={v}" for k, v in env.items()]),
            image,
            "--input-type=module",
            "-e",
            IMMICH_PROBE,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    try:
        answers = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        answers = None
    if answers is None:
        failed = [f"the probe printed no answers (exit {result.returncode}): {result.stderr.strip()[-500:]}"]
    else:
        failed = [rule for rule, ok in IMMICH_CASES.items() if not holds(ok, answers)]
    if not failed:
        print(f"PASS immich tools ({len(IMMICH_CASES)} cases)", flush=True)
        return True
    lines = ["FAIL immich tools", *(f"  {line}" for line in failed)]
    if answers:
        lines.append(f"  answers: {json.dumps(answers)[:600]}")
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


morning_photos = load_script("openclaw-morning-photos-bootstrap.py")


def check_search_reply(image):
    """True when the model's call to immich_search ends the turn with the
    photos sent: the tool is offered directly, since a call through Tool
    Search's dispatcher hands its result back to the model instead."""
    people, family_room, _ = FIXTURES["household with a family room"]
    agent = people[0]["agent"]
    config = pre_start.render_config(people, "test.local", "UTC", family_room, immich=True)
    key_dir = "/tmp/immich-keys"
    config["plugins"]["entries"]["immich"]["config"].update(
        baseUrl=f"http://127.0.0.1:{FAKE_IMMICH_PORT}", keyDir=key_dir
    )
    before = (
        f"mkdir -p {key_dir} && echo contract-key > {key_dir}/{agent}; node /opt/fake-immich.mjs {FAKE_IMMICH_PORT} & "
    )
    calls = [{"name": "immich_search", "arguments": {"query": "la plage"}}]
    result = agent_turn(image, config, agent, calls, before=before, files=[(FAKE_IMMICH, "/opt/fake-immich.mjs")])
    try:
        payloads = json.loads(result.stdout[result.stdout.index("{") :]).get("payloads") or []
    except (AttributeError, ValueError):
        payloads = []
    media = [url for payload in payloads for url in payload.get("mediaUrls") or []]
    if len(media) == 3 and TOOL_LOOP_DONE not in result.stdout:
        print("PASS immich_search sends its photos without another model step", flush=True)
        return True
    seen = result.stdout[-600:] if result else "no answer in time"
    lines = [
        "FAIL immich_search sends its photos without another model step",
        f"  replies: {json.dumps(payloads)[:600] if payloads else seen}",
        "  Check that the image still honours a tool's canDeliverSourceReply and catalogMode direct-only.",
    ]
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


def check_morning_photos_command(image, command):
    """True when every flag openclaw-morning-photos-bootstrap.py creates or
    deletes a job with is one the pinned image's command takes: CI's boot has no
    conversation with the assistant, so it never creates one."""
    name = f"the morning photos' {' '.join(command[2:4])}"
    flags = [arg for arg in command if arg.startswith("--")]
    result = subprocess.run(
        ["docker", "run", "--rm", *docker_args(), image, *command[1:4], "--help"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    known = set(re.findall(r"(--[a-z][a-z-]*)", result.stdout))
    missing = [flag for flag in flags if flag not in known]
    if result.returncode == 0 and not missing:
        print(f"PASS {name} ({len(flags)} flags)", flush=True)
        return True
    detail = f"exit {result.returncode}: {result.stderr.strip()[-300:]}" if result.returncode else ", ".join(missing)
    lines = [f"FAIL {name}", f"  {detail}"]
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


# The Paperless tools as each agent gets them, against a stubbed fetch that
# answers as Paperless's REST API does.
PAPERLESS_PROBE = """
import { mkdirSync, writeFileSync } from "node:fs";
const plugin = await import(process.env.PAPERLESS);
const config = { ...JSON.parse(process.env.PAPERLESS_CONFIG), tokenDir: "/tmp/tokens" };
mkdirSync("/tmp/tokens", { recursive: true });
for (const agent of ["alice", "family"]) writeFileSync(`/tmp/tokens/${agent}`, `token-of-${agent}\\n`);
const factories = {};
plugin.default.register({ pluginConfig: config, registerTool: (fn, { names }) => (factories[names[0]] = fn) });
const offered = {};
for (const agent of ["alice", "bob-k", "family", "stranger"]) {
  const ctx = { agentId: agent, workspaceDir: "/tmp/ws" };
  offered[agent] = Object.keys(factories).filter((name) => factories[name](ctx));
}
const seen = { auth: new Set(), accept: new Set(), query: null };
let namesForbidden = false;
const LONG = "Montant TTC 84,20 EUR. ".repeat(2000);
globalThis.fetch = async (url, init = {}) => {
  seen.auth.add(init.headers?.authorization);
  seen.accept.add(init.headers?.accept);
  const { pathname, searchParams } = new URL(url);
  if (pathname === "/api/documents/") {
    seen.query = Object.fromEntries(searchParams);
    return Response.json({
      count: 12,
      results: [
        {
          id: 7,
          title: "Facture mars",
          created: "2024-03-02",
          correspondent: 3,
          document_type: null,
          tags: [1, 2],
          __search_hit__: { score: 9.1, highlights: "Votre <b>facture</b> d&#x27;<b>EDF</b> &amp;\\n gaz" },
        },
      ],
    });
  }
  if (namesForbidden && pathname !== "/api/documents/") return new Response("forbidden", { status: 403 });
  if (pathname === "/api/tags/") {
    return Response.json({ results: [{ id: 1, name: "Factures" }, { id: 2, name: "Logements" }] });
  }
  if (pathname === "/api/correspondents/") return Response.json({ results: [{ id: 3, name: "EDF" }] });
  if (pathname === "/api/document_types/") return Response.json({ results: [] });
  if (pathname === "/api/documents/7/") {
    return Response.json({ id: 7, title: "Facture mars", created: "2024-03-02", page_count: 2, content: LONG });
  }
  return new Response("not found", { status: 404 });
};
const alice = { agentId: "alice", workspaceDir: "/tmp/ws" };
const text = (result) => result.content.map((part) => part.text).join("\\n");
const search = text(await factories.paperless_search(alice).execute("p", { query: "facture EDF" }));
const read = await factories.paperless_document(alice).execute("p", { document: "7" });
const missing = text(await factories.paperless_document(alice).execute("p", { document: "8" }));
namesForbidden = true;
const withoutNames = text(await factories.paperless_search(alice).execute("p", { query: "facture EDF" }));
let refused = null;
try {
  await factories.paperless_document(alice).execute("p", { document: "../users" });
} catch (error) {
  refused = String(error.message);
}
console.log(JSON.stringify({
  offered,
  auth: [...seen.auth],
  accept: [...seen.accept],
  query: seen.query,
  search,
  read: text(read),
  readCut: read.details.cut,
  missing,
  withoutNames,
  refused,
}));
"""

PAPERLESS_CASES = {
    "only the agents of people with a token get the tools": lambda r: (
        r["offered"] == {"alice": ["paperless_search", "paperless_document"], "bob-k": [], "family": [], "stranger": []}
    ),
    "the calling person's own token, and the API version the tools read": lambda r: (
        r["auth"] == ["Token token-of-alice"] and r["accept"] == ["application/json; version=10"]
    ),
    "the full-text index, a few results": lambda r: (
        r["query"]["query"] == "facture EDF" and int(r["query"]["page_size"]) <= 10
    ),
    "title, date, names for ids, a plain excerpt and a link, as untrusted content": lambda r: (
        '"Facture mars" (document 7)' in r["search"]
        and "EDF" in r["search"]
        and "tags: Factures, Logements" in r["search"]
        and "Votre facture d'EDF & gaz" in r["search"]
        and "<b>" not in r["search"]
        and "https://docs.test.local/documents/7/details" in r["search"]
        and "EXTERNAL_UNTRUSTED_CONTENT" in r["search"]
        and "of 12" in r["search"]
    ),
    "a long document is cut, and says so": lambda r: (
        r["readCut"] is True and "Only its first" in r["read"] and "EXTERNAL_UNTRUSTED_CONTENT" in r["read"]
    ),
    "a document the person may not read is not there": lambda r: "no document 8" in r["missing"],
    "a person who may view documents but not tags still gets the documents": lambda r: (
        '"Facture mars" (document 7)' in r["withoutNames"] and "tags:" not in r["withoutNames"]
    ),
    "a number, nothing else, goes into the path": lambda r: (
        bool(r["refused"]) and "not a document number" in r["refused"]
    ),
}


def check_paperless(image):
    """True when the Paperless tools reach Paperless only with their person's
    token, and never for the family room."""
    people, family_room, _ = FIXTURES["household with a family room"]
    config = pre_start.render_config(people, "test.local", "UTC", family_room, paperless=True)
    env = {
        "PAPERLESS": f"{pre_start.HOUSEHOLD_PLUGINS}/paperless/index.js",
        "PAPERLESS_CONFIG": json.dumps(config["plugins"]["entries"]["paperless"]["config"]),
    }
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            *docker_args([f"{k}={v}" for k, v in env.items()]),
            image,
            "--input-type=module",
            "-e",
            PAPERLESS_PROBE,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    try:
        answers = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        answers = None
    if answers is None:
        failed = [f"the probe printed no answers (exit {result.returncode}): {result.stderr.strip()[-500:]}"]
    else:
        failed = [rule for rule, ok in PAPERLESS_CASES.items() if not holds(ok, answers)]
    if not failed:
        print(f"PASS paperless tools ({len(PAPERLESS_CASES)} cases)", flush=True)
        return True
    lines = ["FAIL paperless tools", *(f"  {line}" for line in failed)]
    if answers:
        lines.append(f"  answers: {json.dumps(answers)[:600]}")
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


# Piper's facade, as far as OpenClaw's speech request can tell: it records the
# request and answers with the first bytes of an Ogg stream.
FAKE_PIPER = """
import { createServer } from "node:http";
import { writeFileSync } from "node:fs";
createServer((req, res) => {
  let raw = "";
  req.on("data", (data) => (raw += data));
  req.on("end", () => {
    writeFileSync("/tmp/piper-request.json", JSON.stringify({ url: req.url, body: JSON.parse(raw || "{}") }));
    res.writeHead(200, { "content-type": "audio/ogg" });
    res.end(Buffer.from(process.env.FAKE_AUDIO));
  });
}).listen(8000, "0.0.0.0", () => writeFileSync("/tmp/piper-ready", ""));
"""
FAKE_AUDIO = "OggS"
# What the conversion sent and wrote, then each agent's auto mode once Alice's
# conversation has had `//tts on`, written through the plugin SDK as the
# command does.
VOICE_PROBE = """
import { existsSync, readFileSync } from "node:fs";
const tts = await import("openclaw/plugin-sdk/tts-runtime");
const read = (path) => (existsSync(path) ? JSON.parse(readFileSync(path, "utf8")) : null);
const cfg = read(process.env.CONFIG);
const settings = async (agentId) => {
  const config = tts.resolveTtsConfig(cfg, { agentId, channelId: "matrix" });
  return { config, prefsPath: await tts.resolveTtsPrefsPathAsync(config) };
};
tts.setTtsAutoMode((await settings(process.env.SPEAKER)).prefsPath, "always");
const modes = {};
for (const agentId of Object.keys(cfg.agents.entries)) {
  const { config, prefsPath } = await settings(agentId);
  modes[agentId] = tts.resolveTtsAutoMode({ config, prefsPath });
}
console.log(JSON.stringify({
  convertExit: Number(process.argv[1]),
  written: existsSync("/tmp/voice.opus") ? readFileSync("/tmp/voice.opus", "utf8") : null,
  request: read("/tmp/piper-request.json"),
  modes,
}));
"""
VOICE_TEXT = "Contract test of a spoken reply."
VOICE_TIMEOUT = 180


def voice_probe(image, config, speaker):
    """VOICE_PROBE's answers, or why there are none."""
    convert = f"node openclaw.mjs infer tts convert --text {shlex.quote(VOICE_TEXT)} --output /tmp/voice.opus --json"
    script = (
        'node --input-type=module -e "$FAKE_PIPER" & '
        "for _ in $(seq 50); do [ -e /tmp/piper-ready ] && break; sleep 0.2; done; "
        f'{convert} >&2; node --input-type=module -e "$VOICE_PROBE" "$?"'
    )
    env = [f"FAKE_PIPER={FAKE_PIPER}", f"FAKE_AUDIO={FAKE_AUDIO}", f"VOICE_PROBE={VOICE_PROBE}"]
    env += [f"CONFIG={CONFIG_PATH}", f"SPEAKER={speaker}"]
    # Not loopback: OpenClaw lets the base URL's host resolve to a private
    # address, as `piper` does on the `ai` network, but never to loopback.
    network = f"openclaw-contract-voice-{os.getpid()}"
    created = subprocess.run(["docker", "network", "create", "--internal", network], capture_output=True, text=True)
    if created.returncode != 0:
        return None, f"could not create a network: {created.stderr.strip()}"
    try:
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "openclaw.json"
            path.write_text(json.dumps(config, indent=2), encoding="utf-8")
            path.chmod(0o644)
            Path(work).chmod(0o755)
            mount = ["-v", f"{path}:{CONFIG_PATH}:ro", "-e", "OPENCLAW_CONFIG_READONLY=1"]
            args = docker_args(env, entrypoint="sh", network=network)
            result = subprocess.run(
                ["docker", "run", "--rm", *args, "--network-alias", "piper", *mount, "-w", "/app", image, "-c", script],
                capture_output=True,
                text=True,
                timeout=VOICE_TIMEOUT,
            )
    except subprocess.TimeoutExpired:
        return None, f"no answer within {VOICE_TIMEOUT} s"
    finally:
        subprocess.run(["docker", "network", "rm", network], capture_output=True)
    try:
        return json.loads(result.stdout.strip().splitlines()[-1]), None
    except (IndexError, json.JSONDecodeError):
        return None, f"the probe printed nothing (exit {result.returncode}): {result.stderr.strip()[-500:]}"


def check_voice_replies(image):
    """True when OpenClaw asks the stack's Piper for Ogg Opus, the format the
    Matrix plugin sends as a voice message, writes what it gets, and keeps one
    person's `//tts on` to that person's assistant."""
    people, family_room, _ = FIXTURES["household with a family room"]
    config = pre_start.render_config(people, "test.local", "UTC", family_room, piper=True)
    speaker = people[0]["agent"]
    answers, error = voice_probe(image, config, speaker)
    if error:
        failed = [error]
    else:
        request = answers.get("request") or {}
        body = request.get("body") or {}
        others = {agent: mode for agent, mode in answers["modes"].items() if agent != speaker}
        failed = [
            why
            for why, ok in {
                f"the conversion exited {answers['convertExit']}": answers["convertExit"] == 0,
                f"asked {request.get('url')}, not /v1/audio/speech": request.get("url") == "/v1/audio/speech",
                f"asked for {body.get('response_format')!r}, not 'opus'": body.get("response_format") == "opus",
                "the text to speak was not sent": body.get("input") == VOICE_TEXT,
                "Piper's audio was not written as it came": answers.get("written") == FAKE_AUDIO,
                f"//tts on reached {speaker} as {answers['modes'].get(speaker)!r}": answers["modes"].get(speaker)
                == "always",
                f"one person's //tts on changed the others: {others}": set(others.values()) == {"inbound"},
            }.items()
            if not ok
        ]
    if not failed:
        print("PASS spoken replies through Piper, //tts per person", flush=True)
        return True
    lines = ["FAIL spoken replies through Piper", *(f"  {line}" for line in failed)]
    print("\n".join(lines), flush=True)
    write_summary(image, lines)
    return False


def main():
    image = pinned_image("openclaw", "OPENCLAW_CONTRACT_IMAGE")
    ensure_image(image)
    print(f"checking against {image}; doctor takes about a minute per config", flush=True)
    imports_ok = check_image_imports(image)
    configs = {
        name: (pre_start.render_config(people, "test.local", "UTC", family_room, **options), people)
        for name, (people, family_room, options) in FIXTURES.items()
    }
    let_in = [check_who_is_let_in(name, *rendered) for name, rendered in configs.items()]
    failed = [name for name, (config, _) in configs.items() if not check(name, image, config)]
    people, family_room, _ = FIXTURES["household with a family room"]
    config, agent = pre_start.render_config(people, "test.local", "UTC", family_room), people[0]["agent"]
    turn = agent_turn(image, config, agent)
    tool_loop_passed = check_tool_loop(image, turn)
    policy_passed = check_tool_policy(image, config, agent, turn)
    guard_passed = check_guard_rules(image) and check_reminder_guard(image)
    threads_passed = check_room_threads(image)
    status_passed = check_system_status(image)
    immich_passed = check_immich(image) and check_search_reply(image)
    commands = (
        morning_photos.morning_photos_command("alice", "!room:chat.test.local", "UTC"),
        morning_photos.delete_job_command("job"),
    )
    morning_photos_commands = [check_morning_photos_command(image, command) for command in commands]
    paperless_passed = check_paperless(image)
    voice_passed = check_voice_replies(image)
    if failed:
        sys.exit(f"openclaw-config-contract: {len(failed)} of {len(FIXTURES)} configs need render_config() changes")
    if not all(let_in):
        sys.exit("openclaw-config-contract: someone off the household's list could use the assistant")
    if not tool_loop_passed:
        sys.exit("openclaw-config-contract: tool loops would fail on their second request")
    if not policy_passed:
        sys.exit("openclaw-config-contract: an agent could be offered a tool nobody decided on")
    if not guard_passed:
        sys.exit("openclaw-config-contract: reminders could escape the family, or lose who set them")
    if not threads_passed:
        sys.exit("openclaw-config-contract: the assistant would answer the whole family room, or drop its threads")
    if not status_passed:
        sys.exit("openclaw-config-contract: system_status gives an agent the wrong topics or none by default")
    if not immich_passed:
        sys.exit("openclaw-config-contract: the person's photos would reach the wrong person, or no one")
    if not all(morning_photos_commands):
        sys.exit("openclaw-config-contract: nobody's morning photos would be created, or deleted")
    if not paperless_passed:
        sys.exit("openclaw-config-contract: an agent could read documents with the wrong token, or none")
    if not voice_passed:
        sys.exit("openclaw-config-contract: spoken replies would not reach Piper as Ogg Opus")
    if not imports_ok:
        sys.exit("openclaw-config-contract: a plugin imports what this image does not provide")


if __name__ == "__main__":
    main()
