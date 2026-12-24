#!/usr/bin/env python3
"""The AI provider scripts/trilium-bootstrap.sh keeps in Trilium's options, as
agentgateway is enabled, disabled or slow to start, and what the hook does of a
Trilium that is stopped, does not get healthy or cannot be claimed.

One local server plays Trilium and the gateway; the private endpoints it copies
are checked against the real image by tests/trilium-api-contract.sh.
"""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

from testlib import ROOT, JsonStub, check, finish, serve

_READ = ["sh", "-c", '. "$0" && printf %s "$AWKWARD"', ROOT / "tests/testlib.sh"]
AWKWARD = subprocess.run(_READ, capture_output=True, text=True, check=True).stdout
OWN = {"id": "mine", "name": "Mine", "apiKey": AWKWARD}
GATEWAY = {"id": "agentgateway", "name": "Agentgateway"}

# Trilium's options, the writes they got, what each sign-in endpoint was sent, how
# many requests the gateway still refuses, whether Trilium lets its options be
# read, and what it answers about its setup and to a browser that opens it.
state = SimpleNamespace(options={}, writes=[], posted={}, unanswered=0, readable=True)
state.setup = (200, {"isInitialized": True})
state.bootstrap = {"loggedIn": True, "csrfToken": "token"}


class Stack(JsonStub):
    def do_GET(self):
        if self.path == "/v1/models" and state.unanswered:
            state.unanswered -= 1
            self.answer(503, {})
        elif self.path == "/v1/models":
            self.answer(200, {"data": [{"id": "auto"}]})
        elif self.path == "/bootstrap":
            self.answer(200 if state.bootstrap else 500, state.bootstrap, cookie="trilium-csrf=c; Path=/")
        elif self.path == "/api/options":
            self.answer(200 if state.readable else 500, state.options if state.readable else {})
        else:
            self.answer(*state.setup)

    def do_POST(self):
        state.posted[self.path] = json.loads(self.body())
        refused = self.path.startswith("/api/setup/new-document")
        self.answer(500 if refused else 200, {"token": "etapi"}, cookie="trilium.sid=s; Path=/")

    def do_PUT(self):
        state.writes.append(json.loads(self.body()))
        state.options |= state.writes[-1]
        self.answer(200, {})


def bootstrap(selected, providers, unanswered=0, running="pi-trilium", health="healthy"):
    """Run the hook on options holding <providers>, or on those the last run left
    when None: its status, and the ids of the providers it leaves."""
    if providers is not None:
        state.options = {"aiEnabled": "true" if providers else "false", "llmProviders": json.dumps(providers)}
    state.writes = []
    state.unanswered = unanswered
    run = subprocess.run(
        ["sh", str(ROOT / "scripts/trilium-bootstrap.sh")],
        env={**environment, "SELECTED_SERVICES": selected, "RUNNING": running, "HEALTH": health},
        capture_output=True,
    )
    return run.returncode, [provider["id"] for provider in json.loads(state.options["llmProviders"])]


with tempfile.TemporaryDirectory() as work:
    # No container to reach, and no reason to wait for real between two tries.
    stubs = Path(work, "bin")
    stubs.mkdir()
    for name, line in (
        ("docker", 'case "$1" in ps) echo "$RUNNING" ;; inspect) echo "$HEALTH" ;; esac'),
        ("sleep", ""),
    ):
        (stubs / name).write_text(f"#!/bin/sh\n{line}\n")
        (stubs / name).chmod(0o755)
    keys = Path(work, "data/agentgateway/secrets")
    keys.mkdir(parents=True)
    (keys / "trilium_llm_key").write_text(AWKWARD)
    Path(work, ".env").write_text(f"PASSWORD={AWKWARD}\nDATA_LOCATION={work}/data\n")
    url = serve(Stack)
    environment = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "PROJECT_DIR": work,
        "ENV_FILE": f"{work}/.env",
        "TRILIUM_URL": url,
        "AGENTGATEWAY_URL": url,
    }

    left = bootstrap("trilium agentgateway", [], unanswered=3)
    check(left == (0, ["agentgateway"]), "a gateway still starting is waited for")
    check(state.options["aiEnabled"] == "true", "  and the assistant is turned on")
    provider = json.loads(state.options["llmProviders"])[0]
    check(provider["apiKey"] == f"sk-{AWKWARD}", f"  with the gateway's key as it is: {provider}")
    check(
        state.posted
        == {
            "/set-password": {"password1": AWKWARD, "password2": AWKWARD},
            "/login": {"password": AWKWARD},
            "/api/login/token": {"password": AWKWARD, "tokenName": "agentgateway-mcp"},
        },
        f"  PASSWORD claims the instance, signs in and gets the token: {state.posted}",
    )
    check((keys / "trilium_etapi_token").read_text() == "etapi", "  which the hook keeps")

    left = bootstrap("trilium agentgateway", None)
    check(left == (0, ["agentgateway"]) and not state.writes, f"a second run writes nothing: {state.writes}")

    left = bootstrap("trilium agentgateway", [GATEWAY], unanswered=1000)
    check(left == (0, ["agentgateway"]), "a gateway that never answers leaves the provider alone")
    check(state.options["mcpEnabled"] == "true", "  with the MCP server still turned on")

    left = bootstrap("trilium", [GATEWAY])
    check(left == (0, []), "a disabled gateway is taken out of the providers, while it still answers")
    check(state.options["aiEnabled"] == "false", "  and the assistant is turned off with its only provider")

    left = bootstrap("trilium", [OWN, GATEWAY])
    check(left == (0, ["mine"]), "a provider added by hand stays")
    check(json.loads(state.options["llmProviders"]) == [OWN], "  with its own key")
    check(state.options["aiEnabled"] == "true", "  and keeps the assistant on")

    bootstrap("trilium", [OWN])
    check(
        state.writes == [{"mcpEnabled": "true", "checkForUpdates": "false"}],
        "without the gateway's provider, the AI options are not written",
    )

    state.readable = False
    status, ids = bootstrap("trilium", [GATEWAY])
    check(status != 0 and ids == ["agentgateway"], "a provider that cannot be read, so not removed, fails the hook")

    state.bootstrap = {"loggedIn": False}
    check(bootstrap("trilium", [])[0] == 0, "an owner password that is not PASSWORD is left alone")
    state.bootstrap = {"passwordSet": False}
    check(bootstrap("trilium", [])[0] == 1, "a Trilium left without an owner password fails the hook")
    state.bootstrap = {}
    check(bootstrap("trilium", [])[0] == 1, "so does one that does not say whether it has one")

    state.setup = (200, {"isInitialized": False})
    check(bootstrap("trilium", [])[0] == 1, "a Trilium that refuses its first document fails the hook")
    check(bootstrap("trilium", [], health="starting")[0] == 1, "so does one that does not get healthy")
    check(bootstrap("trilium", [], running="")[0] == 0, "a stopped one has nothing to configure")

finish()
