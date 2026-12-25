#!/usr/bin/env python3
"""Post-start for LLDAP: every group Authelia's template names. Without `admin`,
which it asks for on LLDAP's own page, nobody could open that page to create it.

LLDAP's own `admin` account joins `admin` and `household` only while they are
empty, so whoever is added or removed by hand stays so. Not the image's
bootstrap.sh, which clears every field its user files leave out.

A post-start hook (scripts/run-hooks.sh). Idempotent.
"""

import re

from pilib import (
    ADMIN_GROUP,
    HOUSEHOLD_GROUP,
    LLDAP_ADMIN,
    PROJECT_DIR,
    CurlError,
    die,
    lldap_graphql,
    lldap_sign_in,
    log,
    log_debug,
    wait_for_health,
)

CONTAINER = "pi-lldap"
NEVER_EMPTY = (ADMIN_GROUP, HOUSEHOLD_GROUP)
AUTHELIA_TEMPLATE = PROJECT_DIR / "config/authelia/configuration.yml.template"
READ_GROUPS = "{ groups { id displayName users { id } } }"
CREATE_GROUP = "mutation($name: String!) { createGroup(name: $name) { id users { id } } }"
ADD_MEMBER = "mutation($user: String!, $group: Int!) { addUserToGroup(userId: $user, groupId: $group) { ok } }"


def authelia_groups() -> list[str]:
    template = AUTHELIA_TEMPLATE.read_text(encoding="utf-8")
    return sorted(set(re.findall(r"\bgroup:([a-z0-9-]+)", template)))


def ensure_groups() -> None:
    token = lldap_sign_in()
    groups = {group["displayName"]: group for group in lldap_graphql(token, READ_GROUPS)["groups"]}
    for name in authelia_groups():
        group = groups.get(name)
        if group is None:
            group = lldap_graphql(token, CREATE_GROUP, name=name)["createGroup"]
            log(f"Created LLDAP's {name} group")
        if name not in NEVER_EMPTY:
            continue
        if group["users"]:
            log_debug(f"LLDAP's {name} group has {len(group['users'])} member(s)")
            continue
        lldap_graphql(token, ADD_MEMBER, user=LLDAP_ADMIN, group=group["id"])
        log(f"Added the account {LLDAP_ADMIN} to LLDAP's {name} group, which had no member")


def main() -> None:
    if not wait_for_health(CONTAINER):
        die("LLDAP did not become healthy")
    try:
        ensure_groups()
    except CurlError as exc:
        die(f"LLDAP did not let {LLDAP_ADMIN} set up its groups: {exc}")


if __name__ == "__main__":
    main()
