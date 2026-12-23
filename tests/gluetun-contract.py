#!/usr/bin/env python3
"""gluetun as compose configures it, with a throwaway VPN server: what leaves by
the tunnel, what leaves without it, and who gets in.

qBittorrent and Kapowarr bind to no interface: its firewall is all that keeps
their traffic off the household's address, and the CI boot leaves it out. The
server is OpenVPN rather than WireGuard: its binary ships in gluetun's image and
needs no kernel module. gluetun-peers.py plays the containers around and the
Internet behind. Touches nothing of the running stack. CI runs it in the smoke
test job; `make gluetun-check` runs it alone, against a candidate with image=.
"""

import ipaddress
import json
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

from testlib import (
    ROOT,
    check,
    docker,
    ensure_image,
    finish,
    issue_certificate,
    pinned_image,
    pinned_python_image,
    print_logs,
    rendered_compose,
    wait_until,
)

PEERS = ROOT / "tests/gluetun-peers.py"
CONFIG = ROOT / "config/gluetun"
READY_S = 60
# Documentation ranges: never a Docker network, never a real host.
VPN_SERVER, VPN_PORT = "203.0.113.1", 1194
CARRIER = f"udp {VPN_SERVER} {VPN_PORT}"
TUNNEL, TUNNEL_CLIENT, INTERFACE = "192.0.2.0", "192.0.2.2", "tun0"
WEB, WEB6 = "198.51.100.80", "2001:db8::80"
LAN_RESOLVER = "203.0.113.53"
# gluetun's own resolvers and ping targets included.
INTERNET = (VPN_SERVER, WEB, LAN_RESOLVER, "1.1.1.1", "1.0.0.1", "8.8.8.8")
SITE = "site.contract.test"
# And what gluetun checks the certificate of: DNS over TLS, health, public IP.
NAMES = (SITE, "cloudflare-dns.com", "cloudflare.com", "github.com", "ipinfo.io")


class Lab:
    """gluetun and one container per role around it. `internet` holds the gateway's
    address: a packet that escapes the tunnel reaches no real host."""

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
        template = "{{json (index .IPAM.Config 0)}}"
        ipam = json.loads(docker("network", "inspect", "-f", template, self.name(name)).stdout)
        self.subnets[name] = ipaddress.ip_network(ipam["Subnet"])
        return ipam.get("Gateway")

    def start(self):
        """Everything but the VPN server."""
        (self.tmp / "tls").mkdir()
        issue_certificate(self.tmp / "tls", NAMES)
        # inhibit_ipv4 leaves the gateway's address to `internet`.
        self.gateway = self.create_network("frontend", "-o", "com.docker.network.bridge.inhibit_ipv4=true")
        self.create_network("shelfmark", "--internal")
        self.start_peer("internet", "frontend", "internet", WEB, *INTERNET)
        self.start_gluetun()
        self.start_peer("app", "gluetun", "app")
        self.start_peer("neighbour", "frontend", "app")
        self.start_peer("browser", "shelfmark", "app")

    def start_peer(self, role, network, *command):
        if network == "gluetun":
            attached = ["--network", f"container:{self.name(network)}"]
        else:
            attached = ["--network", self.name(network), "--dns", LAN_RESOLVER]
        docker(
            "run", "-d", "--name", self.name(role), *attached, "--user", "0:0", "-v", f"{PEERS}:/peers.py:ro",
            "-v", f"{self.tmp}/tls:/tls:ro", "-e", "SSL_CERT_FILE=/tls/ca-cert.pem",
            "--entrypoint", "python3", self.python_image, "/peers.py", *command,
        )  # fmt: skip

    def config_directory(self):
        directory = self.tmp / "config"
        directory.mkdir()
        # Another subnet: Docker refuses the real one where the stack runs.
        rules = (CONFIG / "iptables-post-rules.txt").read_text()
        rules = rules.replace(self.shelfmark_subnet, str(self.subnets["shelfmark"]))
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
        options = [
            *(f"--env={name}={value}" for name, value in environment.items()),
            *(f"--cap-add={capability}" for capability in self.gluetun["cap_add"]),
            *(f"--device={device['source']}" for device in self.gluetun["devices"]),
        ]
        for volume in self.gluetun["volumes"]:
            source, target = Path(volume["source"]), volume["target"]
            if source.is_relative_to(CONFIG):
                target = f"{config / source.relative_to(CONFIG)}:{target}:ro"
            options += ["-v", target]
        aliases = "".join(f",alias={alias}" for alias in self.gluetun["networks"]["shelfmark"]["aliases"])
        docker(
            "run", "-d", "--name", self.name("gluetun"), "--network", self.name("frontend"),
            "--network", f"name={self.name('shelfmark')}{aliases}",
            "--dns", LAN_RESOLVER, "-v", f"{self.tmp}/tls:/tls:ro", *options, self.image,
        )  # fmt: skip

    def start_vpn_server(self):
        """With the Internet's addresses, which outlive the server."""
        addresses = [*(f"{address} dev lo" for address in INTERNET), f"{self.gateway} dev eth0"]
        script = "\n".join([
            "set -e",
            *(f"ip addr add {address}" for address in addresses),
            # The image names them openvpn2.5, openvpn2.6...
            'openvpn="$(ls /usr/sbin/openvpn* | sort -V | tail -n 1)"',
            f'exec "$openvpn" --dev tun --topology subnet --server {TUNNEL} 255.255.255.0 --proto udp '
            f"--local {VPN_SERVER} --port {VPN_PORT} --push 'redirect-gateway def1' --keepalive 5 20 "
            "--ca /tls/ca-cert.pem --cert /tls/cert.pem --key /tls/key.pem --dh none --verify-client-cert none "
            # OpenVPN appends the path of a file with the username and password.
            f"--script-security 2 --auth-user-pass-verify '/bin/grep -qx {self.password}' via-file",
        ])  # fmt: skip
        docker(
            "run", "-d", "--name", self.name("vpn"), "--network", f"container:{self.name('internet')}",
            "--cap-add", "NET_ADMIN", "--device", "/dev/net/tun", "-v", f"{self.tmp}/tls:/tls:ro",
            "--entrypoint", "sh", self.image, "-c", script,
        )  # fmt: skip

    def add_ipv6(self):
        """Once the tunnel is up: gluetun has to boot on IPv4 alone, as in compose."""
        self.create_network("ipv6", "--ipv4=false", "--ipv6")
        for role in ("gluetun", "neighbour"):
            docker("network", "connect", self.name("ipv6"), self.name(role))
        # Its firewall drops the gateway's announcements, and an unknown gateway
        # would hide a packet let out.
        script = 'set -- $(ip -6 route show default) && ip neigh add "$3" dev "$5" lladdr 02:00:00:00:00:01'
        docker("exec", self.name("gluetun"), "sh", "-c", script)

    def cut_tunnel(self):
        docker("stop", "-t", "2", self.name("vpn"))
        docker("exec", self.name("gluetun"), "pkill", "openvpn")
        exists = ("exec", self.name("app"), "test", "-e", f"/sys/class/net/{INTERFACE}")
        return wait_until(lambda: docker(*exists, check=False).returncode == 1, READY_S)

    def healthy(self):
        command = self.gluetun["healthcheck"]["test"][1:]
        return docker("exec", self.name("gluetun"), *command, check=False).returncode == 0

    def ask(self, role, *command):
        return json.loads(docker("exec", self.name(role), "python3", "/peers.py", *command).stdout)

    def get(self, role, url, proxy=None):
        """(status, answer); the status is 0 when nothing answers."""
        status, body = self.ask(role, "get", url, *([proxy] if proxy else []))
        try:
            return status, json.loads(body)
        except ValueError:
            return status, {"error": body}

    def address(self, role):
        """On frontend, in IPv4: the name also gives an IPv6 one after add_ipv6."""
        template = f'{{{{(index .NetworkSettings.Networks "{self.name("frontend")}").IPAddress}}}}'
        return docker("inspect", "-f", template, self.name(role)).stdout.strip()

    def escape(self, role, own_address):
        """The ways out <role> got an answer by, and where all of them go."""
        return self.ask(role, "escape", WEB, WEB6, LAN_RESOLVER, own_address)

    def left(self, role):
        """Where packets from <role>'s namespace went, local networks aside."""
        outside = set()
        for line in docker("logs", self.name(role)).stdout.splitlines():
            protocol, host, port = json.loads(line)
            address = ipaddress.ip_address(host)
            local = any(address in subnet for subnet in self.subnets.values())
            if not (local or address.is_multicast or address.is_link_local):
                outside.add(f"{protocol} {host} {port}")
        return outside

    def remove(self):
        docker("rm", "-f", "-v", *map(self.name, self.ROLES), check=False)
        docker("network", "rm", *map(self.name, self.NETWORKS), check=False)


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
    found = lab.ask("neighbour", "knock", lab.address("gluetun"), *exposed)
    check(found == exposed, f"frontend reaches every port compose exposes, {exposed} (reached {found})")
    ports = lab.ask("app", "listening")
    found = set(lab.ask("browser", "knock", "gluetun.docker", *ports, "dns"))
    # qBittorrent's WebUI and the HTTP proxy.
    check(found == {"8080", "8888"}, f"shelfmark reaches 8080 and 8888 alone (reached {sorted(found)})")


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
    wait_until(lambda: public_ip(lab)[1].get("public_ip"), READY_S)
    status, answer = public_ip(lab)
    check(answer.get("public_ip") == TUNNEL_CLIENT, f"the control server gives the public IP (HTTP {status} {answer})")
    # The other two fields of Homepage's widget.
    check(answer.get("country") and answer.get("region"), f"  with its country and region (got {answer})")
    status, _ = control_server(lab, "/v1/vpn/settings")
    check(status in (401, 403), f"  and refuses the VPN settings without credentials (HTTP {status})")


def check_open_connection(lab):
    """Holds the instant of a cut when the tunnel has lost its routes, not yet its address."""
    command = ["docker", "exec", "-i", lab.name("app"), "python3", "/peers.py", "hold", WEB]
    holder = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    check(holder.stdout.readline(), "qBittorrent opens a connection through the tunnel")
    docker("exec", lab.name("gluetun"), "ip", "route", "flush", "dev", INTERFACE)
    holder.communicate("\n")
    # For the packets to reach the log.
    time.sleep(1)
    left = lab.left("app") - {CARRIER}
    check(not left, f"  which does not go on outside it when its routes are gone (left: {sorted(left)})")


def check_cut(lab):
    if not lab.cut_tunnel():
        check(False, "the tunnel's interface goes away with its server")
        return
    answered, _ = lab.escape("app", lab.address("gluetun"))
    check(not answered, f"tunnel cut, nothing qBittorrent tries gets an answer (got one by: {answered})")
    status, page = lab.get("browser", f"http://{WEB}/", proxy="http://gluetun.docker:8888")
    check("ip" not in page, f"  nor what goes through the proxy (HTTP {status} {page})")
    left = lab.left("app") - {CARRIER}
    check(not left, f"  and nothing leaves over IPv4, IPv6 or DNS (left: {sorted(left)})")
    status, answer = public_ip(lab)
    # Uptime Kuma's "vpn public ip" monitor looks for a dot.
    found = "." in str(answer.get("public_ip"))
    check(not found, f"  and the control server has no public IP to give (HTTP {status} {answer})")

    _, destinations = lab.escape("neighbour", lab.address("neighbour"))
    unseen = set(destinations) - lab.left("neighbour")
    check(not unseen, f"the same attempts do leave a container without gluetun (not seen: {sorted(unseen)})")


def run(lab):
    lab.start()
    check(not lab.healthy(), "the health check fails while there is no tunnel")
    lab.start_vpn_server()
    if not wait_until(lab.healthy, READY_S):
        print_logs(lab.name("gluetun"))
        check(False, f"the health check passes within {READY_S} s of the tunnel")
        return
    check_control_server(lab)
    lab.add_ipv6()
    check_tunnel(lab)
    check_who_gets_in(lab)
    check_proxy(lab)
    check_open_connection(lab)
    check_cut(lab)


def main():
    image = pinned_image("gluetun", "GLUETUN_CONTRACT_IMAGE")
    python_image = pinned_python_image()
    for needed in (image, python_image):
        ensure_image(needed)
    print(f"gluetun-contract: {image}")
    with tempfile.TemporaryDirectory() as tmp:
        lab = Lab(Path(tmp), image, python_image)
        try:
            run(lab)
        except subprocess.CalledProcessError as error:
            print_logs(lab.name("gluetun"))
            check(False, f"{' '.join(error.cmd[:3])} succeeds: {error.stderr.strip()[-500:]}")
        finally:
            lab.remove()
            finish()


if __name__ == "__main__":
    main()
