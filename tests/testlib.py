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
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AUTHELIA_TEMPLATE = "config/authelia/configuration.yml.template"
SUITE = Path(sys.argv[0]).stem

# As testlib.sh does. pilib reads them at import, so it comes after this module.
for _name in ("PROJECT_DIR", "ENV_FILE", "LOG_LEVEL", "COMPOSE_PROFILES"):
    os.environ.pop(_name, None)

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


def shell_value(script, name):
    """The quoted value scripts/<script> assigns to <name>, for a test to follow the hook."""
    text = (ROOT / "scripts" / script).read_text(encoding="utf-8")
    found = re.search(rf"^{name}=(['\"])(.*?)\1", text, re.MULTILINE | re.DOTALL)
    if not found:
        sys.exit(f"{SUITE}: scripts/{script} assigns no quoted {name}")
    return found[2]


def serve(handler):
    """A stand-in HTTP service on loopback, for the length of the suite: its base URL."""
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


def labels_of(service):
    """A rendered service's labels as a dict, in either form compose writes them."""
    labels = service.get("labels") or {}
    if isinstance(labels, list):
        return dict(item.split("=", 1) for item in labels if "=" in item)
    return labels


class JsonStub(BaseHTTPRequestHandler):
    """What the handlers given to serve() share."""

    def log_message(self, *args):
        pass

    def body(self):
        return self.rfile.read(int(self.headers["Content-Length"])).decode()

    def answer(self, status, body, cookie=None):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(payload)


def authelia_clients(repo):
    """The client_ids Authelia's template declares, or None without a template."""
    template = Path(repo, AUTHELIA_TEMPLATE)
    if not template.is_file():
        return None
    return re.findall(r"^\s*- client_id:\s*([a-z0-9-]+)\s*$", template.read_text(encoding="utf-8"), re.MULTILINE)


# Hosts whose Authelia rule names no group, so any signed-in account opens them,
# and why. The portal is the only other one, by its bypass.
OPEN_TO_ANY_ACCOUNT = {
    "hub": "it shows each account its own services, and one without any whom to ask",
}

# Hosts with paths that bypass Authelia from anywhere, and why.
OPEN_PATHS = {
    "kavita": "Kobo Sync: an e-reader cannot pass the portal, and Kavita checks the key in the path",
}


def authelia_access(repo):
    """Who Authelia's template lets in where, or None without a template: its
    access_control `rules` in order, its OIDC `policies` and its `clients`."""
    path = Path(repo, AUTHELIA_TEMPLATE)
    if not path.is_file():
        return None
    template = re.sub(r"^\s*#.*\n", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE)

    def section(start, indent):
        """The lines under <start>, down to the first one indented no more than it."""
        found = re.search(rf"^{start}:\n((?:{indent} .*\n|\n)*)", template, re.MULTILINE)
        return found[1] if found else ""

    def one(pattern, text):
        found = re.search(pattern, text, re.MULTILINE)
        return found[1] if found else None

    def groups(text):
        return set(re.findall(r"'group:([^']+)'", text))

    control = section("access_control", " ")
    policies = re.split(r"^      ([a-z0-9_]+):\n", section("    authorization_policies", "     "), flags=re.MULTILINE)
    clients = re.split(r"^      - client_id: ([a-z0-9-]+)\n", template, flags=re.MULTILINE)
    return {
        "default": one(r"^  default_policy: '?(\w+)", control),
        "rules": [
            {
                "hosts": set(re.findall(r"'([a-z0-9-]+)\.__HOST_NAME__'", rule)),
                "paths": re.findall(r"'(\^[^']+)'", rule),
                "networks": set(re.findall(r"'([^']+)'", one(r"^      networks:\n((?:        .*\n)+)", rule) or "")),
                "groups": groups(rule),
                "policy": one(r"^(?:      )?policy: '?(\w+)", rule),
            }
            for rule in re.split(r"^    - ", control, flags=re.MULTILINE)[1:]
        ],
        "policies": {
            name: {
                "default": one(r"^        default_policy: '?(\w+)", body),
                "rules": [groups(rule) for rule in re.split(r"^          - ", body, flags=re.MULTILINE)[1:]],
            }
            for name, body in zip(policies[1::2], policies[2::2], strict=True)
        },
        "clients": {
            client: {
                "policy": one(r"^        authorization_policy: '?(\w+)", body),
                "redirect_uri": one(r"^          - '(https://[^']+)'", body),
            }
            for client, body in zip(clients[1::2], clients[2::2], strict=True)
        },
    }


def outsiders_gib():
    """The space Authelia's template gives who is outside the household, in GiB."""
    template = (ROOT / AUTHELIA_TEMPLATE).read_text(encoding="utf-8")
    return int(re.search(r"\$outsiders_gib := (\d+)", template)[1])


def create_lldap_account(pilib, container, name, password, *groups, **details):
    """An account in LLDAP, member of <groups> alone."""
    token = pilib.lldap_sign_in()
    account = {"id": name, "email": f"{name}@example.com", **details}
    pilib.lldap_graphql(token, "mutation($user: CreateUserInput!) { createUser(user: $user) { id } }", user=account)
    docker(
        "exec", "-e", f"LLDAP_USER_PASSWORD={password}", container, "/app/lldap_set_password",
        "--base-url", "http://localhost:17170", "--token", token, "--username", name,
    )  # fmt: skip
    listed = pilib.lldap_graphql(token, "{ groups { id displayName } }")["groups"]
    ids = {entry["displayName"]: entry["id"] for entry in listed}
    add = "mutation($user: String!, $group: Int!) { addUserToGroup(userId: $user, groupId: $group) { ok } }"
    for group in groups:
        pilib.lldap_graphql(token, add, user=name, group=ids[group])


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


def container_options(service, **environment):
    """What a contract passes docker to run <service> as compose does: its environment,
    <environment> on top, and its security_opt."""
    values = {**service["environment"], **environment}
    options = [f"--env={name}={value}" for name, value in values.items()]
    return options + [f"--security-opt={option}" for option in service["security_opt"]]


def pinned_image(service, override):
    """The image compose.yaml pins for <service>, unless $<override> names one."""
    image = os.environ.get(override, "")
    if image:
        return image
    try:
        return rendered_compose(service)["services"][service]["image"]
    except KeyError:
        sys.exit(f"{SUITE}: could not read the {service} image from compose.yaml")


def pinned_python_image():
    """For a contract's own containers: any pinned image with Python would do."""
    return pinned_image("searxng", "CONTRACT_PYTHON_IMAGE")


def ensure_image(image):
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0:
        return
    print(f"pulling {image}")
    if subprocess.run(["docker", "pull", "-q", image], capture_output=True).returncode != 0:
        sys.exit(f"{SUITE}: could not pull {image}")


def wait_until(condition, timeout_s):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.5)
    return False


def healthy(service, container):
    """Whether <service>'s health check in compose, a CMD, passes in <container>."""
    command = service["healthcheck"]["test"][1:]
    return docker("exec", container, *command, check=False).returncode == 0


def run_sh(project, *args, **variables):
    """`sh <args>`, with lib.sh working on the directory <project> instead of this checkout."""
    paths = {"PROJECT_DIR": str(project), "ENV_FILE": str(project / ".env")}
    env = {**os.environ, **paths, **variables}
    return subprocess.run(["sh", *args], capture_output=True, text=True, env=env)


def container_address(container):
    """Its IP address on the one network it is attached to."""
    template = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
    return docker("inspect", "-f", template, container).stdout.strip()


def print_logs(container):
    logs = docker("logs", "--tail", "30", container, check=False)
    print(logs.stdout + logs.stderr)


def issue_certificate(directory, names):
    """A CA to trust (ca-cert.pem), and one certificate (cert.pem, key.pem) for all of <names>."""

    def openssl(*args):
        command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", *args]
        subprocess.run(command, cwd=directory, capture_output=True, check=True)

    openssl(
        "-subj", "/CN=contract CA", "-addext", "basicConstraints=critical,CA:true", "-addext", "keyUsage=keyCertSign",
        "-keyout", "ca-key.pem", "-out", "ca-cert.pem",
    )  # fmt: skip
    openssl(
        "-subj", "/CN=contract", "-addext", "basicConstraints=critical,CA:false",
        "-addext", "keyUsage=critical,digitalSignature", "-addext", "extendedKeyUsage=serverAuth",
        "-addext", f"subjectAltName={','.join(f'DNS:{name}' for name in names)}",
        "-CA", "ca-cert.pem", "-CAkey", "ca-key.pem", "-keyout", "key.pem", "-out", "cert.pem",
    )  # fmt: skip
    # Read by containers whose uid is not the runner's.
    (directory / "ca-cert.pem").chmod(0o644)
