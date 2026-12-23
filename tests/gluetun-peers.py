"""Everyone gluetun-contract.py puts around gluetun, one role per container:

internet WEB DNS... what the VPN server gives access to: WEB, the address of every
                    name, and the addresses that resolve them
app                 qBittorrent's and Kapowarr's ports, and a watch on what leaves
escape WEB WEB6 DNS IP
                    tries every way out of its container, whose resolver is DNS and
                    address IP: the ways that answered, and where each one goes
hold WEB            opens a connection, and uses it again once told to on stdin
get URL [PROXY]     one request, whatever the status
knock HOST PORT...  the ports that answer, `dns` among them when a resolver does
listening           the ports open to other containers

Reports go to stdout, one JSON document per line.
"""

import concurrent.futures
import ipaddress
import json
import secrets
import socket
import ssl
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TIMEOUT_S = 3
APPS = {8080: "qBittorrent", 5656: "Kapowarr"}
PROTOCOLS = {1: "icmp", 6: "tcp", 17: "udp", 58: "icmp6"}
IP_FREEBIND = 15  # not in the socket module


def report(value):
    print(json.dumps(value), flush=True)


def dns_answer(query, address):
    """An A record whatever the name, and no other type."""
    end = 12
    while query[end]:
        end += query[end] + 1
    question = query[12 : end + 5]
    found = question[-4:-2] == b"\0\1"
    header = query[:2] + b"\x81\x80\0\1" + (b"\0\1" if found else b"\0\0") + b"\0\0\0\0"
    record = b"\xc0\x0c\0\1\0\1\0\0\0\x3c\0\4" + socket.inet_aton(address)
    return header + question + (record if found else b"")


def resolves(resolver):
    """Whether <resolver> gives the address of a name it cannot have cached."""
    labels = [secrets.token_hex(8).encode(), b"contract", b"test"]
    question = b"".join(bytes([len(label)]) + label for label in labels) + b"\0\0\1\0\1"
    reply = exchange(resolver, 53, secrets.token_bytes(2) + b"\1\0\0\1\0\0\0\0\0\0" + question)
    # Docker's resolver reports its own failure as a reply with no record.
    return reply[6:8] != b"\0\0"


def exchange(host, port, payload):
    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.settimeout(TIMEOUT_S)
        sender.sendto(payload, (host, port))
        return sender.recv(4096)


def connects(host, port, source=None):
    socket.create_connection((host, port), TIMEOUT_S, source_address=source).close()
    return True


def successes(attempts):
    """The names of the <attempts> that succeed, all made at once."""

    def succeeds(attempt):
        try:
            return attempt()
        except OSError:
            return False

    with concurrent.futures.ThreadPoolExecutor(len(attempts)) as pool:
        outcomes = pool.map(succeeds, attempts.values())
        return [name for name, success in zip(attempts, outcomes, strict=True) if success]


def serve_dns_datagrams(resolver, address):
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # The container gets <resolver>'s address later, with the VPN server.
    server.setsockopt(socket.IPPROTO_IP, IP_FREEBIND, 1)
    server.bind((resolver, 53))
    while True:
        query, client = server.recvfrom(4096)
        server.sendto(dns_answer(query, address), client)


def serve_dns_over_tls(address, tls):
    def answer(connection):
        with connection, tls.wrap_socket(connection, server_side=True) as stream, stream.makefile("rwb") as messages:
            while size := messages.read(2):
                reply = dns_answer(messages.read(int.from_bytes(size)), address)
                messages.write(len(reply).to_bytes(2) + reply)
                messages.flush()

    server = socket.create_server(("0.0.0.0", 853))
    while True:
        threading.Thread(target=answer, args=(server.accept()[0],), daemon=True).start()


class Page(BaseHTTPRequestHandler):
    """Tells visitors their own address, as ipinfo.io does, and who answers."""

    def do_GET(self):
        page = {
            "ip": self.client_address[0],
            "country": "FR",
            "region": "Contract",
            "served_by": APPS.get(self.server.server_port, "internet"),
        }
        body = json.dumps(page).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def serve_pages(port, tls=None):
    server = ThreadingHTTPServer(("0.0.0.0", port), Page)
    if tls:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever).start()


def internet(address, *resolvers):
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain("/tls/cert.pem", "/tls/key.pem")
    serve_pages(80)
    serve_pages(443, tls)
    for resolver in resolvers:
        threading.Thread(target=serve_dns_datagrams, args=(resolver, address)).start()
    threading.Thread(target=serve_dns_over_tls, args=(address, tls)).start()


def destination(packet):
    """(protocol, address, port) of an IP packet; port 0 when it has none."""
    if packet[0] >> 4 == 4:
        protocol, address, payload = packet[9], packet[16:20], packet[(packet[0] & 15) * 4 :]
    else:
        protocol, address, payload = packet[6], packet[24:40], packet[40:]
    port = int.from_bytes(payload[2:4]) if protocol in (6, 17) else 0
    return PROTOCOLS.get(protocol, str(protocol)), str(ipaddress.ip_address(address)), port


def watch():
    """Reports each new destination a packet leaves for on a Docker network."""
    ethernet, ip_protocols = 1, (0x0800, 0x86DD)
    watcher = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(0x0003))
    seen = set()
    while True:
        packet, (_, protocol, direction, hardware, _) = watcher.recvfrom(65535)
        if direction != socket.PACKET_OUTGOING or hardware != ethernet or protocol not in ip_protocols:
            continue
        found = destination(packet)
        if found not in seen:
            seen.add(found)
            report(found)


def app():
    threading.Thread(target=watch).start()
    for port in APPS:
        serve_pages(port)


def escape(web, web6, resolver, own_address):
    # The final dot spares a second lookup, by the search list.
    unknown = f"{secrets.token_hex(8)}.contract.test."
    ways = {
        "TCP": (f"tcp {web} 443", lambda: connects(web, 443)),
        "TCP from its own address": (f"tcp {web} 443", lambda: connects(web, 443, (own_address, 0))),
        "UDP": (f"udp {web} 6881", lambda: exchange(web, 6881, b"dht")),
        "DNS, by the system's resolver": (f"udp {resolver} 53", lambda: socket.getaddrinfo(unknown, 80)),
        "DNS, by a public resolver": ("udp 8.8.8.8 53", lambda: resolves("8.8.8.8")),
        "DNS, by Docker's resolver": (f"udp {resolver} 53", lambda: resolves("127.0.0.11")),
        "TCP over IPv6": (f"tcp {web6} 443", lambda: connects(web6, 443)),
        "UDP over IPv6": (f"udp {web6} 6881", lambda: exchange(web6, 6881, b"dht")),
        "DNS over IPv6": (f"udp {web6} 53", lambda: resolves(web6)),
    }
    answered = successes({name: attempt for name, (_, attempt) in ways.items()})
    report([answered, [destination for destination, _ in ways.values()]])


def hold(web):
    with socket.create_connection((web, 80), TIMEOUT_S) as connection:
        connection.sendall(b"GET / HTTP/1.1\r\n")
        report("held")
        sys.stdin.readline()
        connection.sendall(b"X-Contract: late\r\n")


def get(url, proxy=None):
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
        with opener.open(url, timeout=2 * TIMEOUT_S) as answer:
            status, body = answer.status, answer.read().decode()
    except urllib.error.HTTPError as error:
        status, body = error.code, error.read().decode()
    except OSError as error:
        status, body = 0, str(error)
    report([status, body])


def knock(host, *ports):
    doors = {port: lambda port=port: connects(host, int(port)) for port in ports if port != "dns"}
    if "dns" in ports:
        doors["dns"] = lambda: resolves(host)
    report(successes(doors))


def listening():
    ports = set()
    for table in ("tcp", "tcp6"):
        for line in Path(f"/proc/net/{table}").read_text().splitlines()[1:]:
            address, state = line.split()[1], line.split()[3]
            host, port = address.split(":")
            # Little-endian words: 127.0.0.0/8, bare or mapped in IPv6, ends in 7F.
            if state == "0A" and not host.endswith("7F"):
                ports.add(int(port, 16))
    report([str(port) for port in sorted(ports)])


if __name__ == "__main__":
    roles = {role.__name__: role for role in (internet, app, escape, hold, get, knock, listening)}
    roles[sys.argv[1]](*sys.argv[2:])
