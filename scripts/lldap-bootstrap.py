#!/usr/bin/env python3
"""Post-start for LLDAP: the `admin` group, which Authelia asks for on every
admin tool, LLDAP's own page included. Without it nobody could open that page
to create it.

LLDAP's own `admin` account joins the group only while it is empty, so whoever
is added or removed by hand stays so. Not the image's bootstrap.sh, which clears
every field its user files leave out.

A post-start hook (scripts/run-hooks.sh). Idempotent.
"""

from pilib import (
    ADMIN_GROUP,
    LLDAP_ADMIN,
    CurlError,
    die,
    lldap_graphql,
    lldap_sign_in,
    log,
    log_debug,
    wait_for_health,
)

CONTAINER = "pi-lldap"
READ_GROUPS = "{ groups { id displayName users { id } } }"
CREATE_GROUP = "mutation($name: String!) { createGroup(name: $name) { id users { id } } }"
ADD_MEMBER = "mutation($user: String!, $group: Int!) { addUserToGroup(userId: $user, groupId: $group) { ok } }"


def ensure_admin_group() -> None:
    token = lldap_sign_in()
    groups = lldap_graphql(token, READ_GROUPS)["groups"]
    group = next((group for group in groups if group["displayName"] == ADMIN_GROUP), None)
    if group is None:
        group = lldap_graphql(token, CREATE_GROUP, name=ADMIN_GROUP)["createGroup"]
        log(f"Created LLDAP's {ADMIN_GROUP} group")
    if group["users"]:
        log_debug(f"LLDAP's {ADMIN_GROUP} group has {len(group['users'])} member(s)")
        return
    lldap_graphql(token, ADD_MEMBER, user=LLDAP_ADMIN, group=group["id"])
    log(f"Added the account {LLDAP_ADMIN} to LLDAP's {ADMIN_GROUP} group, which had no member")


def main() -> None:
    if not wait_for_health(CONTAINER):
        die("LLDAP did not become healthy")
    try:
        ensure_admin_group()
    except CurlError as exc:
        die(f"LLDAP did not let {LLDAP_ADMIN} set up the {ADMIN_GROUP} group: {exc}")


if __name__ == "__main__":
    main()
