#!/usr/bin/env python3
"""docker_curl, both lib.sh's and pilib.py's, with the real curl against a
stand-in service on loopback: the headers and the body arrive as given, and
none of them is among curl's arguments, which the host's process table lists."""

import os
import shutil
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from testlib import ROOT, check, finish, load_script, serve

pilib = load_script("pilib.py")

# What a shell or curl's config syntax could mangle.
HEADERS = {"Authorization": 'Bearer to"k\\en$HOME', "Content-Type": "application/json"}
BODY = '{"password":"p\\"a\\\\ss"}'
RECEIVED = []


class Service(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        RECEIVED.append((dict(self.headers), body))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"answer")

    do_GET = do_POST


def record_curl_arguments(work):
    """Puts a curl first on PATH that notes its arguments, then runs the real one."""
    arguments = work / "arguments"
    wrapper = work / "curl"
    wrapper.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$@" >>"{arguments}"\nexec {shutil.which("curl")} "$@"\n')
    wrapper.chmod(0o755)
    os.environ["PATH"] = f"{work}:{os.environ['PATH']}"
    return arguments


def lib_sh(*args, body=None):
    helper = "docker_curl" if body is None else "docker_curl_stdin"
    script = f'. "$0/scripts/lib.sh" && {helper} "$@"'
    return subprocess.run(["sh", "-c", script, str(ROOT), *args], input=body, capture_output=True, text=True).stdout


def test(name, docker_curl, url, arguments):
    RECEIVED.clear()
    arguments.write_text("")
    authorization, content_type = (f"{header}: {value}" for header, value in HEADERS.items())
    answers = [
        docker_curl("-X", "POST", "-H", authorization, "--header", content_type, url, body=BODY),
        docker_curl("-H", authorization, "-H", content_type, url),
        docker_curl(url),
    ]
    check(answers == ["answer"] * 3, f"{name}: each call is answered: {answers}")
    if len(RECEIVED) != 3:
        return check(False, f"{name}: each call arrives: {RECEIVED}")
    arrived = [{header: headers.get(header) for header in HEADERS} for headers, _ in RECEIVED]
    check(arrived[0] == HEADERS, f"{name}: the headers arrive as given beside a body: {arrived[0]}")
    check(arrived[1] == HEADERS, f"{name}: and without one: {arrived[1]}")
    check(arrived[2] == dict.fromkeys(HEADERS), f"{name}: a call given none sends none: {arrived[2]}")
    check(RECEIVED[0][1] == BODY, f"{name}: the body arrives as given: {RECEIVED[0][1]!r}")
    shown = arguments.read_text()
    check(shown.count(url) == 3, f"{name}: curl's arguments are recorded: {shown}")
    check("Bearer" not in shown, f"{name}: no header is among them: {shown}")
    check("password" not in shown, f"{name}: nor is the body: {shown}")
    # A photo's size, past what one line of curl's config may hold.
    photo = "x" * 700_000
    docker_curl(url, body=photo)
    check(RECEIVED[-1][1] == photo, f"{name}: a body of 700 kB arrives whole: {len(RECEIVED[-1][1])}")


def main():
    url = serve(Service)
    with tempfile.TemporaryDirectory() as tmp:
        arguments = record_curl_arguments(Path(tmp))
        test("lib.sh", lib_sh, url, arguments)
        test("pilib.py", pilib.docker_curl, url, arguments)
        try:
            pilib.docker_curl("-H", f"Cookie: {'x' * 90_000}", url)
        except pilib.CurlError as exc:
            check("larger than a pipe" in str(exc), f"pilib.py: headers too large for it fail at once: {exc}")
        else:
            check(False, "pilib.py: headers too large for it fail at once")
    finish()


if __name__ == "__main__":
    main()
