#!/usr/bin/env python3
"""What scripts/security-release.py takes for a security fix. A fix it misses waits
four days more; one it makes up merges a minor bump without that wait. `gh` and
the registry are replaced by canned answers."""

import json
import subprocess

from testlib import check, finish, load_script

script = load_script("security-release.py")

GHSA, CVE = "GHSA-p5hf-29w6-882v", "CVE-2026-12345"
DIFF = """\
-    image: binwiederhier/ntfy:v2.38.4@sha256:aaaa
+    image: binwiederhier/ntfy:v2.39.0@sha256:bbbb
"""
RELEASES = [
    {"tag_name": "v2.40.0", "body": "CVE-2026-99999, not in this bump"},
    {"tag_name": "v12.39.0", "body": "CVE-2026-88888, another product"},
    {"tag_name": "v2.39.0", "body": None},
    {"tag_name": "v2.38.5", "body": f"Fixes {GHSA}"},
    {"tag_name": "v2.38.4", "body": "CVE-2026-77777, already running"},
]
SOURCE = {script.SOURCE_LABEL: "https://github.com/binwiederhier/ntfy.git"}


def found(body="", labels=SOURCE, releases=RELEASES):
    def output_of(*command):
        match command[:3]:
            case ("gh", "pr", "view"):
                return json.dumps({"body": body})
            case ("gh", "pr", "diff"):
                return DIFF
            case ("gh", "api", "repos/binwiederhier/ntfy/releases?per_page=100"):
                return json.dumps(releases)
            case ("docker", "buildx", "imagetools"):
                return json.dumps({"linux/arm64": {"config": {"Labels": labels}}})
        raise subprocess.CalledProcessError(1, command)

    script.output_of = output_of
    return script.fixed_by("https://github.com/o/r/pull/1")


check(found(body=f"Fixes {CVE} and {GHSA}") == {CVE, GHSA}, "identifiers in the pull request are found")
check(found(body="about-dependabot-security-updates, no vulnerability") == found(), "words alone are not a fix")
seen = found(releases=RELEASES[:1] + RELEASES[2:3] + RELEASES[4:])
check(seen == set(), f"nor are the releases before and after the bump: {seen}")
check(found() == {GHSA}, f"a fix in a version that the bump skips over counts: {found()}")
check(found(labels=None) == set(), "an image that names no source is left to wait")

place = script.notes_between([{"tag_name": "server-v2.5.0", "body": CVE}], "2.4.6", "2.5.0")
check(place == CVE, "a tag with a prefix is recognized, and the old one may have no release")

dockerfile = "-FROM --platform=$BUILDPLATFORM python:3.13-slim\n+FROM --platform=$BUILDPLATFORM python:3.14-slim\n"
check(script.bumps(DIFF) == [("binwiederhier/ntfy", "v2.38.4", "v2.39.0")], "a Compose pin is read")
check(script.bumps(dockerfile) == [("python", "3.13-slim", "3.14-slim")], "and a Dockerfile's")

finish()
