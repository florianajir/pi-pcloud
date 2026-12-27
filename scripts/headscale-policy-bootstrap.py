#!/usr/bin/env python3
"""Post-start for Headscale: who reaches what on the VPN, from LLDAP's groups.

Renders config/headscale/policy.hujson.template with the members of `household`
and of the `app-` groups Authelia lets join, has the running Headscale check the
result, puts it in place and reloads. A policy Headscale refuses never replaces
the current one: a reload would ignore it, but the next start would stop on it.

After lldap-bootstrap.py, which creates the groups, and headscale-init.sh, whose
own account is in the policy. Before Headscale starts, headscale-pre-start.sh
renders the same template with the members of the last run. Idempotent.
"""

import json
import re

import pilib
from pilib import (
    HOUSEHOLD_GROUP,
    LLDAP_ADMIN,
    PROJECT_DIR,
    CurlError,
    die,
    docker,
    fix_ownership,
    get_env_value,
    lldap_graphql,
    lldap_sign_in,
    log,
    log_debug,
    log_warn,
    read_if_exists,
    write_file_atomic,
)

CONTAINER = "pi-headscale"
POLICY_FILE = PROJECT_DIR / "config/headscale/policy.hujson"
POLICY_TEMPLATE = PROJECT_DIR / "config/headscale/policy.hujson.template"
AUTHELIA_TEMPLATE = PROJECT_DIR / "config/authelia/configuration.yml.template"
READ_GROUPS = "{ groups { displayName users { id } } }"
# The household in a rendered policy, as names() wrote it.
HOUSEHOLD_LINE = re.compile(r'"group:household": \[(.*)\]')


def lldap_groups() -> dict[str, list[str]]:
    groups = lldap_graphql(lldap_sign_in(), READ_GROUPS)["groups"]
    return {group["displayName"]: [user["id"] for user in group["users"]] for group in groups}


def app_groups() -> list[str]:
    """The app- groups Authelia's `vpn` policy names. The others open a service
    that needs no VPN, and a device joined before must not reach more."""
    template = AUTHELIA_TEMPLATE.read_text(encoding="utf-8")
    policy = re.search(r"^      vpn:\n(?:        .*\n)+", template, re.MULTILINE)
    if not policy:
        die(f"{AUTHELIA_TEMPLATE.relative_to(PROJECT_DIR)} has no vpn policy; the VPN keeps its current one")
    return re.findall(r"'group:(app-[a-z0-9-]+)'", policy[0])


def names(accounts) -> str:
    """Accounts as items of a policy's list, by username: the name Headscale
    gives an account at its first sign-in, and accepts before that."""
    return ", ".join(json.dumps(f"{account}@") for account in sorted(set(accounts)))


def household(members: list[str], current_policy: str) -> str:
    """The household's names, those of the current policy when LLDAP's group lost
    its members: lldap-bootstrap.py puts `admin` alone in an empty one."""
    found = HOUSEHOLD_LINE.search(current_policy)
    current = found[1] if found else ""
    if set(members) <= {LLDAP_ADMIN} and current not in ("", names([LLDAP_ADMIN])):
        log_warn(
            f"LLDAP's {HOUSEHOLD_GROUP} group has nobody left but {LLDAP_ADMIN}: the VPN still opens to {current}. "
            f"If they did leave, delete {POLICY_FILE.relative_to(PROJECT_DIR)}, then run `make people`"
        )
        return current
    return names(members)


def render(groups: dict[str, list[str]], current_policy: str) -> str:
    apps = [user for name in app_groups() for user in groups.get(name, [])]
    values = {
        "__HOST_LAN_SUBNET__": get_env_value("HOST_LAN_SUBNET") or "192.168.1.0/24",
        "__HOST_LAN_IP__": get_env_value("HOST_LAN_IP"),
        "__HOUSEHOLD__": household(groups.get(HOUSEHOLD_GROUP, []), current_policy),
        "__APPS__": names(apps),
        "__APP_CHAT__": names(groups.get("app-chat", [])),
    }
    policy = POLICY_TEMPLATE.read_text(encoding="utf-8")
    for placeholder, value in values.items():
        policy = policy.replace(placeholder, value)
    return policy


def main() -> None:
    if not pilib.wait_for_health(CONTAINER):
        die("Headscale did not become healthy")
    current = read_if_exists(POLICY_FILE) or ""
    try:
        policy = render(lldap_groups(), current)
    except CurlError as exc:
        die(f"LLDAP did not give its groups ({exc}); the VPN keeps its current policy")
    # Even unchanged: two accounts of one name are enough to make a valid policy invalid.
    checked = docker("exec", "-i", CONTAINER, "headscale", "policy", "check", "--file", "/dev/stdin", input=policy)
    if checked.returncode != 0:
        die(f"Headscale refuses the policy made from LLDAP's groups, and keeps its current one: {checked.stderr}")
    if policy != current:
        write_file_atomic(POLICY_FILE, policy)
        fix_ownership(POLICY_FILE)
    # Even unchanged: the pre-start may have written it under a running Headscale,
    # or the last reload have failed.
    if docker("kill", "--signal", "HUP", CONTAINER).returncode != 0:
        die("could not reload Headscale; it takes the new policy at its next start")
    if policy == current:
        log_debug("The VPN's policy already follows LLDAP's groups")
    else:
        log("Updated the VPN's policy from LLDAP's groups")


if __name__ == "__main__":
    main()
