#!/usr/bin/env python3
"""The groups scripts/lldap-bootstrap.py creates in LLDAP, and who it puts in
them: LLDAP's `admin` account in `admin` and `household` while they are empty,
nobody once they have a member, and never anyone in an `app-` group. LLDAP is a
stand-in on loopback, which refuses a call as the real one does: with a 200."""

import json
import sys

from testlib import JsonStub, check, exit_and_stderr, finish, load_script, serve

bootstrap = load_script("lldap-bootstrap.py")
pilib = sys.modules["pilib"]

PASSWORD, TOKEN = "rotated", "token"


class Lldap(JsonStub):
    """Its sign-in and its GraphQL API, over {group: members}."""

    groups, writes, refused = {}, [], ""

    def do_POST(self):
        request = json.loads(self.body())
        if self.path == "/auth/simple/login":
            accepted = request == {"username": "admin", "password": PASSWORD}
            self.answer(200 if accepted else 401, {"token": TOKEN} if accepted else "Authentication error")
        elif self.headers["Authorization"] != f"Bearer {TOKEN}":
            self.answer(401, "Unauthorized")
        else:
            self.answer(200, self.graphql(request["query"], request["variables"]))

    def graphql(self, query, variables):
        names = list(self.groups)
        if self.refused and self.refused in query:
            return {"data": None, "errors": [{"message": f"{self.refused} refused"}]}
        if "createGroup" in query:
            self.writes.append(f"create {variables['name']}")
            self.groups[variables["name"]] = []
            return {"data": {"createGroup": {"id": len(names), "users": []}}}
        if "addUserToGroup" in query:
            self.writes.append(f"add {variables['user']} to {names[variables['group']]}")
            self.groups[names[variables["group"]]].append(variables["user"])
            return {"data": {"addUserToGroup": {"ok": True}}}
        return {
            "data": {
                "groups": [
                    {"id": names.index(name), "displayName": name, "users": [{"id": user} for user in users]}
                    for name, users in self.groups.items()
                ]
            }
        }


def run(groups, refused=""):
    """main() on an LLDAP with these groups: its status, its messages, the
    writes it made and the groups it leaves."""
    Lldap.groups = {name: list(users) for name, users in groups.items()}
    Lldap.writes, Lldap.refused = [], refused
    status, messages = exit_and_stderr(bootstrap.main)
    return status, messages, Lldap.writes, Lldap.groups


def main():
    pilib.authelia_secret = {"ldap_password": PASSWORD}.get
    pilib.LLDAP = serve(Lldap)
    bootstrap.wait_for_health = lambda _container: True

    named = bootstrap.authelia_groups()
    apps = [name for name in named if name.startswith("app-")]
    check({"admin", "household", "app-chat", "app-immich", "app-nextcloud"} <= set(named), f"Authelia names: {named}")
    empty_apps = {name: [] for name in apps}

    status, _, writes, left = run({"lldap_admin": ["admin"]})
    created = {"admin": ["admin"], "household": ["admin"], **empty_apps}
    check(
        (status, left) == (0, {"lldap_admin": ["admin"], **created}),
        f"every missing group is created, with LLDAP's admin in admin and household alone: {status} {writes} {left}",
    )

    status, messages, writes, left = run(left)
    check((status, messages, writes) == (0, "", []), f"a second start does nothing: {status} {messages} {writes}")

    status, _, writes, _ = run({"admin": [], "household": [], "family": ["alice"], **empty_apps})
    check(
        (status, writes) == (0, ["add admin to admin", "add admin to household"]),
        f"an empty group gets LLDAP's admin, and no other group changes: {status} {writes}",
    )

    # LLDAP's admin taken out of both by hand, and an app- group with a member.
    status, _, writes, _ = run({"admin": ["alice"], "household": ["bob"], **empty_apps, apps[0]: ["carol"]})
    check((status, writes) == (0, []), f"a group with a member stays as it is: {status} {writes}")

    for refused in ("createGroup", "addUserToGroup"):
        status, messages, _, _ = run({}, refused)
        check(
            status == 1 and f"{refused} refused" in messages,
            f"the hook fails when LLDAP refuses {refused}, and says why: {status} {messages}",
        )

    pilib.authelia_secret = {"ldap_password": "outdated"}.get
    status, messages, writes, _ = run({})
    check(
        status == 1 and "401" in messages and writes == [],
        f"the hook fails when LLDAP refuses the sign-in: {status} {messages}",
    )

    finish()


if __name__ == "__main__":
    main()
