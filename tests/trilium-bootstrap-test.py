#!/usr/bin/env python3
"""The AI provider scripts/trilium-bootstrap.sh keeps in Trilium's options, as
agentgateway is enabled, disabled or slow to start.

One local server plays Trilium and the gateway; the private endpoints it copies
are checked against the real image by tests/trilium-api-contract.sh.
"""

import json
import os
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from testlib import ROOT, check, finish

OWN = {"id": "mine", "name": "Mine"}
GATEWAY = {"id": "agentgateway", "name": "Agentgateway"}


# What the server holds: Trilium's options, the writes it got, and how many
# requests the gateway still refuses.
state = SimpleNamespace(options={}, writes=[], unanswered=0)


class Stack(BaseHTTPRequestHandler):
    def answer(self, body, status=200, cookie=None):
        self.send_response(status)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_GET(self):
        if self.path == "/v1/models":
            if state.unanswered:
                state.unanswered -= 1
                self.answer({}, status=503)
            else:
                self.answer({"data": [{"id": "auto"}]})
        elif self.path == "/bootstrap":
            self.answer({"loggedIn": True, "csrfToken": "token"}, cookie="trilium-csrf=c; Path=/")
        elif self.path == "/api/options":
            self.answer(state.options)
        else:
            self.answer({"isInitialized": True})

    def do_POST(self):
        self.body()
        self.answer({}, cookie="trilium.sid=s; Path=/")

    def do_PUT(self):
        state.writes.append(json.loads(self.body()))
        state.options |= state.writes[-1]
        self.answer({})

    def log_message(self, *_args):
        pass


def bootstrap(selected, providers, unanswered=0):
    """The hook's run on options holding <providers>: its status, the options
    it leaves, their providers' ids, and what it wrote."""
    state.options = {"aiEnabled": "true" if providers else "false", "llmProviders": json.dumps(providers)}
    state.writes = []
    state.unanswered = unanswered
    run = subprocess.run(
        ["sh", str(ROOT / "scripts/trilium-bootstrap.sh")],
        env={**environment, "SELECTED_SERVICES": selected},
        capture_output=True,
        text=True,
    )
    ids = [provider["id"] for provider in json.loads(state.options["llmProviders"])]
    return run.returncode, state.options, ids, state.writes


with tempfile.TemporaryDirectory() as work:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Stack)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://localhost:{server.server_port}"

    # No container to reach, and no reason to wait for real between two tries.
    stubs = Path(work, "bin")
    stubs.mkdir()
    for name, status in (("docker", 1), ("sleep", 0)):
        (stubs / name).write_text(f"#!/bin/sh\nexit {status}\n")
        (stubs / name).chmod(0o755)
    keys = Path(work, "data/agentgateway/secrets")
    keys.mkdir(parents=True)
    (keys / "trilium_llm_key").write_text("key")
    (keys / "trilium_etapi_token").write_text("token")
    Path(work, ".env").write_text(f"PASSWORD=test\nDATA_LOCATION={work}/data\n")
    environment = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "PROJECT_DIR": work,
        "ENV_FILE": f"{work}/.env",
        "TRILIUM_URL": url,
        "AGENTGATEWAY_URL": url,
    }

    status, options, ids, _ = bootstrap("trilium agentgateway", [], unanswered=3)
    check(status == 0 and ids == ["agentgateway"], "a gateway still starting is waited for")
    check(options["aiEnabled"] == "true", "  and the assistant is turned on")

    status, options, ids, _ = bootstrap("trilium agentgateway", [GATEWAY], unanswered=1000)
    check(status == 0 and ids == ["agentgateway"], "a gateway that never answers leaves the provider alone")
    check(options["mcpEnabled"] == "true", "  with the MCP server still turned on")

    status, options, ids, _ = bootstrap("trilium", [GATEWAY])
    check(status == 0 and ids == [], "a disabled gateway is taken out of the providers, while it still answers")
    check(options["aiEnabled"] == "false", "  and the assistant is turned off with its only provider")

    status, options, ids, _ = bootstrap("trilium", [OWN, GATEWAY])
    check(ids == ["mine"] and options["aiEnabled"] == "true", "a provider added by hand stays, assistant included")

    *_, writes = bootstrap("trilium", [OWN])
    check(
        writes == [{"mcpEnabled": "true", "checkForUpdates": "false"}],
        "without the gateway's provider, the AI options are not written",
    )

    server.shutdown()

finish()
