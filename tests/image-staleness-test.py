"""Tests for scripts/image-staleness.py, which turns the image scan's build dates
into code scanning alerts.

The failures worth catching are silent: an alert anchored on the wrong line, a
reproducible build's epoch date read as fifty years of neglect, and an empty
run uploaded over the last one, which would close every alert it carried.
Nothing here touches the network; the images are real pins read out of the
compose files, so the anchoring is checked against the files it will search.
"""

import json
import re
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

from testlib import ROOT, check, finish

SCRIPT = ROOT / "scripts" / "image-staleness.py"
IMAGE_LINE = re.compile(r"^\s+image: (\S+)$")


def pinned_images():
    """[(image, path relative to the repository, line)], each image at its first `image:` line."""
    found = {}
    for path in sorted((ROOT / "compose").glob("*.yaml")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = IMAGE_LINE.match(line)
            if match:
                found.setdefault(match.group(1), (match.group(1), path.relative_to(ROOT).as_posix(), number))
    return list(found.values())


def run(max_age, rows):
    """(exit status, stdout, stderr, the SARIF document or None)."""
    with tempfile.TemporaryDirectory() as work:
        built = Path(work, "built.tsv")
        out = Path(work, "out.sarif")
        built.write_text("".join(f"{image}\t{created}\n" for image, created in rows), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(SCRIPT), str(max_age), str(built), str(out)],
            capture_output=True,
            text=True,
            check=False,
        )
        document = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
    return result.returncode, result.stdout, result.stderr, document


def days_ago(days, suffix="T12:00:00Z"):
    return f"{date.today() - timedelta(days=days)}{suffix}"


images = pinned_images()
check(len(images) >= 25, f"expected at least 25 pinned images in compose/, found {len(images)}")
(old_image, old_path, old_line), (fresh_image, _, _), (epoch_image, _, _), (blank_image, _, _) = images[:4]

code, stdout, stderr, document = run(
    365,
    [
        (old_image, days_ago(400)),
        (fresh_image, days_ago(10, "T08:30:15.123456789Z")),
        (epoch_image, "1970-01-01T00:00:00Z"),
        (blank_image, ""),
    ],
)
check(code == 0, f"a normal run should pass, got {code}: {stderr}")
results = document["runs"][0]["results"] if document else []
rules = document["runs"][0]["tool"]["driver"]["rules"] if document else []
check(len(results) == 1, f"only the image over the threshold is an alert, got {len(results)}")
if results:
    location = results[0]["locations"][0]["physicalLocation"]
    check(location["artifactLocation"]["uri"] == old_path, f"the alert names {old_path}: {location}")
    check(location["region"]["startLine"] == old_line, f"the alert points at line {old_line}: {location}")
    check(rules[results[0]["ruleIndex"]]["id"] == results[0]["ruleId"], "ruleIndex resolves to the result's rule")
    check(old_image in results[0]["message"]["text"], "the message names the image")
check(old_image in stdout, "the summary lists the stale image")
check(epoch_image in stdout and blank_image in stdout, "an epoch or missing date is listed as undated")
check(fresh_image not in stdout, "a fresh image is not listed")

code, stdout, _, document = run(365, [(fresh_image, days_ago(10))])
check(code == 0 and document is not None, "a stack with nothing stale still uploads a run")
check(document is not None and document["runs"][0]["results"] == [], "and that run is empty, closing old alerts")
check(f"The oldest is {fresh_image}" in stdout, "the summary still names the oldest image")

code, _, stderr, document = run(365, [("example.invalid/nobody:1", days_ago(400)), (fresh_image, days_ago(10))])
check(code == 1 and document is None, "an image no compose file pins is refused, and nothing is written")
check("example.invalid/nobody:1" in stderr, "the refusal names the image")

code, _, stderr, document = run(365, [(epoch_image, "1970-01-01T00:00:00Z"), (blank_image, "")])
check(code == 1 and document is None, "a run where no image has a date is refused rather than uploaded empty")
check("no image" in stderr, f"the refusal says why: {stderr}")

finish()
