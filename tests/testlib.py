"""What the Python suites share, as tests/testlib.sh does for the shell ones.

A suite run as `python3 tests/<suite>.py` has tests/ on its path, so it can
`from testlib import check, finish`, then end with finish(), whose exit status
is the suite's.
"""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUITE = Path(sys.argv[0]).stem

_passed = 0
_failed = 0


def check(condition, message):
    """Count one assertion, printing its message when it fails."""
    global _passed, _failed
    if condition:
        _passed += 1
    else:
        _failed += 1
        print(f"  FAIL {message}")


def finish():
    print(f"{SUITE}: {_passed} passed, {_failed} failed")
    if _failed:
        sys.exit(1)


def exit_and_stderr(function):
    """function() run to its end or to sys.exit: (exit status, what it wrote to stderr)."""
    stderr = io.StringIO()
    code = 0
    with contextlib.redirect_stderr(stderr):
        try:
            function()
        except SystemExit as error:
            code = error.code or 0
    return code, stderr.getvalue()


def load_script(name):
    """scripts/<name> as a module, though its file name is not an identifier.
    scripts/ goes on the path first, for the pilib it imports."""
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(Path(name).stem.replace("-", "_"), ROOT / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def labels_of(service):
    """A rendered service's labels as a dict, in either form compose writes them."""
    labels = service.get("labels") or {}
    if isinstance(labels, list):
        return dict(item.split("=", 1) for item in labels if "=" in item)
    return labels


def docker(*args, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def rendered_compose(profiles):
    """compose.yaml as compose reads it for <profiles>, values of the env_files left out."""
    compose = ["docker", "compose", "--env-file", "/dev/null", "-f", str(ROOT / "compose.yaml")]
    rendered = subprocess.run(
        [*compose, "config", "--format", "json", "--no-env-resolution"],
        env={**os.environ, "COMPOSE_PROFILES": profiles, "DATA_LOCATION": f"/nonexistent/{SUITE}"},
        capture_output=True,
        text=True,
    )
    try:
        return json.loads(rendered.stdout)
    except json.JSONDecodeError:
        sys.exit(f"{SUITE}: could not render compose.yaml for {profiles}")


def pinned_image(service, override):
    """The image compose.yaml pins for <service>, unless $<override> names one."""
    image = os.environ.get(override, "")
    if image:
        return image
    try:
        return rendered_compose(service)["services"][service]["image"]
    except KeyError:
        sys.exit(f"{SUITE}: could not read the {service} image from compose.yaml")


def ensure_image(image):
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0:
        return
    print(f"pulling {image}")
    if subprocess.run(["docker", "pull", "-q", image], capture_output=True).returncode != 0:
        sys.exit(f"{SUITE}: could not pull {image}")
