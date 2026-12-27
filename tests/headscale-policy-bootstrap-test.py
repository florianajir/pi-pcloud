#!/usr/bin/env python3
"""The policy scripts/headscale-policy-bootstrap.py makes from LLDAP's groups,
and when it leaves the current one alone. What each group then reaches is
tests/headscale-contract.py's to check, on a real Headscale: here `docker` is a
stand-in, and so is LLDAP."""

import json
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from testlib import ROOT, check, exit_and_stderr, finish, load_script

hook = load_script("headscale-policy-bootstrap.py")
pilib = sys.modules["pilib"]

PROJECT = tempfile.TemporaryDirectory()
POLICY = Path(PROJECT.name, "policy.hujson")
TEMPLATE = ROOT / "config/headscale/policy.hujson.template"
RELOAD = ("kill", "--signal", "HUP", "pi-headscale")


def first_policy():
    """What headscale-pre-start.sh writes, before LLDAP has named anyone."""
    return re.sub(r"__[A-Z_]+__", "", TEMPLATE.read_text())


def run(groups, current, refused=()):
    """main() for these groups over the <current> policy: its status, its
    messages, the policy it leaves and whether it reloaded Headscale."""
    calls = []

    def docker(*args, input=None):
        calls.append(args)
        return SimpleNamespace(returncode=int(args[0] in refused), stderr="unknown name")

    def answer():
        if groups is None:
            raise hook.CurlError(["curl"], 7, "no answer")
        return groups

    POLICY.write_text(current)
    hook.docker, hook.lldap_groups = docker, answer
    status, messages = exit_and_stderr(hook.main)
    return status, messages, POLICY.read_text(), RELOAD in calls


def members(policy, group):
    [items] = re.findall(rf'"group:{group}": \[(.*?),? *\]', policy)
    return json.loads(f"[{items}]")


def check_groups():
    groups = {
        "household": ["bob", "alice"],
        "app-immich": ["guest", "zoe"],
        "app-chat": ["guest"],
        "app-kavita": ["reader"],
        "admin": ["root"],
    }
    status, messages, policy, reloaded = run(groups, first_policy())
    check((status, reloaded) == (0, True), f"new members reach Headscale: {messages}")
    seen = members(policy, "household")
    check(seen == ["alice@", "bob@"], f"the household is there: {seen}")
    check(members(policy, "apps") == ["guest@", "zoe@"], f"everyone offered a service, once: {members(policy, 'apps')}")
    check(members(policy, "app-chat") == ["guest@"], f"and who may call: {members(policy, 'app-chat')}")
    check("root@" not in policy, "the admin group gives nothing on the VPN")
    check("reader@" not in policy, "nor does a group whose service needs no VPN")
    check("__" not in policy, "no placeholder is left")

    status, messages, again, reloaded = run(groups, policy)
    check((status, messages, again) == (0, "", policy), f"a second run changes nothing: {messages}")
    check(reloaded, "  but reloads Headscale, which may have missed the first")


def check_lost_household():
    _, _, policy, _ = run({"household": ["admin", "alice"], "app-immich": ["guest"]}, first_policy())
    for left in ([], ["admin"]):
        status, messages, kept, _ = run({"household": left, "app-immich": ["zoe"]}, policy)
        seen = members(kept, "household")
        check(seen == ["admin@", "alice@"], f"a household left with {left} keeps its people on the VPN: {seen}")
        check(status == 0 and "alice@" in messages, f"  the hook names them: {messages}")
        check(members(kept, "apps") == ["zoe@"], f"  and follows the other groups: {members(kept, 'apps')}")

    status, messages, policy, _ = run({"household": ["admin"]}, first_policy())
    check(members(policy, "household") == ["admin@"], f"a new install starts with LLDAP's admin: {messages}")
    check("WARNING" not in messages, f"  which is nothing to warn about: {messages}")


def check_failures():
    groups, current = {"household": ["alice"]}, first_policy()
    status, messages, policy, reloaded = run(None, current)
    check((status, policy, reloaded) == (1, current, False), f"LLDAP silent, the policy stays: {messages}")
    status, messages, policy, reloaded = run(groups, current, refused=("exec",))
    check(
        (status, policy, reloaded) == (1, current, False), f"so it does when Headscale refuses the new one: {messages}"
    )
    check("unknown name" in messages, f"  which says why: {messages}")
    _, _, valid, _ = run(groups, current)
    status, messages, _, reloaded = run(groups, valid, refused=("exec",))
    check((status, reloaded) == (1, False), f"a current policy become invalid fails the hook too: {messages}")
    status, messages, _, _ = run(groups, current, refused=("kill",))
    check(status == 1, f"a reload that fails fails the hook: {messages}")


def main():
    hook.POLICY_FILE, hook.PROJECT_DIR = POLICY, Path(PROJECT.name)
    pilib.wait_for_health = lambda _name: True
    settings = {"HOST_LAN_SUBNET": "192.0.2.0/24", "HOST_LAN_IP": "192.0.2.30"}
    hook.get_env_value = settings.get
    check_groups()
    check_lost_household()
    check_failures()
    PROJECT.cleanup()
    finish()


if __name__ == "__main__":
    main()
