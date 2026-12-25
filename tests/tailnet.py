#!/usr/bin/env python3
"""The tailnet on the running stack, once its hooks have run: the Pi's node is
online with its routes approved, the exit node's IPv6 rules match the IPv4 ones,
Homepage's tile asks for that node, Headplane works with the API key it was
given, and the policy stays valid when two accounts share an address.
Who that policy lets in is headscale-contract.py's to check.

CI runs it after each pass of the hooks: the second must add nothing. Then with
--after-reset, once `make headscale-reset` has enrolled both nodes a second time.
"""

import json
import re
import subprocess
import sys

from testlib import ROOT, check, docker, finish, load_script, run_sh, shell_value, wait_until

get_env_value = load_script("pilib.py").get_env_value

ONLINE_TIMEOUT_S = 90
TAILNET4, TAILNET6 = "100.64.0.0/10", "fd7a:115c:a1e0::/48"
# ChromeOS's containers: the one IPv4 rule with no IPv6 counterpart.
CHROMEOS = "100.115.92.0/23"
CHAINS = (("filter", "ts-input"), ("filter", "ts-forward"), ("nat", "ts-postrouting"))


def headscale(what):
    return json.loads(docker("exec", "pi-headscale", "headscale", what, "list", "--output", "json").stdout) or []


def online_node(name):
    """The one node called <name>, checked to be alone and online; {} when there is none."""

    def nodes():
        return [node for node in headscale("nodes") if node["name"] == name]

    online = wait_until(lambda: any(node.get("online") for node in nodes()), ONLINE_TIMEOUT_S)
    found = nodes()
    check(online and len(found) == 1, f"one {name} node, and it is online: {[node.get('online') for node in found]}")
    return found[0] if found else {}


def rules(command, table, chain):
    listed = subprocess.run(["sudo", command, "-t", table, "-S", chain], capture_output=True, text=True)
    return [rule for rule in listed.stdout.splitlines() if rule.startswith("-A ")]


def parent_of(chain):
    return chain.removeprefix("ts-").upper()


def check_dns_server(node):
    template = (ROOT / "config/headscale/config.yaml.template").read_text()
    servers = re.findall(r"^ +global:\n +- (\S+)$", template, re.MULTILINE)
    check(servers == node["ip_addresses"][:1], f"clients' DNS server {servers} is the Pi: {node['ip_addresses']}")


def check_routes(node):
    subnet = get_env_value("HOST_LAN_SUBNET") or "192.168.1.0/24"
    expected = {subnet, f"{get_env_value('HOST_LAN_IP')}/32", "0.0.0.0/0", "::/0"}
    approved = set(node.get("approved_routes", []))
    check(approved == expected, f"the policy approved {sorted(expected)}: {sorted(approved)}")


def run_ipv6_hook():
    ran = run_sh(ROOT, str(ROOT / "scripts/tailscale-post-start.sh"))
    return ran.stdout + ran.stderr


def compare_ipv6_rules(node, backend, when):
    address4, address6 = node["ip_addresses"]
    for table, chain in CHAINS:
        expected = [
            rule.replace(TAILNET4, TAILNET6).replace(f"{address4}/32", f"{address6}/128")
            for rule in rules(f"iptables-{backend}", table, chain)
            if CHROMEOS not in rule
        ]
        mirrored = rules(f"ip6tables-{backend}", table, chain)
        check(expected and mirrored == expected, f"{chain} is the same in IPv6 {when}: {mirrored}, not {expected}")
        parent = parent_of(chain)
        jumps = rules(f"ip6tables-{backend}", table, parent).count(f"-A {parent} -j {chain}")
        check(jumps == 1, f"{parent} jumps to {chain} once in IPv6 {when}, not {jumps} times")


def check_ipv6_rules(node, from_nothing):
    backend = next((name for name in ("legacy", "nft") if rules(f"iptables-{name}", *CHAINS[-1])), None)
    check(backend, "tailscaled installed its IPv4 rules")
    if not backend:
        return
    logged = docker("logs", "pi-tailscale")
    check("v6nat = true" in logged.stdout + logged.stderr, "tailscaled found the IPv6 tables the host loads for it")
    compare_ipv6_rules(node, backend, "after the hooks")
    again = run_ipv6_hook()
    check(not again, f"a second run of the hook has nothing to change: {again}")
    if not from_nothing:
        return
    # What tailscaled leaves when it starts without those tables.
    for table, chain in CHAINS:
        for command in (("-D", parent_of(chain), "-j", chain), ("-F", chain), ("-X", chain)):
            subprocess.run(["sudo", f"ip6tables-{backend}", "-t", table, *command], check=True)
    run_ipv6_hook()
    compare_ipv6_rules(node, backend, "when the hook builds them")


def check_homepage_tile(node):
    stored = (ROOT / "config/homepage/secrets/headscale_node_id").read_text().strip()
    check(stored == str(node["id"]), f"Homepage's tile asks for the Pi's node, {node['id']}: {stored!r}")


def check_enrolled_once():
    enrolments = [key for key in headscale("preauthkeys") if key.get("acl_tags") == ["tag:router"]]
    check(len(enrolments) == 1, f"one key was minted to enrol the Pi, not {len(enrolments)}")


def check_shared_address():
    """Two accounts with EMAIL for address, as when LLDAP's `admin` joins a device."""
    cli = ("exec", "pi-headscale", "headscale")
    names = ("same-address-1", "same-address-2")
    for name in names:
        docker(*cli, "users", "create", name, "--email", get_env_value("EMAIL"))
    checked = docker(*cli, "policy", "check", "--file", "/etc/headscale/policy.hujson", check=False)
    for name in names:
        docker(*cli, "users", "destroy", "--name", name, "--force")
    check(checked.returncode == 0, f"the policy is valid with two accounts on one address: {checked.stderr}")


def check_nothing_twice():
    users = [user["name"] for user in headscale("users")]
    check(users == [shell_value("lib.sh", "HEADSCALE_USER")], f"one user, the stack's own: {users}")
    api_keys = len(headscale("apikeys"))
    check(api_keys == 2, f"two API keys, Headplane's and Homepage's, not {api_keys}")


def check_no_reusable_key():
    reusable = [key["id"] for key in headscale("preauthkeys") if key.get("reusable")]
    check(not reusable, f"no preauth key registers more than one device: {reusable}")


def main():
    after_reset = "--after-reset" in sys.argv
    node = online_node("tailscale")
    if node:
        check_dns_server(node)
        check_routes(node)
        # Last of CI's three runs: the second sees tailscaled's own chains.
        check_ipv6_rules(node, from_nothing=after_reset)
        check_homepage_tile(node)
    # Headplane enrols its agent itself, with the API key from the hook and a tag
    # of its own, which the policy has to name for the agent to see any device.
    tags = online_node("headplane-agent").get("tags")
    policy = (ROOT / "config/headscale/policy.hujson").read_text()
    check(tags and all(f'"{tag}": []' in policy for tag in tags), f"the policy names its agent's tag: {tags}")
    if not after_reset:
        check_enrolled_once()
    check_shared_address()
    check_nothing_twice()
    check_no_reusable_key()
    finish()


if __name__ == "__main__":
    main()
