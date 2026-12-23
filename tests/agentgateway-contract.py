#!/usr/bin/env python3
"""agentgateway under the stack's own config: who each surface lets in, and
which model ends up answering.

The CI boot proves little more than that the gateway starts: its image is
distroless and has no health check. A release that stopped applying a key
policy, or that broke the assistant's failover, would pass every other check,
and its minor versions do change behaviour.

Starts the pinned image with config/agentgateway/config.yaml as it is, every
`${...}` in it filled with a throwaway value, on a network with no way out where
agentgateway-fake-upstreams.py answers for every provider. Then starts it again
on a database the previous version filled, as an update does: image and config
of the commit $AGENTGATEWAY_CONTRACT_FROM names, HEAD by default. Touches nothing
of the running stack. CI runs it in the smoke test job, from the commit before;
`make agentgateway-check` runs it alone, against a candidate with image=.
"""

import hashlib
import http.client
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from testlib import ROOT, check, ensure_image, finish, pinned_image

CONFIG = ROOT / "config/agentgateway/config.yaml"
COMPOSE = "compose/compose-ai.yaml"
FAKE = ROOT / "tests/agentgateway-fake-upstreams.py"
READY_S = 60
HOST = "contract.test"
UPSTREAM_NAMES = [f"auth.{HOST}", "openrouter.ai", "generativelanguage.googleapis.com", "llama-cpp", "trilium"]
SIGNATURE = re.search(r'^SIGNATURE = "(.+)"$', FAKE.read_text(), re.M)[1]

GEMMA, FLASH, OLDER_FLASH, LAST = (
    "gemma-4-e2b-it",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "openai/gpt-oss-120b",
)
# The model the admin adds in the UI, and what its server calls it.
COMPUTER, COMPUTER_MODEL = "my-computer", "home/model"
# docs/AI.md, "Three surfaces, three different gates": the variables whose value
# opens each one. Every other value of the config has to be refused there.
ACCEPTED = {
    "/v1": {"LLM_API_KEY", "TRILIUM_LLM_KEY", "N8N_LLM_KEY", "OPENCLAW_LLM_KEY", "SELF_LLM_KEY"},
    "/openrouter/v1": {"LLM_API_KEY", "AGENT_API_KEY"},
    "/assistant/v1": {"OPENCLAW_LLM_KEY", "SELF_LLM_KEY"},
    "/local/v1": {"SELF_LLM_KEY"},
    "/mcp": {"MCP_API_KEY"},
}
TOOL = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}}}


def docker(*args, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def previous_version():
    """(image, config) of the version an update starts from."""
    ref = os.environ.get("AGENTGATEWAY_CONTRACT_FROM") or "HEAD"

    def show(path):
        found = subprocess.run(["git", "-C", str(ROOT), "show", f"{ref}:{path}"], capture_output=True, text=True)
        if found.returncode != 0:
            sys.exit(f"agentgateway-contract: cannot read {path} at {ref}: {found.stderr.strip()}")
        return found.stdout

    image = re.search(r"^  agentgateway:\n(?:    .*\n|\n)*?    image: (\S+)", show(COMPOSE), re.M)
    if not image:
        sys.exit(f"agentgateway-contract: {COMPOSE} pins no agentgateway image at {ref}")
    return image[1], show(CONFIG.relative_to(ROOT))


def is_rollback(image, previous):
    """Whether <image> is an older release than <previous>; False when a tag is not a version."""
    versions = [re.search(r":v?(\d+)\.(\d+)\.(\d+)(?:@|$)", name) for name in (image, previous)]
    if not all(versions):
        return False
    target, source = (tuple(map(int, version.groups())) for version in versions)
    return target < source


def throwaway_values(*configs):
    """A value for every variable the configs name, comments included: the
    gateway expands those too."""
    names = re.findall(r"\$\{(\w+)\}", "".join(configs))
    values = {name: f"sk-{secrets.token_hex(16)}" for name in names}
    # 64 hex characters or the gateway exits.
    return {**values, "HOST_NAME": HOST, "OIDC_COOKIE_SECRET": secrets.token_hex(32)}


def issue_certificate(directory):
    """A CA the gateway is told to trust, and the fake services' certificate."""

    def openssl(*args):
        command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", *args]
        subprocess.run(command, cwd=directory, capture_output=True, check=True)

    names = ",".join(f"DNS:{name}" for name in UPSTREAM_NAMES)
    openssl(
        "-subj", "/CN=contract CA", "-addext", "basicConstraints=critical,CA:true",
        "-keyout", "ca-key.pem", "-out", "ca-cert.pem",
    )  # fmt: skip
    openssl(
        "-subj", "/CN=upstreams", "-addext", "basicConstraints=critical,CA:false",
        "-addext", f"subjectAltName={names}", "-CA", "ca-cert.pem", "-CAkey", "ca-key.pem",
        "-keyout", "key.pem", "-out", "cert.pem",
    )  # fmt: skip
    (directory / "ca-cert.pem").chmod(0o644)


class Gateway:
    def __init__(self, name, values, python_image, tls):
        self.name = name
        self.upstreams = f"{name}-upstreams"
        self.values = values
        self.python_image = python_image
        self.tls = tls
        self.base = ""

    def start_upstreams(self):
        docker("network", "create", "--internal", self.name)
        aliases = [arg for name in UPSTREAM_NAMES for arg in ("--network-alias", name)]
        docker(
            "run", "-d", "--name", self.upstreams, "--network", self.name, *aliases,
            "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{self.tls}:/tls:ro", "-v", f"{FAKE}:/fake.py:ro",
            "--entrypoint", "python3", self.python_image, "-u", "/fake.py", "/tls/cert.pem", "/tls/key.pem",
        )  # fmt: skip

    def start(self, image, config=CONFIG, data=None):
        """In place of the one running, on the database in <data>, else on a new one."""
        docker("stop", self.name, check=False)
        docker("rm", self.name, check=False)
        # Restarted, as in compose: it exits when Authelia does not answer, and the
        # fake one may still be starting.
        environment = [arg for name, value in self.values.items() for arg in ("-e", f"{name}={value}")]
        docker(
            "run", "-d", "--name", self.name, "--network", self.name, "--user", "1000:1000",
            "--restart", "on-failure:5", *(["-v", f"{data}:/data"] if data else ["--tmpfs", "/data:mode=1777"]),
            "-v", f"{config}:/config.yaml:ro", "-v", f"{self.tls}/ca-cert.pem:/ca-cert.pem:ro",
            "-e", "SSL_CERT_FILE=/ca-cert.pem", *environment, image, "-f", "/config.yaml",
        )  # fmt: skip
        return self.wait()

    def wait(self):
        deadline = time.monotonic() + READY_S
        address = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
        while time.monotonic() < deadline:
            self.base = f"http://{docker('inspect', '-f', address, self.name).stdout.strip()}:4000"
            if self.call("/v1/models", "LLM_API_KEY")[0] == 200:
                return True
            time.sleep(0.5)
        logs = docker("logs", "--tail", "20", self.name, check=False)
        print(logs.stdout + logs.stderr)
        return False

    def call(self, path, key=None, body=None, headers=None):
        """(status, headers, text); status 0 when nothing answers. `key` names a
        variable of the config, or is None for a request with no key."""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        }
        if key:
            headers["Authorization"] = f"Bearer {self.values.get(key, key)}"
        url = self.base + path if path.startswith("/") else f"{self.base.removesuffix(':4000')}{path}"
        request = urllib.request.Request(
            url, headers=headers, data=json.dumps(body).encode() if body is not None else None
        )
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as answer:
                return answer.status, answer.headers, answer.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read().decode()
        except (OSError, http.client.HTTPException):
            # The second one too: between two restarts Docker gives no valid address.
            return 0, {}, ""

    def chat(self, surface, key, model, prompt, **extra):
        messages = extra.pop("messages", [{"role": "user", "content": prompt}])
        return self.call(f"{surface}/chat/completions", key, {"model": model, "messages": messages, **extra})

    def declare(self, kind, value):
        """Adds what the admin would in the UI, through the API behind it: on the
        gateway's own loopback, where no sign-in stands in the way."""
        put = (
            "import sys, urllib.request as r; print(r.urlopen(r.Request(sys.argv[1], sys.argv[2].encode(), "
            "{'Content-Type': 'application/json'}, method='PUT'), timeout=10).status)"
        )
        answer = docker(
            "run", "--rm", "--network", f"container:{self.name}", "--entrypoint", "python3", self.python_image,
            "-c", put, f"http://127.0.0.1:15000/api/config/resources/{kind}",
            json.dumps({"resources": [{"value": value}]}), check=False,
        )  # fmt: skip
        check(answer.stdout.strip() == "200", f"the UI's API takes a new {kind}\n{answer.stderr[-500:]}")

    def seen(self, prompt):
        """What the fake services received that carries <prompt>, in order."""
        lines = docker("logs", self.upstreams).stdout.splitlines()
        return [json.loads(line) for line in lines if prompt in line]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None


def model_of(request):
    """The model a provider was asked for: Gemini has it in the path."""
    found = re.fullmatch(r"/v1beta/models/(.+):\w+", request["path"])
    return found[1] if found else request["body"].get("model")


def text_of(answer):
    try:
        return json.loads(answer[2])["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError):
        return f"HTTP {answer[0]} {answer[2][:200]}"


def streamed_tool_call(text):
    chunks = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: {")]
    calls = [
        call for chunk in chunks for choice in chunk["choices"] for call in choice["delta"].get("tool_calls") or []
    ]
    return calls[0] if calls else None


def rpc(method, **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


INITIALIZE = rpc(
    "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "contract", "version": "0"}
)


def knock(gateway, surface, key):
    """The status a surface answers this key with, on a request it serves."""
    if surface == "/mcp":
        return gateway.call(surface, key, INITIALIZE)[0]
    if surface in ("/v1", "/openrouter/v1"):
        return gateway.call(f"{surface}/models", key)[0]
    return gateway.chat(surface, key, "any", "knock")[0]


def check_gates(gateway):
    for surface, accepted in ACCEPTED.items():
        unknown = accepted - gateway.values.keys()
        check(not unknown, f"{surface}: the config names no {', '.join(sorted(unknown))}")
        for key in (None, "sk-unknown", *sorted(gateway.values)):
            status = knock(gateway, surface, key)
            if key in accepted:
                check(status == 200, f"{surface} lets {key} in (HTTP {status})")
            else:
                check(status == 401, f"{surface} refuses {key or 'a request with no key'} (HTTP {status})")
    for key in ("OPENCLAW_LLM_KEY", "SELF_LLM_KEY"):
        prompt = f"restricted {key}"
        status = gateway.chat("/v1", key, GEMMA, prompt)[0]
        check(status >= 400 and not gateway.seen(prompt), f"/v1 keeps {key} to `my-computer` (HTTP {status})")


def check_sign_in(gateway):
    # /api/config is what the UI reads and writes the configuration through.
    for path in ("/ui", "/api/config"):
        status, headers, _ = gateway.call(path)
        location = headers.get("Location", "")
        check(
            status == 302 and location.startswith("/ui/login"), f"{path} asks for a sign-in (HTTP {status} {location})"
        )
    location = urlsplit(gateway.call("/api/auth/login")[1].get("Location", ""))
    query = {name: values[0] for name, values in parse_qs(location.query).items()}
    check(location.netloc == f"auth.{HOST}", f"the sign-in goes to Authelia (to {location.netloc or 'nowhere'})")
    expected = {
        "client_id": "agentgateway",
        "redirect_uri": f"https://llm.{HOST}/oauth/callback",
        "code_challenge_method": "S256",
    }
    check(expected.items() <= query.items(), f"  as the client Authelia knows, with PKCE (sent {', '.join(query)})")


def check_tool_loop(gateway):
    """Two requests of one assistant turn, as OpenClaw makes them: Gemini 3
    refuses the second unless its signature survived the client's round trip."""
    question = {"role": "user", "content": "tool loop"}
    ask = {"tools": [TOOL], "stream": True}
    status, _, text = gateway.chat("/assistant/v1", "OPENCLAW_LLM_KEY", "assistant", "", messages=[question], **ask)
    call = streamed_tool_call(text) if status == 200 else None
    check(call and SIGNATURE in call["id"], f"a tool call's id carries Gemini's signature (HTTP {status} {text[:300]})")
    if not call:
        return
    result = {"role": "tool", "tool_call_id": call["id"], "content": "found"}
    messages = [question, {"role": "assistant", "content": None, "tool_calls": [call]}, result]
    status, _, text = gateway.chat("/assistant/v1", "OPENCLAW_LLM_KEY", "assistant", "", messages=messages, **ask)
    check(
        f"answered by {FLASH}" in text, f"  and Gemini gets it back with the tool's result (HTTP {status} {text[:300]})"
    )
    check_credentials(gateway, "tool loop", "GEMINI_API_KEY")


def check_credentials(gateway, prompt, expected):
    """The provider gets its own key, and never one a client signed in with."""
    clients = set().union(*ACCEPTED.values())
    for request in gateway.seen(prompt):
        headers = json.dumps(request["headers"])
        sent = {name for name, value in gateway.values.items() if value in headers}
        check(expected in sent and not sent & clients, f"  {model_of(request)} is sent {expected} alone (sent {sent})")


def check_openrouter(gateway):
    listed = gateway.call("/openrouter/v1/models", "AGENT_API_KEY")[2]
    check("contract/live-catalogue" in listed, f"/openrouter/v1/models is OpenRouter's own list ({listed[:200]})")
    for prompt, extra, expected in (("uncapped", {}, 8192), ("capped", {"max_tokens": 64}, 64)):
        answer = gateway.chat("/openrouter/v1", "AGENT_API_KEY", "any/model", f"openrouter {prompt}", **extra)
        check(text_of(answer) == "answered by any/model", f"/openrouter/v1 answers ({text_of(answer)})")
        reserved = [request["body"].get("max_tokens") for request in gateway.seen(f"openrouter {prompt}")]
        check(reserved == [expected], f"  an {prompt} request reserves {expected} tokens (got {reserved})")
    check_credentials(gateway, "openrouter", "OPENROUTER_API_KEY")


def check_local(gateway):
    answer = gateway.chat("/v1", "N8N_LLM_KEY", "local", "stay home")
    check(text_of(answer) == f"answered by {GEMMA}", f"`local` is answered by the Pi ({text_of(answer)})")
    prompt = f"private fail:{GEMMA}"
    status = gateway.chat("/v1", "N8N_LLM_KEY", "local", prompt)[0]
    asked = {model_of(request) for request in gateway.seen(prompt)}
    check(status >= 400 and asked == {GEMMA}, f"  and by nobody else when it cannot (HTTP {status}, asked {asked})")


def check_mcp(gateway):
    status, headers, text = gateway.call("/mcp", "MCP_API_KEY", INITIALIZE)
    session = {"Mcp-Session-Id": headers.get("Mcp-Session-Id", ""), "Mcp-Protocol-Version": "2025-06-18"}
    gateway.call("/mcp", "MCP_API_KEY", {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    status, _, text = gateway.call("/mcp", "MCP_API_KEY", rpc("tools/list"), session)
    check("search_notes" in text, f"/mcp lists Trilium's tools (HTTP {status} {text[:200]})")
    tokens = {request["headers"].get("authorization") for request in gateway.seen('"path": "/mcp"')}
    check(
        tokens == {gateway.values["TRILIUM_ETAPI_TOKEN"]}, "  and Trilium is sent its ETAPI token, not the client's key"
    )


def check_usage_labels(gateway):
    # config/grafana/dashboards/ai.json splits token use by this label.
    metrics = gateway.call(":15020/metrics")[2]
    counted = re.search(r'^agentgateway_gen_ai_client_token_usage_sum\{.*\buser="n8n"', metrics, re.M)
    check(counted, "token use is counted under the user of the key that asked")


def check_failover(gateway):
    answer = gateway.chat("/v1", "N8N_LLM_KEY", "auto", "first choice")
    check(text_of(answer) == f"answered by {FLASH}", f"`auto` is answered by the assistant's chain ({text_of(answer)})")
    prompt = f"spent fail:{FLASH} fail:{OLDER_FLASH}"
    answer = gateway.chat("/assistant/v1", "OPENCLAW_LLM_KEY", "assistant", prompt)
    asked = [model_of(request) for request in gateway.seen(prompt)]
    check(text_of(answer) == f"answered by {LAST}", f"two spent quotas still get an answer ({text_of(answer)})")
    check(asked == [FLASH, OLDER_FLASH, LAST], f"  from the next model in line, each asked once (asked {asked})")
    gateway.chat("/assistant/v1", "OPENCLAW_LLM_KEY", "assistant", "right after")
    asked = [model_of(request) for request in gateway.seen("right after")]
    check(asked == [LAST], f"  and a spent model is left alone on the next request (asked {asked})")


def computer(name):
    provider = {"custom": {"formats": [{"type": "completions"}]}}
    return {
        "name": name,
        "provider": provider,
        "params": {"model": COMPUTER_MODEL, "baseUrl": "http://llama-cpp:8080/v1"},
    }


def check_upgrade(gateway, image, previous, previous_config, data):
    """What the admin added in the UI is only in the database, which a new
    version migrates on its first start."""
    if not gateway.start(previous, previous_config, data):
        check(False, f"the version to update from, {previous}, serves /v1 within {READY_S} s")
        return
    ui_key = f"sk-{secrets.token_hex(16)}"
    gateway.declare("llm.model", computer(COMPUTER))
    key_hash = f"sha256:{hashlib.sha256(ui_key.encode()).hexdigest()}"
    gateway.declare("llm.apiKey", {"keyHash": key_hash, "metadata": {"user": "from-the-ui"}})
    # For the request log to have rows to migrate.
    before = text_of(gateway.chat("/v1", ui_key, COMPUTER, "before the update"))
    check(before == f"answered by {COMPUTER_MODEL}", f"{previous} serves what the UI added ({before})")

    if not gateway.start(image, data=data):
        check(False, f"the gateway serves /v1 within {READY_S} s on the database of {previous}")
        return
    after = text_of(gateway.chat("/v1", ui_key, COMPUTER, "after the update"))
    check(after == f"answered by {COMPUTER_MODEL}", f"the UI's model and key outlive the update ({after})")
    for name in ("auto", "local"):
        answer = text_of(gateway.chat("/v1", "N8N_LLM_KEY", name, f"computer on, {name}"))
        check(answer == f"answered by {COMPUTER_MODEL}", f"  `{name}` asks the admin's computer first ({answer})")
    for name, fallback in (("auto", FLASH), ("local", GEMMA)):
        prompt = f"computer off, {name} fail:{COMPUTER_MODEL}"
        answer = text_of(gateway.chat("/v1", "N8N_LLM_KEY", name, prompt))
        asked = {model_of(request) for request in gateway.seen(prompt)}
        check(answer == f"answered by {fallback}", f"  and `{name}` goes on without it ({answer})")
        check(asked == {COMPUTER_MODEL, fallback}, f"    asking nobody else (asked {asked})")
    # On this version too, or the check above would only fail once it is the previous one.
    gateway.declare("llm.model", computer("added-later"))
    answer = text_of(gateway.chat("/v1", ui_key, "added-later", "added after the update"))
    check(answer == f"answered by {COMPUTER_MODEL}", f"a model added since is served ({answer})")


def main():
    image = pinned_image("agentgateway", "AGENTGATEWAY_CONTRACT_IMAGE")
    # Any pinned image with Python would do for the fake services.
    python_image = pinned_image("searxng", "AGENTGATEWAY_CONTRACT_PYTHON_IMAGE")
    previous, previous_text = previous_version()
    # A gateway may refuse a newer version's database, and a rollback restores an
    # older one (docs/AI.md): a revert must not fail here for that.
    if is_rollback(image, previous):
        print(f"agentgateway-contract: a rollback from {previous}, whose database is not tried")
        previous, previous_text = image, CONFIG.read_text()
    for needed in (image, python_image, previous):
        ensure_image(needed)
    print(f"agentgateway-contract: {image}, then over the database of {previous}")
    values = throwaway_values(CONFIG.read_text(), previous_text)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        gateway = Gateway(f"agentgateway-contract-{secrets.token_hex(4)}", values, python_image, tmp)
        try:
            issue_certificate(tmp)
            gateway.start_upstreams()
            if not gateway.start(image):
                check(False, f"the gateway serves /v1 within {READY_S} s")
                return
            check_gates(gateway)
            check_sign_in(gateway)
            check_tool_loop(gateway)
            check_openrouter(gateway)
            check_local(gateway)
            check_mcp(gateway)
            check_usage_labels(gateway)
            # Last on this start: it sets both Gemini models aside for ten minutes.
            check_failover(gateway)

            previous_config = tmp / "previous.yaml"
            previous_config.write_text(previous_text)
            previous_config.chmod(0o644)
            # Open to all: the gateway's uid is not the runner's.
            data = tmp / "data"
            data.mkdir()
            data.chmod(0o777)
            check_upgrade(gateway, image, previous, previous_config, data)
        finally:
            docker("rm", "-f", "-v", gateway.name, gateway.upstreams, check=False)
            docker("network", "rm", gateway.name, check=False)
            finish()


if __name__ == "__main__":
    main()
