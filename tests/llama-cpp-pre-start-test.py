#!/usr/bin/env python3
"""scripts/llama-cpp-pre-start.sh and config/llama-cpp/fetch-models.sh: a start
that has the pinned models makes no request, and no model reaches llama-cpp
without its checksum. Real curl against a loopback stand-in for the model host,
files of a few bytes; a stub `docker` runs the fetch script on a directory
instead of the volume."""

import hashlib
import os
import re
import shutil
import tempfile
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from testlib import ROOT, check, finish, run_sh, serve

FETCH_SCRIPT = "config/llama-cpp/fetch-models.sh"
TABLE = re.compile(r'(?<=^DOWNLOADS=")\n.*?\n(?=")', re.MULTILINE | re.DOTALL)
DOCKER = """#!/bin/sh
printf '%s\\n' "$1 $2" >>"$WORK/calls"
case "$1 $2" in
    "compose config") echo '{"services":{"llama-cpp":{"image":"llama-stub"}}}' ;;
    "volume inspect") [ -d "$WORK/volume" ] ;;
    "volume create") mkdir "$WORK/volume" ;;
    "run --rm") MODELS_DIR="$WORK/volume" sh "$WORK/config/llama-cpp/fetch-models.sh" ;;
esac
"""


class ModelHost(BaseHTTPRequestHandler):
    """Serves `files` by path, ranges included, and records each request. A path
    in `cut` closes the connection after that many bytes."""

    files: dict[str, bytes] = {}
    cut: dict[str, int] = {}
    requests: list[tuple[str, str | None]] = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        wanted = self.headers["Range"]
        self.requests.append((self.path, wanted))
        content = self.files.get(self.path)
        if content is None:
            self.send_error(404)
            return
        start = int(wanted.removeprefix("bytes=").rstrip("-")) if wanted else 0
        if wanted and start >= len(content):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{len(content)}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(206 if wanted else 200)
        self.send_header("Content-Length", str(len(content) - start))
        if wanted:
            self.send_header("Content-Range", f"bytes {start}-{len(content) - 1}/{len(content)}")
        self.end_headers()
        self.wfile.write(content[start : self.cut.get(self.path)])


class Install:
    """A project directory with the two scripts, and the models it pins."""

    def __init__(self, host, work):
        self.host = host
        self.work = work
        self.volume = self.work / "volume"
        for name in ("scripts/lib.sh", "scripts/llama-cpp-pre-start.sh", FETCH_SCRIPT):
            (self.work / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, self.work / name)
        stub = self.work / "bin/docker"
        stub.parent.mkdir()
        stub.write_text(DOCKER, encoding="utf-8")
        stub.chmod(0o755)

    def pin(self, **models):
        """Pins <name>.gguf to the bytes given, at a url of its own for each content."""
        rows = []
        for name, content in models.items():
            sha256 = hashlib.sha256(content).hexdigest()
            path = f"/{name}/resolve/{sha256[:8]}/{name}.gguf"
            ModelHost.files[path] = content
            rows.append(f"{name}.gguf|{sha256}|{self.host}{path}")
        script = self.work / FETCH_SCRIPT
        table = "\n" + "\n".join(rows) + "\n"
        script.write_text(TABLE.sub(lambda _: table, script.read_text(encoding="utf-8")), encoding="utf-8")
        return [row.rsplit(self.host, 1)[1] for row in rows]

    def start(self):
        """One run of the hook: its status, its messages, its requests and its docker calls."""
        ModelHost.requests.clear()
        (self.work / "calls").write_text("", encoding="utf-8")
        path = f"{self.work / 'bin'}:{os.environ['PATH']}"
        run = run_sh(self.work, str(self.work / "scripts/llama-cpp-pre-start.sh"), WORK=str(self.work), PATH=path)
        calls = (self.work / "calls").read_text(encoding="utf-8").splitlines()
        return run.returncode, run.stderr, list(ModelHost.requests), calls

    def models(self):
        return {path.stem: path.read_bytes() for path in sorted(self.volume.glob("*.gguf"))}

    def state(self):
        return {path.name: (path.stat().st_ino, path.stat().st_mtime_ns) for path in self.volume.iterdir()}

    def leftovers(self):
        return [path.name for path in self.volume.glob("*.part")]


def check_pins():
    table = TABLE.search((ROOT / FETCH_SCRIPT).read_text(encoding="utf-8"))
    rows = table[0].split() if table else []
    check(bool(rows), "fetch-models.sh lists its models in DOWNLOADS")
    for row in rows:
        check(
            re.fullmatch(r"[^|/]+\.gguf\|[0-9a-f]{64}\|https://[^|]+/resolve/[0-9a-f]{40}/[^|]+", row) is not None,
            f"a model is pinned to a commit and a checksum: {row}",
        )


def check_starts(install):
    weights, head = b"weights-1" * 1000, b"head"
    install.pin(weights=weights, head=head)
    status, log, requests, calls = install.start()
    check(status == 0 and len(requests) == 2, f"a fresh install downloads each model once: {status} {requests} {log}")
    check(install.models() == {"weights": weights, "head": head}, "  whole, under the name the table gives")
    check("volume create" in calls, f"  in a volume made for them: {calls}")

    before = install.state()
    status, log, requests, calls = install.start()
    check(status == 0 and requests == [], f"the next start asks the model host nothing: {status} {requests}")
    check(install.state() == before, "  writes nothing")
    check(log == "", f"  reports nothing: {log}")
    check(not {"volume create", "pull -q"} & set(calls), f"  and neither makes a volume nor pulls an image: {calls}")

    for record in install.volume.glob("*.checked"):
        record.unlink()
    status, _, requests, _ = install.start()
    check(status == 0 and requests == [], f"models no start has checked yet are not downloaded again: {requests}")
    check(install.state().keys() == before.keys(), f"  and are remembered: {sorted(install.state())}")

    (install.volume / "weights.gguf").write_bytes(weights[:-1])
    status, _, requests, _ = install.start()
    check(status == 0 and len(requests) == 1, f"a model cut short is downloaded again: {status} {requests}")
    check(install.models()["weights"] == weights, "  whole")


def check_interrupted(install):
    weights = b"0123456789" * 1000
    [path] = install.pin(weights=weights)
    ModelHost.cut[path] = 4000
    status, log, _, _ = install.start()
    check(status != 0 and install.models() == {}, f"a truncated download fails the hook, unused: {status} {log}")
    del ModelHost.cut[path]
    status, _, requests, _ = install.start()
    check(requests == [(path, "bytes=4000-")], f"  the next start resumes it: {requests}")
    check(status == 0 and install.models() == {"weights": weights}, f"  to the whole file: {status}")
    check(install.leftovers() == [], f"  and leaves no partial file: {install.leftovers()}")

    part = install.volume / f"weights.gguf.{hashlib.sha256(weights).hexdigest()}.part"
    (install.volume / "weights.gguf").rename(part)
    status, log, _, _ = install.start()
    check(
        status == 0 and install.models() == {"weights": weights},
        f"a download cut off right before its check is used: {status} {log}",
    )

    (install.volume / "weights.gguf").unlink()
    part.write_bytes(weights[::-1])
    install.start()
    status, log, _, _ = install.start()
    check(
        status == 0 and install.models() == {"weights": weights},
        f"a damaged one is started over: {status} {log}",
    )


def check_upgrade(install):
    old, new = b"revision-1" * 1000, b"revision-2" * 1000
    install.pin(weights=old)
    install.start()

    [path] = install.pin(weights=new)
    del ModelHost.files[path]
    status, log, _, _ = install.start()
    check(status == 0 and install.models() == {"weights": old}, f"a new pin out of reach keeps the old model: {status}")
    check("WARNING" in log, f"  and says so: {log}")

    ModelHost.files[path] = new
    ModelHost.cut[path] = 4000
    install.start()
    check(install.models() == {"weights": old}, "  as does one that stops halfway")
    del ModelHost.cut[path]

    newer = b"revision-3" * 1000
    install.pin(weights=newer)
    status, _, requests, _ = install.start()
    check([wanted for _, wanted in requests] == [None], f"a partial of another revision is not resumed: {requests}")
    check(
        status == 0 and install.models() == {"weights": newer},
        f"a new pin replaces a model of the same size: {status}",
    )
    check(install.leftovers() == [], f"  with no partial file left: {install.leftovers()}")

    [path] = install.pin(weights=new)
    ModelHost.files[path] = b"something else"
    status, log, _, _ = install.start()
    check(status != 0 and "checksum" in log, f"a file the pin does not name fails the hook: {status} {log}")
    check(install.models() == {"weights": newer}, "  and is not used")
    check(install.leftovers() == [], f"  nor resumed: {install.leftovers()}")


def main():
    host = serve(ModelHost)
    check_pins()
    with tempfile.TemporaryDirectory() as work:
        for checks in (check_starts, check_interrupted, check_upgrade):
            checks(Install(host, Path(work) / checks.__name__))
    finish()


if __name__ == "__main__":
    main()
