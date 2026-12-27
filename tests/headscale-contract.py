#!/usr/bin/env python3
"""Who reaches what on the VPN, with the policy the stack writes for LLDAP's groups.

Boots the pinned Headscale and Tailscale: a stand-in for the Pi, on a LAN whose
router is also the one website of its internet, and the devices of two people.
The policy comes from headscale-pre-start.sh, then from
headscale-policy-bootstrap.py for groups that change, LLDAP's answer stubbed.
Traefik is there because Tailscale's client insists on HTTPS. Touches nothing of
the running stack, on networks with no way out. Without the modules of
config/modules-load.d/ on the host, the Pi's stand-in masquerades nothing: the
LAN and the website do not answer. Run with `make headscale-check`.
"""

import json
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path

from testlib import (
    AUTHELIA_TEMPLATE,
    ROOT,
    check,
    docker,
    ensure_image,
    exit_and_stderr,
    finish,
    issue_certificate,
    load_script,
    print_logs,
    rendered_compose,
    run_sh,
    wait_until,
)

HOST_NAME = "contract.test"
CONTROL = f"headscale.{HOST_NAME}"
LAN, PI, ROUTER = "10.213.79.0/24", "10.213.79.2", "10.213.79.3"
# Tailscale counts it as the internet, and nothing real answers there. Behind the
# router: an exit node serves no network it is attached to.
WEBSITE = "198.51.100.80"
PI_ON_VPN = "100.64.0.1"
READY_S = 60
# What a device needs to take in a new policy.
SETTLE_S = 20

DESTINATIONS = {
    "the services": (PI, 443),
    "the VPN's DNS server": (PI_ON_VPN, 53),
    "LiveKit's media": (PI, 7881),
    "another port of the Pi": (PI, 22),
    "a device of the LAN": (ROUTER, 80),
    "the internet, through the exit node": (WEBSITE, 80),
}
EVERYTHING = set(DESTINATIONS)
SERVICES = {"the services", "the VPN's DNS server"}


class Tailnet:
    def __init__(self, name, project, images):
        self.name, self.project, self.images = name, project, images
        self.networks = {kind: f"{name}-{kind}" for kind in ("wan", "lan")}
        self.containers = []

    def run(self, role, *args):
        container = f"{self.name}-{role}"
        self.containers.append(container)
        docker("run", "--detach", "--name", container, *args)
        return container

    def create_networks(self):
        docker("network", "create", "--internal", self.networks["wan"])
        docker("network", "create", "--internal", "--subnet", LAN, self.networks["lan"])

    def remove(self):
        docker("rm", "--force", "--volumes", *self.containers, check=False)
        docker("network", "rm", *self.networks.values(), check=False)

    def start_control(self):
        config = self.project / "config/headscale"
        self.headscale = self.run(
            "headscale", "--network", self.networks["wan"], "--network-alias", "headscale",
            "--env", f"HEADSCALE_DNS_BASE_DOMAIN=tailnet.{HOST_NAME}",
            "--volume", f"{config}:/etc/headscale:ro", "--tmpfs", "/var/lib/headscale", "--tmpfs", "/var/run/headscale",
            self.images["headscale"], "serve",
        )  # fmt: skip
        certificates = self.project / "certificates"
        certificates.mkdir()
        issue_certificate(certificates, [CONTROL])
        (certificates / "routes.yml").write_text(f"""
tls:
  certificates:
    - {{certFile: /certificates/cert.pem, keyFile: /certificates/key.pem}}
http:
  routers:
    headscale: {{rule: Host(`{CONTROL}`), tls: {{}}, service: headscale}}
  services:
    headscale: {{loadBalancer: {{servers: [{{url: "http://headscale:8080"}}]}}}}
""")
        self.run(
            "traefik", "--network", self.networks["wan"], "--network-alias", CONTROL,
            "--volume", f"{certificates}:/certificates:ro", self.images["traefik"],
            "--entrypoints.websecure.address=:443", "--providers.file.filename=/certificates/routes.yml",
        )  # fmt: skip
        ready = wait_until(
            lambda: docker("exec", self.headscale, "headscale", "health", check=False).returncode == 0, READY_S
        )
        if not ready:
            print_logs(self.headscale)
        return ready

    def cli(self, *args):
        answer = docker("exec", self.headscale, "headscale", *args, "--output", "json").stdout
        return json.loads(answer)

    def enrol(self, role, account, *options, tags=(), arguments=""):
        """A device of <account>, signed in with a key of its own."""
        user = self.cli("users", "create", account)["id"]
        tagged = ("--tags", ",".join(tags)) if tags else ()
        key = self.cli("preauthkeys", "create", "--user", str(user), *tagged)["key"]
        container = self.run(
            role, "--network", self.networks["wan"], "--cap-add", "NET_ADMIN", "--device", "/dev/net/tun",
            "--volume", f"{self.project}/certificates/ca-cert.pem:/ca.pem:ro", "--env", "SSL_CERT_FILE=/ca.pem",
            "--env", "TS_USERSPACE=false", "--env", f"TS_HOSTNAME={role}", "--env", f"TS_AUTHKEY={key}",
            "--env", "TS_TAILSCALED_EXTRA_ARGS=--no-logs-no-support", "--tmpfs", "/var/lib/tailscale",
            "--env", "TS_STATE_DIR=/var/lib/tailscale",
            "--env", f"TS_EXTRA_ARGS=--login-server=https://{CONTROL} --accept-dns=false {arguments}",
            *options, self.images["tailscale"],
        )  # fmt: skip
        ready = wait_until(lambda: self.status(container).get("BackendState") == "Running", READY_S)
        if not ready:
            print_logs(container)
        check(ready, f"{role} joins the VPN within {READY_S} s")
        return container

    def status(self, container):
        answer = docker("exec", container, "tailscale", "status", "--json", check=False)
        return json.loads(answer.stdout) if answer.returncode == 0 else {}


def serve(container, *ports):
    for port in ports:
        docker("exec", "--detach", container, "nc", "-lk", "-p", str(port), "-e", "true")


def reached(container):
    """The destinations that answer a device."""
    return {
        name
        for name, (address, port) in DESTINATIONS.items()
        if docker("exec", container, "nc", "-z", "-w", "2", address, str(port), check=False).returncode == 0
    }


def main():
    services = rendered_compose("all")["services"]
    images = {name: services[name]["image"] for name in ("headscale", "tailscale", "traefik")}
    images["headscale"] = os.environ.get("HEADSCALE_CONTRACT_IMAGE") or images["headscale"]
    for image in images.values():
        ensure_image(image)
    print(f"headscale-contract: {images['headscale']}, {images['tailscale'].partition('@')[0]}")
    name = f"headscale-contract-{secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp)
        tailnet = Tailnet(name, project, images)
        try:
            run(tailnet, project)
        finally:
            tailnet.remove()
    finish()


def write_project(project):
    """The policy and the configuration as headscale-pre-start.sh writes them,
    without the sign-in through Authelia, nor the relays of Tailscale."""
    config = project / "config/headscale"
    config.mkdir(parents=True)
    for template in ("policy.hujson.template", "config.yaml.template"):
        (config / template).write_text((ROOT / "config/headscale" / template).read_text())
    authelia = project / AUTHELIA_TEMPLATE
    authelia.parent.mkdir(parents=True)
    authelia.write_text((ROOT / AUTHELIA_TEMPLATE).read_text())
    secret = project / "data/authelia-config/secrets/oidc_headscale_secret.txt"
    secret.parent.mkdir(parents=True)
    secret.write_text("unused\n")
    settings = {"DATA_LOCATION": f"{project}/data", "HOST_NAME": HOST_NAME, "HOST_LAN_SUBNET": LAN, "HOST_LAN_IP": PI}
    (project / ".env").write_text("".join(f"{name}={value}\n" for name, value in settings.items()))
    os.environ.update(PROJECT_DIR=str(project), ENV_FILE=str(project / ".env"))
    hook = run_sh(project, str(ROOT / "scripts/headscale-pre-start.sh"))
    check(hook.returncode == 0, f"headscale-pre-start.sh writes the policy and the configuration\n{hook.stderr}")
    rendered = (config / "config.yaml").read_text()
    rendered, oidc = re.subn(r"^oidc:\n(?:  .*\n|\n)*", "", rendered, flags=re.MULTILINE)
    rendered, relays = re.subn(r"^  urls:\n    - .*\n", "  urls: []\n", rendered, flags=re.MULTILINE)
    if (oidc, relays) != (1, 1):
        sys.exit("headscale-contract: the template no longer has one oidc section and one list of relays")
    (config / "config.yaml").write_text(rendered)
    (config / "config.yaml").chmod(0o644)


def run(tailnet, project):
    write_project(project)
    tailnet.create_networks()
    ready = tailnet.start_control()
    check(ready, "Headscale starts on the policy written before LLDAP answers")
    if not ready:
        return
    pi = tailnet.enrol(
        "pi", "stack", "--sysctl", "net.ipv4.ip_forward=1", tags=("tag:router",),
        arguments=f"--advertise-exit-node --advertise-routes={LAN},{PI}/32",
    )  # fmt: skip
    docker("network", "connect", "--ip", PI, tailnet.networks["lan"], pi)
    docker("exec", pi, "ip", "route", "add", WEBSITE, "via", ROUTER)
    serve(pi, 443, 53, 7881, 22)
    router = tailnet.run(
        "router", "--network", tailnet.networks["lan"], "--ip", ROUTER, "--cap-add", "NET_ADMIN",
        "--entrypoint", "sleep", tailnet.images["tailscale"], "infinity",
    )  # fmt: skip
    docker("exec", router, "ip", "address", "add", WEBSITE, "dev", "lo")
    serve(router, 80)
    agent = tailnet.enrol("agent", "unused", tags=("tag:headplane-agent",))
    devices = {}
    for account in ("alice", "guest"):
        devices[account] = tailnet.enrol(f"{account}s-phone", account, arguments="--accept-routes")

    hook = load_script("headscale-policy-bootstrap.py")
    hook.CONTAINER = tailnet.headscale
    hook.pilib.wait_for_health = lambda _name: True

    def follow(**groups):
        hook.lldap_groups = lambda: {name.replace("_", "-"): members for name, members in groups.items()}
        return exit_and_stderr(hook.main)

    def expect(account, wanted, why):
        def found():
            docker("exec", devices[account], "tailscale", "set", f"--exit-node={PI_ON_VPN}", check=False)
            return reached(devices[account])

        wait_until(lambda: found() == wanted, SETTLE_S)
        now = found()
        check(now == wanted, f"{why}, {account} reaches {sorted(wanted) or 'nothing'}: {sorted(now)}")

    expect("alice", set(), "before LLDAP's groups are read")
    status, messages = follow(household=["alice"], app_immich=["guest"])
    check(status == 0, f"the policy follows the groups: {messages}")
    expect("alice", EVERYTHING, "in household")
    expect("guest", SERVICES, "in app-immich")
    for device, wanted in {
        devices["alice"]: {"pi", "agent"},
        devices["guest"]: {"pi"},
        # What Headplane shows of a device beyond its name comes from there.
        agent: {"pi", "alices-phone"},
    }.items():
        seen = {peer["HostName"] for peer in (tailnet.status(device).get("Peer") or {}).values()}
        check(seen == wanted, f"{device.partition('-')[2]} sees {sorted(wanted)}: {sorted(seen)}")
    follow(household=["alice"], app_chat=["guest"])
    expect("guest", SERVICES | {"LiveKit's media"}, "in app-chat")
    follow(household=["alice"], app_kavita=["guest"])
    expect("guest", set(), "in app-kavita, whose service needs no VPN")
    # Not empty: a household that lost everyone keeps them.
    follow(household=["bob"])
    expect("alice", set(), "in no group any more")
    expect("guest", set(), "in no group any more")

    policy = project / "config/headscale/policy.hujson"
    kept = policy.read_text()
    hook.names = lambda accounts: ", ".join(json.dumps(account) for account in accounts)
    status, messages = follow(household=["alice"])
    check(status == 1 and policy.read_text() == kept, f"a policy Headscale refuses is not put in place: {messages}")


if __name__ == "__main__":
    main()
