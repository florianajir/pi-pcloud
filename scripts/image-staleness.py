"""Flag the images the stack pins whose build is older than a threshold.

An image nobody rebuilds gets no Dependabot pull request, since there is no
newer tag to offer, and no news from the vulnerability scan either: Trivy sees
only the packages it can name, so a daemon compiled from source shows no CVE
however many its upstream has published. The build date is the one signal such
an image still gives. One that is a year old, and pinned to the newest tag
there is, means its upstream has stopped publishing.

Reads `<image>\\t<created>` lines, the `created` field of each image's config as
the vulnerability scan read it, and writes one SARIF run for code scanning: an
alert per image over the threshold, anchored on the `image:` line that pins it,
so it closes by itself once a bump or a replacement lands. A summary for the
run page goes to stdout.

Usage: image-staleness.py <max-age-days> <built.tsv> <out.sarif>
"""

import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULE_ID = "stale-image"

# Reproducible builds (ko, nix, distroless) stamp the epoch, or nothing at all.
# Neither is a date anyone built the image on, so neither is judged.
EARLIEST_REAL_BUILD = date(2000, 1, 1)


def build_date(created):
    """The day an image was built, or None when its config gives no real one."""
    try:
        day = date.fromisoformat(created[:10])
    except ValueError:
        return None
    return day if day >= EARLIEST_REAL_BUILD else None


def pinning_line(image, compose_files):
    """(path relative to the repository, line number) of the `image:` line."""
    for path in compose_files:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if line.strip() == f"image: {image}":
                return path.relative_to(ROOT).as_posix(), number
    return None


def sarif(max_age, stale):
    rule = {
        "id": RULE_ID,
        "name": "StaleImage",
        "shortDescription": {"text": f"Image not rebuilt in over {max_age} days"},
        "fullDescription": {
            "text": "The pinned image was built long ago. When no newer tag exists, its upstream has "
            "stopped publishing, and neither Dependabot nor the vulnerability scan will say so."
        },
        "help": {
            "text": "Check upstream for a newer release or a maintained fork, or replace the service. "
            "Dismiss the alert when the age is deliberate."
        },
        "defaultConfiguration": {"level": "warning"},
        "properties": {"tags": ["security", "maintainability"]},
    }
    results = [
        {
            "ruleId": RULE_ID,
            "ruleIndex": 0,
            "level": "warning",
            "message": {"text": f"{image} was built on {built} ({age} days ago)."},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": path},
                        "region": {"startLine": line},
                    }
                }
            ],
        }
        for image, built, age, (path, line) in stale
    ]
    return {
        "version": "2.1.0",
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "runs": [{"tool": {"driver": {"name": "image-staleness", "rules": [rule]}}, "results": results}],
    }


def main():
    if len(sys.argv) != 4 or not sys.argv[1].isdigit():
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    max_age = int(sys.argv[1])
    built_path, out_path = Path(sys.argv[2]), Path(sys.argv[3])

    compose_files = [ROOT / "compose.yaml", *sorted((ROOT / "compose").glob("*.yaml"))]
    today = date.today()
    findings = []
    stale = []
    undated = []
    dated = []
    for raw in built_path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        image, _, created = raw.partition("\t")
        built = build_date(created)
        if built is None:
            undated.append(image)
            continue
        age = (today - built).days
        dated.append((age, image, built))
        if age <= max_age:
            continue
        location = pinning_line(image, compose_files)
        if location is None:
            findings.append(f"{image} is in the render but no compose file has an `image: {image}` line")
            continue
        stale.append((image, built, age, location))

    # Nothing dated means the extraction broke, not that every image is fresh:
    # uploading that empty run would close every alert raised so far.
    if not dated:
        findings.append(f"no image in {built_path} has a build date")
    if findings:
        print("\n".join(findings), file=sys.stderr)
        return 1

    out_path.write_text(json.dumps(sarif(max_age, stale), indent=2) + "\n", encoding="utf-8")

    oldest_age, oldest_image, oldest_built = max(dated)
    print(f"## Images not rebuilt in over {max_age} days\n")
    if stale:
        print("| image | built | days |")
        print("|---|---|---:|")
        for image, built, age, _ in sorted(stale, key=lambda entry: -entry[2]):
            print(f"| {image} | {built} | {age} |")
    else:
        print(f"None. The oldest is {oldest_image}, built on {oldest_built} ({oldest_age} days ago).")
    if undated:
        print("\n### No build date in the image config\n")
        print("\n".join(f"- {image}" for image in sorted(undated)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
