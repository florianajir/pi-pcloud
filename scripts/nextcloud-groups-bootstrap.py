#!/usr/bin/env python3
"""Post-start for Nextcloud: its families follow LLDAP's, then people share within
their own alone.

A family is LLDAP's `household` or a `family-` group. Nextcloud itself reads
someone's groups at their sign-in alone, which can be weeks after they moved. The
sharing setting hides from each other two people with no group in common: the
groups come first, and a failure on the way leaves the setting as it is.

A post-start hook (scripts/run-hooks.sh), after nextcloud-oidc-bootstrap.sh, whose
filter lets the same groups in at a sign-in. Idempotent.
"""

import json
import re

import pilib
from openclaw_lib import FAMILY_NEXTCLOUD_ACCOUNT, is_lost_list
from pilib import HOUSEHOLD_GROUP, CurlError, die, docker, lldap_graphql, lldap_sign_in, log, log_debug

CONTAINER = "pi-nextcloud"
FAMILY = re.compile(rf"{HOUSEHOLD_GROUP}|family-.+")
SHARING_SETTING = ("core", "shareapi_only_share_with_group_members")
READ_GROUPS = "{ groups { displayName users { id email } } }"


def occ(*args: str) -> str:
    """What the command prints. One that fails ends the run."""
    proc = docker("exec", CONTAINER, "php", "occ", *args)
    if proc.returncode != 0:
        die(f"Nextcloud refused occ {args[0]}: {(proc.stderr.strip() or proc.stdout.strip())[-400:]}")
    return proc.stdout


def lldap_families() -> tuple[dict[str, set[str]], set[str]]:
    """{group: its members' emails, lowercased}, and the groups whose list is
    whole. A Nextcloud account is named after its owner's email, in the case it
    had at their first sign-in."""
    groups = lldap_graphql(lldap_sign_in(), READ_GROUPS)["groups"]
    people = {group["displayName"]: group["users"] for group in groups if FAMILY.fullmatch(group["displayName"])}
    # lldap-bootstrap.py never leaves it empty, so this answer is not to be trusted.
    if not people.get(HOUSEHOLD_GROUP):
        die(f"LLDAP names nobody in {HOUSEHOLD_GROUP}; leaving Nextcloud's groups and sharing as they are")
    whole = {name for name in people if name != HOUSEHOLD_GROUP or not is_lost_list(people[name])}
    families = {name: {user["email"].lower() for user in users} for name, users in people.items()}
    # LLDAP does not know the assistant's account, which shares the Family calendar.
    families[HOUSEHOLD_GROUP].add(FAMILY_NEXTCLOUD_ACCOUNT)
    return families, whole


def copy_families(families: dict[str, set[str]], whole: set[str]) -> None:
    """A family LLDAP does not name, or a household it lost, loses only who has
    another family there: nobody leaves a group for want of an answer about them."""
    accounts = json.loads(occ("user:list", "--output=json", "--limit=0"))
    groups = json.loads(occ("group:list", "--output=json"))
    placed = set().union(*families.values())
    for name in sorted({*families, *filter(FAMILY.fullmatch, groups)}):
        members = set(groups.get(name, []))
        wanted = {account for account in accounts if account.lower() in families.get(name, ())}
        if name not in whole:
            wanted |= {account for account in members if account.lower() not in placed}
        if wanted and name not in groups:
            occ("group:add", name)
        for command, done, changed in (
            ("group:adduser", "Added to", wanted - members),
            ("group:removeuser", "Removed from", members - wanted),
        ):
            if changed:
                occ(command, name, *sorted(changed))
                log(f"{done} Nextcloud's {name} group: {', '.join(sorted(changed))}")
        if wanted == members:
            log_debug(f"Nextcloud's {name} group is up to date, with {len(members)} account(s)")


def share_within_groups() -> None:
    if occ("config:app:get", *SHARING_SETTING, "--default-value=no").strip() == "yes":
        log_debug("Nextcloud already keeps sharing within a group")
        return
    occ("config:app:set", *SHARING_SETTING, "--value=yes")
    log("Nextcloud now lets people find and share with the members of their groups alone")


def main() -> None:
    if not pilib.container_is_running(CONTAINER):
        log_debug(f"{CONTAINER} is not running; no family to copy")
        return
    if not pilib.wait_for_health(CONTAINER):
        die(f"{CONTAINER} is not healthy; its families were not copied")
    try:
        families, whole = lldap_families()
    except CurlError as exc:
        die(f"LLDAP did not say who is in which family: {exc}")
    copy_families(families, whole)
    share_within_groups()


if __name__ == "__main__":
    main()
