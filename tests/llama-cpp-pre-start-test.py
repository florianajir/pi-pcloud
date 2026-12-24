#!/usr/bin/env python3
"""scripts/llama-cpp-pre-start.sh and config/llama-cpp/fetch-models.sh: a start
that has the pinned models makes no request, and no model reaches llama-cpp
without its checksum. Real curl against a loopback stand-in for the model host,
files of a few bytes; a stub `docker` runs the fetch script on a directory
instead of the volume."""

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import ClassVar

from testlib import ROOT, JsonStub, check, finish, run_sh, serve, shell_value

FETCH_SCRIPT = ROOT / "config/llama-cpp/fetch-models.sh"
PINS = shell_value(f"../{FETCH_SCRIPT.relative_to(ROOT)}", "DOWNLOADS")
DOCKER = """#!/bin/sh
printf '%s\\n' "$1 $2" >>"$WORK/calls"
case "$1 $2" in
    "compose config") echo '{"services":{"llama-cpp":{"image":"llama-stub"}}}' ;;
    "volume inspect") [ -d "$WORK/volume" ] ;;
    "volume create") mkdir "$WORK/volume" ;;
    "run --rm") MODELS_DIR="$WORK/volume" sh "$WORK/fetch-models.sh" ;;
esac
"""


class ModelHost(JsonStub):
    """Serves `files` by path, ranges included, and records each request. A path
    in `cut` closes the connection after that many bytes, one in `refused` gets
    that status, one in `oversized` is said to have more bytes than any disk."""

    files: ClassVar = {}
    cut: ClassVar = {}
    refused: ClassVar = {}
    oversized: ClassVar = set()
    requests: ClassVar = []

    def do_GET(self):
        wanted = self.headers["Range"]
        self.requests.append((self.path, wanted))
        if self.path in self.refused:
            self.send_error(self.refused[self.path])
            return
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
        self.send_header("Content-Length", str(1 << 60 if self.path in self.oversized else len(content) - start))
        if wanted:
            self.send_header("Content-Range", f"bytes {start}-{len(content) - 1}/{len(content)}")
        self.end_headers()
        self.wfile.write(content[start : self.cut.get(self.path)])


class Install:
    """A volume, and a copy of the fetch script that pins the models of the test."""

    def __init__(self, host, work):
        self.host = host
        self.work = work
        self.volume = self.work / "volume"
        stub = self.work / "bin/docker"
        stub.parent.mkdir(parents=True)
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
        script = FETCH_SCRIPT.read_text(encoding="utf-8").replace(PINS, "\n".join(rows))
        (self.work / "fetch-models.sh").write_text(script, encoding="utf-8")
        return [row.rsplit(self.host, 1)[1] for row in rows]

    def start(self):
        """One run of the hook: its status, its messages, its requests and its docker calls."""
        ModelHost.requests.clear()
        (self.work / "calls").write_text("", encoding="utf-8")
        path = f"{self.work / 'bin'}:{os.environ['PATH']}"
        run = run_sh(self.work, str(ROOT / "scripts/llama-cpp-pre-start.sh"), WORK=str(self.work), PATH=path)
        calls = (self.work / "calls").read_text(encoding="utf-8").splitlines()
        return run.returncode, run.stderr, list(ModelHost.requests), calls

    def models(self):
        return {path.stem: path.read_bytes() for path in sorted(self.volume.glob("*.gguf"))}

    def state(self):
        return {path.name: (path.stat().st_ino, path.stat().st_mtime_ns) for path in self.volume.iterdir()}

    def leftovers(self):
        return [path.name for path in self.volume.glob("*.part")]


def check_pins():
    rows = PINS.split()
    check(bool(rows), "fetch-models.sh lists its models in DOWNLOADS")
    for row in rows:
        check(
            re.fullmatch(r"[^|/]+\.gguf\|[0-9a-f]{64}\|https://[^|]+/resolve/[0-9a-f]{40}/[^|]+", row) is not None,
            f"a model is pinned to a commit and a checksum: {row}",
        )


def check_starts(install):
    weights, head = b"weights-1" * 1000, b"head"
    [path, _] = install.pin(weights=weights, head=head)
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

    (install.volume / "weights.gguf.checked").write_text("", encoding="utf-8")
    status, _, requests, _ = install.start()
    check(status == 0 and requests == [], f"nor is one whose record was left empty: {requests}")

    record = install.volume / "weights.gguf.checked"
    record.unlink()
    record.symlink_to("/nonexistent/record")
    status, log, requests, _ = install.start()
    check(status == 0 and requests == [], f"a record that cannot be written does not stop the start: {status} {log}")
    record.unlink()
    install.start()

    (install.volume / "weights.gguf").write_bytes(weights[:-1])
    ModelHost.refused[path] = 403
    status, log, _, _ = install.start()
    check(status != 0 and "keeps" not in log, f"a model cut short is not kept as a usable one: {status} {log}")
    check("weights" not in install.models(), "  nor holds the room its replacement needs")
    del ModelHost.refused[path]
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
    # Not a 5xx, which curl would retry for seconds.
    ModelHost.refused[path] = 403
    status, _, _, _ = install.start()
    check(status != 0 and len(install.leftovers()) == 1, f"  a host that refuses keeps the partial: {status}")
    del ModelHost.refused[path]
    status, _, requests, _ = install.start()
    check(requests == [(path, "bytes=4000-")], f"  the next start resumes it: {requests}")
    check(status == 0 and install.models() == {"weights": weights}, f"  to the whole file: {status}")
    check(install.leftovers() == [], f"  and leaves no partial file: {install.leftovers()}")

    part = install.volume / f"weights.gguf.{hashlib.sha256(weights).hexdigest()}.part"
    for state, content, wanted in (
        ("whole", weights, ["bytes=10000-"]),
        ("damaged", weights[::-1], ["bytes=10000-", None]),
        ("damaged and unfinished", weights[3999::-1], ["bytes=4000-", None]),
    ):
        (install.volume / "weights.gguf").unlink(missing_ok=True)
        part.write_bytes(content)
        status, log, requests, _ = install.start()
        check(
            status == 0 and install.models() == {"weights": weights},
            f"a partial that is {state} does not fail the start: {status} {log}",
        )
        check([ranges for _, ranges in requests] == wanted, f"  nor costs more than it must: {requests}")

    (install.volume / "weights.gguf").unlink(missing_ok=True)
    part.write_bytes(weights[:4000])
    ModelHost.files[path] = b"something else" * 1000
    status, _, requests, _ = install.start()
    check(status != 0 and len(requests) == 2, f"a download is started over once at most: {status} {requests}")


def check_upgrade(install):
    old, new = b"revision-1" * 1000, b"revision-2" * 1000
    install.pin(weights=old)
    install.start()

    [path] = install.pin(weights=new)
    del ModelHost.files[path]
    status, log, _, _ = install.start()
    check(status == 0 and install.models() == {"weights": old}, f"a new pin out of reach keeps the old model: {status}")
    check("WARNING" in log and "weights.gguf" in log, f"  and says so: {log}")

    ModelHost.files[path] = new
    ModelHost.cut[path] = 4000
    install.start()
    check(install.models() == {"weights": old}, "  as does one that stops halfway")
    del ModelHost.cut[path]

    [part] = install.volume.glob("*.part")
    part.unlink()
    part.symlink_to("/dev/full")
    status, log, _, _ = install.start()
    check(status == 0 and install.models() == {"weights": old}, f"  or fills the disk: {status} {log}")
    check(install.leftovers() == [], f"  which it gives back: {install.leftovers()}")

    ModelHost.oversized.add(path)
    status, log, _, _ = install.start()
    check(status == 0 and install.models() == {"weights": old}, f"  or has no room: {status} {log}")
    check(install.leftovers() == [], f"  of which it writes nothing: {install.leftovers()}")
    ModelHost.oversized.clear()

    record = install.volume / "weights.gguf.checked"
    kept_record = record.read_bytes()
    ModelHost.refused[path] = 403
    record.unlink()
    status, _, _, _ = install.start()
    check(status == 0, f"an old model that was never checked is kept too: {status}")
    record.write_bytes(kept_record)
    (install.volume / "weights.gguf").write_bytes(old[:100])
    status, log, _, _ = install.start()
    check(status != 0 and "keeps" not in log, f"but not one cut short: {status} {log}")
    (install.volume / "weights.gguf").write_bytes(old)
    del ModelHost.refused[path]

    newer = b"revision-3" * 1000
    ModelHost.cut[path] = 4000
    install.start()
    install.pin(weights=old)
    status, _, requests, _ = install.start()
    check(status == 0 and requests == [], f"  and a pin put back to the old model asks for nothing: {requests}")
    check(install.leftovers() == [], f"  nor leaves the partial of the other: {install.leftovers()}")

    install.pin(weights=new)
    install.start()
    del ModelHost.cut[path]
    [newer_path] = install.pin(weights=newer)
    ModelHost.refused[newer_path] = 403
    install.start()
    check(install.leftovers() == [], f"a partial of another revision takes this one no room: {install.leftovers()}")
    del ModelHost.refused[newer_path]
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
    check(
        status == 0 and install.models() == {"weights": newer},
        f"a file with another checksum than its pin is not used, the old model kept: {status}",
    )
    check("checksum" in log and "WARNING" in log, f"  which the start reports: {log}")
    check(install.leftovers() == [], f"  nor resumed: {install.leftovers()}")

    (install.volume / "weights.gguf").unlink(missing_ok=True)
    status, _, requests, _ = install.start()
    check(status != 0 and install.models() == {}, f"  and with no model to keep, the hook fails: {status}")
    check(len(requests) == 1, f"  after a single download: {requests}")
    ModelHost.oversized.add(path)
    status, _, _, _ = install.start()
    check(status != 0 and install.models() == {}, f"  as it does with no room for one: {status}")


def main():
    host = serve(ModelHost)
    check_pins()
    with tempfile.TemporaryDirectory() as work:
        for checks in (check_starts, check_interrupted, check_upgrade):
            checks(Install(host, Path(work) / checks.__name__))
    finish()


if __name__ == "__main__":
    main()
