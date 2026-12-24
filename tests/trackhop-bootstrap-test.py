#!/usr/bin/env python3
"""What scripts/trackhop-bootstrap.py asks of Trackhop and writes to it. A
stand-in holds each person's settings and answers the commands run in its
container, each of which starts a Java process there."""

import json
from subprocess import CompletedProcess

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("trackhop-bootstrap.py")
bootstrap.wait_for_health = lambda _container: True
bootstrap.service_enabled = lambda service: service == "lidarr"
bootstrap.lidarr_api_key = lambda: "lidarr-key"
bootstrap.people = lambda: ["alice", "bob"]


class Trackhop:
    """The settings by person, the admin's under "", and what the hook ran."""

    def __init__(self, refused=()):
        self.settings = {person: {"updatesCheck": True, "lidarrApiKeySet": False} for person in ("", "alice", "bob")}
        self.refused = refused
        self.reads = []
        self.writes = []
        self.argv = []

    def docker(self, _exec, _stdin, _container, *command, input="", timeout=None):
        self.argv.extend(command)
        if command[0] == "cat":
            person = command[1].removeprefix("/data").removeprefix("/users/").removesuffix("cli.json").strip("/")
            return self.answer({"url": "http://trackhop", "key": person})
        if command[0] == "curl":
            options = dict(line.split(" = ", 1) for line in input.splitlines() if not line.startswith("header"))
            person = input.split("Bearer ", 1)[1].split('"', 1)[0]
            saved = json.loads(json.loads(options["data-raw"]))
            self.writes.append((person, saved))
            self.settings[person].update(lidarrUrl=saved["lidarrUrl"], lidarrApiKeySet=True)
            return self.answer({})
        person = command[3] if command[2] == "--user" else ""
        if person in self.refused:
            return CompletedProcess(command, bootstrap.REFUSED, "", "The API is off")
        if command[-1] == "settings":
            self.reads.append(person)
            return self.answer(self.settings[person])
        name, value = command[-2:]
        self.writes.append((person, {name: json.loads(value)}))
        self.settings[person][name] = json.loads(value)
        return self.answer({})

    @staticmethod
    def answer(body):
        return CompletedProcess([], 0, json.dumps(body), "")


def run(trackhop):
    trackhop.reads, trackhop.writes, trackhop.argv = [], [], []
    bootstrap.pilib.docker = trackhop.docker
    return exit_and_stderr(bootstrap.main)


def main():
    link = {"lidarrUrl": bootstrap.LIDARR, "lidarrApiKey": "lidarr-key"}
    trackhop = Trackhop()
    status, _ = run(trackhop)
    check(
        status == 0
        and trackhop.writes == [("", {"updatesCheck": False}), ("", link), ("alice", link), ("bob", link)],
        f"a first start turns the update check off and links everyone to Lidarr: {status} {trackhop.writes}",
    )
    check(not any("lidarr-key" in arg for arg in trackhop.argv), "  the key on no command line")

    status, log = run(trackhop)
    check(status == 0 and trackhop.writes == [], f"the next start writes nothing: {status} {trackhop.writes}")
    check(trackhop.reads == ["", "alice", "bob"], f"  and reads each person's settings once: {trackhop.reads}")
    check(log == "", f"  and reports nothing: {log}")

    trackhop.settings["alice"]["lidarrUrl"] = "http://elsewhere"
    status, _ = run(trackhop)
    check(trackhop.writes == [("alice", link)], f"a link that drifted is saved again, alone: {trackhop.writes}")

    trackhop = Trackhop(refused=("alice",))
    status, log = run(trackhop)
    check(
        status == 0 and trackhop.writes[-1] == ("bob", link) and "alice" in log,
        f"someone whose Trackhop takes no command is named, the others linked: {status} {trackhop.writes} {log}",
    )

    status, _ = run(Trackhop(refused=("",)))
    check(status == 1, f"an admin's Trackhop that refuses fails the hook: {status}")

    finish()


if __name__ == "__main__":
    main()
