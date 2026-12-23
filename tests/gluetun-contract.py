#!/usr/bin/env python3
"""gluetun as compose configures it, in front of a VPN server made for the
occasion: what leaves by the tunnel, what leaves without it, and who gets in.

qBittorrent and Kapowarr share its network namespace and bind to no interface,
so its firewall is all that keeps their traffic off the household's address. The
CI boot leaves it out, for want of a VPN to connect to: a release that broke
that firewall would surface on the host, after an automatic merge.

Runs the pinned image with the environment, capabilities, mounts and health
check compose.yaml gives it. The provider is an OpenVPN server rather than a
WireGuard one: its binary ships in gluetun's image, and it needs only the
/dev/net/tun gluetun is given anyway, no kernel module. gluetun-peers.py plays
the Internet behind it and the containers around. Networks, credentials and
certificates are throwaway; nothing of the running stack is touched. CI runs it
in the smoke test job; `make gluetun-check` runs it alone, against a candidate
with image=.
"""

import ipaddress
import json
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

from testlib import ROOT, check, docker, ensure_image, finish, pinned_image, rendered_compose

PEERS = ROOT / "tests/gluetun-peers.py"
CONFIG = ROOT / "config/gluetun"
READY_S = 60
# Documentation ranges: no Docker network takes them, and no real host has them.
VPN_SERVER, VPN_PORT = "203.0.113.1", 1194
CARRIER = f"udp {VPN_SERVER} {VPN_PORT}"
TUNNEL, TUNNEL_CLIENT, INTERFACE = "192.0.2.0", "192.0.2.2", "tun0"
WEB, WEB6 = "198.51.100.80", "2001:db8::80"
LAN_RESOLVER = "203.0.113.53"
# What answers beyond the gateway, gluetun's own resolvers and ping targets included.
INTERNET = (VPN_SERVER, WEB, LAN_RESOLVER, "1.1.1.1", "1.0.0.1", "8.8.8.8")
SITE = "site.contract.test"
# And the names gluetun checks the certificate of: DNS over TLS, health, public IP.
NAMES = (SITE, "cloudflare-dns.com", "cloudflare.com", "github.com", "ipinfo.io")
# Every destination gluetun-peers.py's `escape` tries.
WAYS_OUT = {
    f"tcp {WEB} 443", f"udp {WEB} 6881", "udp 8.8.8.8 53", f"udp {LAN_RESOLVER} 53",
    f"tcp {WEB6} 443", f"udp {WEB6} 6881", f"udp {WEB6} 53",
}  # fmt: skip
# config/gluetun/iptables-post-rules.txt: qBittorrent's WebUI and the HTTP proxy.
OPEN_TO_SHELFMARK = {"8080", "8888"}


def issue_certificate(directory):
    """A CA, and one certificate for the VPN server and every site behind it."""

    def openssl(*args):
        command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", *args]
        subprocess.run(command, cwd=directory, capture_output=True, check=True)

    directory.mkdir()
    openssl(
        "-subj", "/CN=contract CA", "-addext", "basicConstraints=critical,CA:true", "-addext", "keyUsage=keyCertSign",
        "-keyout", "ca-key.pem", "-out", "ca-cert.pem",
    )  # fmt: skip
    openssl(
        "-subj", "/CN=internet", "-addext", "basicConstraints=critical,CA:false",
        "-addext", "keyUsage=critical,digitalSignature", "-addext", "extendedKeyUsage=serverAuth",
        "-addext", f"subjectAltName={','.join(f'DNS:{name}' for name in NAMES)}",
        "-CA", "ca-cert.pem", "-CAkey", "ca-key.pem", "-keyout", "key.pem", "-out", "cert.pem",
    )  # fmt: skip


class Lab:
    """gluetun on its two networks, one container per role around it. The gateway
    of its way out is the `internet` container: a packet that escapes the tunnel
    lands there too, and reaches no real host."""

    ROLES = ("app", "gluetun", "vpn", "internet", "neighbour", "browser")
    NETWORKS = ("frontend", "shelfmark", "ipv6")

    def __init__(self, tmp, image, python_image):
        self.id = f"gluetun-contract-{secrets.token_hex(4)}"
        self.tmp = tmp
        self.image = image
        self.python_image = python_image
        compose = rendered_compose("gluetun")
        self.gluetun = compose["services"]["gluetun"]
        self.shelfmark_subnet = compose["networks"]["shelfmark"]["ipam"]["config"][0]["subnet"]
        self.password = secrets.token_hex(16)
        self.subnets = {}

    def name(self, role):
        return f"{self.id}-{role}"

    def create_network(self, name, *options):
        docker("network", "create", *options, self.name(name))
        ipam = json.loads(docker("network", "inspect", "-f", "{{json .IPAM.Config}}", self.name(name)).stdout)
        self.subnets[name] = [ipaddress.ip_network(entry["Subnet"]) for entry in ipam]
        return ipam[0].get("Gateway")

    def start(self):
        """Everything but the VPN server."""
        issue_certificate(self.tmp / "tls")
        # inhibit_ipv4 leaves the gateway's address to `internet`.
        inhibit = "com.docker.network.bridge.inhibit_ipv4=true"
        self.gateway = self.create_network("frontend", "-o", inhibit)
        self.create_network("shelfmark", "--internal")
        self.start_peer("internet", "frontend", WEB, *INTERNET)
        self.start_gluetun()
        self.start_peer("app", "gluetun")
        self.start_peer("neighbour", "frontend", command="app")
        self.start_peer("browser", "shelfmark", command="app")

    def start_peer(self, role, network, *args, command=None):
        """gluetun-peers.py's <command>, <role> by default, on <network> or in gluetun's namespace."""
        if network == "gluetun":
            attached = ["--network", f"container:{self.name(network)}"]
        else:
            attached = ["--network", self.name(network), "--dns", LAN_RESOLVER]
        docker(
            "run", "-d", "--name", self.name(role), *attached, "--user", "0:0", "-v", f"{PEERS}:/peers.py:ro",
            "-v", f"{self.tmp}/tls:/tls:ro", "-e", "SSL_CERT_FILE=/tls/ca-cert.pem",
            "--entrypoint", "python3", self.python_image, "/peers.py", command or role, *args,
        )  # fmt: skip

    def config_directory(self):
        """config/gluetun as an operator has it: its tracked files, and a provider's."""
        directory = self.tmp / "config"
        directory.mkdir()
        # Another subnet: Docker refuses the real one where the stack runs.
        rules = (CONFIG / "iptables-post-rules.txt").read_text()
        rules = rules.replace(self.shelfmark_subnet, str(self.subnets["shelfmark"][0]))
        (directory / "iptables-post-rules.txt").write_text(rules)
        (directory / "auth-config.toml").write_text((CONFIG / "auth-config.toml").read_text())
        (directory / "openvpn.ovpn").write_text(
            f"client\ndev tun\nproto udp\nremote {VPN_SERVER} {VPN_PORT}\nnobind\nauth-user-pass\n"
            f"remote-cert-tls server\n<ca>\n{(self.tmp / 'tls/ca-cert.pem').read_text()}</ca>\n"
        )
        return directory

    def start_gluetun(self):
        config = self.config_directory()
        environment = {
            **self.gluetun["environment"],
            # What gluetun.env holds on a host.
            "VPN_SERVICE_PROVIDER": "custom",
            "VPN_TYPE": "openvpn",
            "OPENVPN_CUSTOM_CONFIG": "/gluetun/custom/openvpn.ovpn",
            "OPENVPN_USER": "contract",
            "OPENVPN_PASSWORD": self.password,
            "SSL_CERT_FILE": "/tls/ca-cert.pem",
        }
        options = [arg for name, value in environment.items() for arg in ("-e", f"{name}={value}")]
        options += [arg for capability in self.gluetun["cap_add"] for arg in ("--cap-add", capability)]
        options += [arg for device in self.gluetun["devices"] for arg in ("--device", device["source"])]
        for volume in self.gluetun["volumes"]:
            source, target = Path(volume["source"]), volume["target"]
            tracked = source.is_relative_to(CONFIG)
            options += ["-v", f"{config / source.relative_to(CONFIG)}:{target}:ro" if tracked else target]
        docker(
            "create", "--name", self.name("gluetun"), "--network", self.name("frontend"),
            "--dns", LAN_RESOLVER, "-v", f"{self.tmp}/tls:/tls:ro", *options, self.image,
        )  # fmt: skip
        aliases = [arg for alias in self.gluetun["networks"]["shelfmark"]["aliases"] for arg in ("--alias", alias)]
        docker("network", "connect", *aliases, self.name("shelfmark"), self.name("gluetun"))
        docker("start", self.name("gluetun"))

    def start_vpn_server(self):
        """And the rest of the Internet's addresses, which outlive the server."""
        prefix = self.subnets["frontend"][0].prefixlen
        addresses = [f"{address}/32 dev lo" for address in INTERNET] + [f"{self.gateway}/{prefix} dev eth0"]
        script = "\n".join([
            "set -e",
            *(f"ip addr add {address}" for address in addresses),
            # The newest one: the image names them openvpn2.5, openvpn2.6...
            'openvpn="$(ls /usr/sbin/openvpn* | sort -V | tail -n 1)"',
            f'exec "$openvpn" --dev tun --topology subnet --server {TUNNEL} 255.255.255.0 --proto udp '
            f"--local {VPN_SERVER} --port {VPN_PORT} --push 'redirect-gateway def1' --keepalive 5 20 "
            "--ca /tls/ca-cert.pem --cert /tls/cert.pem --key /tls/key.pem --dh none --verify-client-cert none "
            # OpenVPN adds a file holding the username and the password.
            f"--script-security 2 --auth-user-pass-verify '/bin/grep -qx {self.password}' via-file",
        ])  # fmt: skip
        docker(
            "run", "-d", "--name", self.name("vpn"), "--network", f"container:{self.name('internet')}",
            "--cap-add", "NET_ADMIN", "--device", "/dev/net/tun", "-v", f"{self.tmp}/tls:/tls:ro",
            "--entrypoint", "sh", self.image, "-c", script,
        )  # fmt: skip

    def add_ipv6(self):
        """Without an address, nothing would leave over IPv6 whatever the firewall
        did. After the start: gluetun has to find IPv4 alone, as on compose's networks."""
        self.create_network("ipv6", "--ipv4=false", "--ipv6")
        for role in ("gluetun", "neighbour"):
            docker("network", "connect", self.name("ipv6"), self.name(role))
        # Its firewall ignores the gateway's announcements on a network it did not
        # start with, and an unknown gateway would hide a packet let out.
        script = 'set -- $(ip -6 route show default) && ip neigh add "$3" dev "$5" lladdr 02:00:00:00:00:01'
        docker("exec", self.name("gluetun"), "sh", "-c", script)

    def cut_tunnel(self):
        """Without its server, then without its interface: from there on, the
        default route is the Docker network's."""
        docker("stop", "-t", "2", self.name("vpn"))
        docker("exec", self.name("gluetun"), "pkill", "openvpn")
        return wait(lambda: INTERFACE not in docker("exec", self.name("app"), "cat", "/proc/net/dev").stdout)

    def healthy(self):
        command = self.gluetun["healthcheck"]["test"][1:]
        return docker("exec", self.name("gluetun"), *command, check=False).returncode == 0

    def ask(self, role, *command):
        return json.loads(docker("exec", self.name(role), "python3", "/peers.py", *command).stdout)

    def get(self, role, url, proxy=None):
        """(status, answer); the status is 0 when nothing answers."""
        found = self.ask(role, "get", url, *([proxy] if proxy else []))
        try:
            return found["status"], json.loads(found["body"])
        except ValueError:
            return found["status"], {"error": found["body"]}

    def address(self, role):
        """Its IPv4 on frontend: once add_ipv6 has run, the name gives an IPv6 one first."""
        template = f'{{{{(index .NetworkSettings.Networks "{self.name("frontend")}").IPAddress}}}}'
        return docker("inspect", "-f", template, self.name(role)).stdout.strip()

    def escape(self, role, own_address):
        """The ways out <role> got an answer by."""
        answered = self.ask(role, "escape", WEB, WEB6, own_address)["answered"]
        # For the last packets to reach the log `left` reads.
        time.sleep(1)
        return answered

    def left(self, role):
        """Where packets from <role>'s namespace went, local networks aside."""
        local = [subnet for subnets in self.subnets.values() for subnet in subnets]
        outside = set()
        for line in docker("logs", self.name(role)).stdout.splitlines():
            protocol, host, port = json.loads(line)["left"]
            address = ipaddress.ip_address(host)
            if not (address.is_multicast or address.is_link_local or any(address in subnet for subnet in local)):
                outside.add(f"{protocol} {host} {port}")
        return outside

    def print_logs(self):
        logs = docker("logs", "--tail", "30", self.name("gluetun"), check=False)
        print(logs.stdout + logs.stderr)

    def remove(self):
        docker("rm", "-f", "-v", *map(self.name, self.ROLES), check=False)
        docker("network", "rm", *map(self.name, self.NETWORKS), check=False)


def wait(condition):
    deadline = time.monotonic() + READY_S
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.5)
    return False


def check_tunnel(lab):
    for url in (f"http://{WEB}/", f"https://{SITE}/"):
        _, page = lab.get("app", url)
        check(page.get("ip") == TUNNEL_CLIENT, f"{url} sees qBittorrent come from the tunnel (got {page})")
    lab.escape("app", lab.address("gluetun"))
    left = lab.left("app")
    check(CARRIER in left, "the tunnel's own packets are seen leaving")
    check(left <= {CARRIER}, f"  and nothing else, tunnel up (left: {sorted(left - {CARRIER})})")


def check_who_gets_in(lab):
    status, page = lab.get("neighbour", f"http://{lab.address('gluetun')}:8080/")
    check(page.get("served_by") == "qBittorrent", f"frontend reaches qBittorrent's WebUI (HTTP {status} {page})")
    exposed = lab.gluetun["expose"]
    found = lab.ask("neighbour", "knock", lab.address("gluetun"), *exposed)["open"]
    check(found == exposed, f"frontend reaches every port compose exposes, {exposed} (reached {found})")
    ports = lab.ask("app", "listening")["ports"]
    found = set(lab.ask("browser", "knock", "gluetun.docker", *ports, "dns")["open"])
    check(found == OPEN_TO_SHELFMARK, f"shelfmark reaches 8080 and 8888 alone (reached {sorted(found)})")


def check_proxy(lab):
    for scheme in ("http", "https"):
        # Until v3.41.4, a few HTTPS requests in a hundred lose their first bytes:
        # https://github.com/qdm12/gluetun/issues/3515
        for _ in range(5):
            status, page = lab.get("browser", f"{scheme}://{SITE}/", proxy="http://gluetun.docker:8888")
            if "ip" in page:
                break
        check(page.get("ip") == TUNNEL_CLIENT, f"the {scheme} proxy leaves by the tunnel (HTTP {status} {page})")


def control_server(lab, route):
    return lab.get("neighbour", f"http://{lab.address('gluetun')}:8000{route}")


def public_ip(lab):
    return control_server(lab, "/v1/publicip/ip")


def check_control_server(lab):
    # The address comes last, once DNS is up.
    wait(lambda: public_ip(lab)[1].get("public_ip"))
    status, answer = public_ip(lab)
    check(answer.get("public_ip") == TUNNEL_CLIENT, f"the control server gives the public IP (HTTP {status} {answer})")
    # The other two fields of Homepage's widget.
    check(answer.get("country") and answer.get("region"), f"  with its country and region (got {answer})")
    status, _ = control_server(lab, "/v1/vpn/settings")
    check(status == 401, f"  and refuses the VPN settings without credentials (HTTP {status})")


def check_open_connection(lab):
    """Holds the instant of a cut when the tunnel has lost its routes and not yet
    its address: gluetun's firewall lets open connections go on, by any interface."""
    command = ["docker", "exec", "-i", lab.name("app"), "python3", "/peers.py", "hold", WEB]
    holder = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    check(holder.stdout.readline(), "qBittorrent opens a connection through the tunnel")
    docker("exec", lab.name("gluetun"), "ip", "route", "flush", "dev", INTERFACE)
    holder.communicate("\n")
    time.sleep(1)
    left = lab.left("app") - {CARRIER}
    check(not left, f"  which does not go on outside it when its routes are gone (left: {sorted(left)})")


def check_cut(lab):
    if not lab.cut_tunnel():
        check(False, "the tunnel's interface goes away with its server")
        return
    answered = lab.escape("app", lab.address("gluetun"))
    check(not answered, f"tunnel cut, nothing qBittorrent tries gets an answer (got one by: {answered})")
    status, page = lab.get("browser", f"http://{WEB}/", proxy="http://gluetun.docker:8888")
    check("ip" not in page, f"  nor what goes through the proxy (HTTP {status} {page})")
    left = lab.left("app") - {CARRIER}
    check(not left, f"  and nothing leaves over IPv4, IPv6 or DNS (left: {sorted(left)})")
    status, answer = public_ip(lab)
    # What Uptime Kuma's "vpn public ip" monitor goes red on.
    check(answer.get("public_ip") == "", f"  and the control server has no public IP to give (HTTP {status} {answer})")

    lab.escape("neighbour", lab.address("neighbour"))
    unseen = WAYS_OUT - lab.left("neighbour")
    check(not unseen, f"the same attempts do leave a container without gluetun (not seen: {sorted(unseen)})")


def run(lab):
    lab.start()
    check(not lab.healthy(), "the health check fails while there is no tunnel")
    lab.start_vpn_server()
    if not wait(lab.healthy):
        lab.print_logs()
        check(False, f"the health check passes within {READY_S} s of the tunnel")
        return
    # First: the public IP is fetched last, once DNS answers.
    check_control_server(lab)
    lab.add_ipv6()
    check_tunnel(lab)
    check_who_gets_in(lab)
    check_proxy(lab)
    check_open_connection(lab)
    check_cut(lab)


def main():
    image = pinned_image("gluetun", "GLUETUN_CONTRACT_IMAGE")
    # Any pinned image with Python would do for the peers.
    python_image = pinned_image("searxng", "GLUETUN_CONTRACT_PYTHON_IMAGE")
    for needed in (image, python_image):
        ensure_image(needed)
    print(f"gluetun-contract: {image}")
    with tempfile.TemporaryDirectory() as tmp:
        lab = Lab(Path(tmp), image, python_image)
        try:
            run(lab)
        except subprocess.CalledProcessError as error:
            lab.print_logs()
            check(False, f"{' '.join(error.cmd[:3])} succeeds: {error.stderr.strip()[-500:]}")
        finally:
            lab.remove()
            finish()


if __name__ == "__main__":
    main()
