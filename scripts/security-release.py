#!/usr/bin/env python3
"""Print the vulnerabilities that a Dependabot image bump says it fixes.

GitHub raises no security update for a Docker image, so nothing marks the bump
that carries a fix. What does is the CVE or GHSA identifiers in upstream's release
notes: those Dependabot copied into the pull request, else those of the GitHub
repository that the image names as its source. Prints nothing when no note cites
one or none can be read, and the bump then waits like any other.

Usage: security-release.py <pull-request-url>
"""

import json
import re
import subprocess
import sys

ADVISORY = re.compile(r"\b(?:CVE-\d{4}-\d{4,}|GHSA(?:-[23456789cfghjmpqrvwx]{4}){3})\b")
PIN = re.compile(r'^([+-])\s*(?:image:|FROM(?:\s+--platform=\S+)?)\s+"?([^\s"@]+):([^\s"@:/]+)', re.MULTILINE)
REPOSITORY = re.compile(r"github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?(?:[/#?].*)?$")
SOURCE_LABEL = "org.opencontainers.image.source"
TIMEOUT_S = 60


def output_of(*command):
    return subprocess.run(command, capture_output=True, text=True, check=True, timeout=TIMEOUT_S).stdout


def advisories(text):
    return set(ADVISORY.findall(text))


def bumps(diff):
    """[(image, tag before, tag after)]."""
    tags = {}
    for sign, image, tag in PIN.findall(diff):
        tags.setdefault(image, {})[sign] = tag
    return [(image, pair["-"], pair["+"]) for image, pair in tags.items() if len(pair) == 2]


def notes_between(releases, before, after):
    """The notes of <after> and of what came out since <before>, <releases> being
    newest first; of <after> alone when <before> has no release."""

    def place(tag):
        # `v2.39.0` and `server-v2.39.0` are both 2.39.0, `12.39.0` is not.
        version = re.compile(rf"(?:^|[^\d.]){re.escape(tag.removeprefix('v'))}$")
        return next((at for at, release in enumerate(releases) if version.search(release["tag_name"])), None)

    newest, oldest = place(after), place(before)
    if newest is None:
        return ""
    end = oldest if oldest is not None and oldest > newest else newest + 1
    return "\n".join(release["body"] or "" for release in releases[newest:end])


def source_repository(image):
    """The <owner>/<name> on GitHub that <image> says it was built from, or None."""
    platforms = json.loads(output_of("docker", "buildx", "imagetools", "inspect", image, "--format", "{{json .Image}}"))
    config = platforms.get("linux/arm64", platforms)
    match = REPOSITORY.search(((config.get("config") or {}).get("Labels") or {}).get(SOURCE_LABEL, ""))
    return match[1] if match else None


def fixed_by(pull_request):
    found = advisories(json.loads(output_of("gh", "pr", "view", pull_request, "--json", "body"))["body"])
    if found:
        return found
    for image, before, after in bumps(output_of("gh", "pr", "diff", pull_request)):
        repository = source_repository(f"{image}:{after}")
        if repository:
            releases = json.loads(output_of("gh", "api", f"repos/{repository}/releases?per_page=100"))
            found |= advisories(notes_between(releases, before, after))
    return found


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__.splitlines()[-1])
    try:
        print(" ".join(sorted(fixed_by(sys.argv[1]))))
    except (subprocess.SubprocessError, json.JSONDecodeError) as error:
        print(f"Cannot read the release notes: {error} {getattr(error, 'stderr', None) or ''}", file=sys.stderr)


if __name__ == "__main__":
    main()
