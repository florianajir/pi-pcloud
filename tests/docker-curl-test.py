#!/usr/bin/env python3
"""docker_curl, both lib.sh's and pilib.py's, with the real curl against a
stand-in service on loopback: the headers and the body arrive as given, and
none of them is among curl's arguments, which the host's process table lists."""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from testlib import ROOT, check, finish

sys.path.insert(0, str(ROOT / "scripts"))
import pilib  # noqa: E402

# What a shell or curl's config syntax could mangle.
SECRET = 'to"k\\en$HOME'
BODY = '{"password":"p\\"a\\\\ss"}'
HEADERS = {"Authorization": f"Bearer {SECRET}", "Content-Type": "application/json"}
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


def serve():
    server = HTTPServer(("127.0.0.1", 0), Service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}/"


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
    proc = subprocess.run(["sh", "-c", script, str(ROOT), *args], input=body, capture_output=True, text=True)
    return proc.stdout


def main():
    url = serve()
    headers = [arg for name, value in HEADERS.items() for arg in ("-H", f"{name}: {value}")]
    with tempfile.TemporaryDirectory() as tmp:
        arguments = record_curl_arguments(Path(tmp))
        for name, docker_curl in (("lib.sh", lib_sh), ("pilib.py", pilib.docker_curl)):
            RECEIVED.clear()
            arguments.write_text("")
            answers = [docker_curl("-X", "POST", *headers, url, body=BODY), docker_curl(*headers, url), docker_curl(url)]
            check(answers == ["answer"] * 3, f"{name}: each call is answered: {answers}")
            posted, got, bare = [*RECEIVED, ({}, ""), ({}, ""), ({}, "")][:3]
            for sent, what in ((posted, "with a body"), (got, "without one")):
                arrived = {header: sent[0].get(header) for header in HEADERS}
                check(arrived == HEADERS, f"{name}: the headers arrive as given {what}: {arrived}")
            check(posted[1] == BODY, f"{name}: so does the body: {posted[1]!r}")
            check("Authorization" not in bare[0], f"{name}: a call without headers sends none: {bare[0]}")
            shown = arguments.read_text()
            check(url in shown, f"{name}: curl's arguments are recorded")
            check("Authorization" not in shown and "to\"k" not in shown, f"{name}: no header is among them: {shown}")
            check("password" not in shown, f"{name}: nor is the body: {shown}")
    finish()


if __name__ == "__main__":
    main()
