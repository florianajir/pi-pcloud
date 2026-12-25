#!/usr/bin/env python3
"""What the Compose files declare about each service, and what a selection of
them costs in memory. scripts/services.sh chooses and applies the selection and
prints through here; scripts/uptime-kuma-bootstrap.sh takes its containers here.

Usage: services-catalogue.py <command>, each <list> one argument, blank-separated
    list <enabled>                 every optional service, then what the enabled cost
    report <enabled> <on> <off>    what the services just switched cost, then the total
    picker-rows <enabled> <file>   services-picker.py's rows, into <file>; prints the
                                   three figures it takes for the always-on services
    dependents <changed> <enabled> the enabled services to reconfigure with <changed>
    containers                     {container: service}, as JSON
    dump                           everything read, which $SERVICES_CATALOGUE hands to
                                   the next commands: compose takes a second to load
"""

import json
import os
import re
import subprocess
import sys
from typing import NamedTuple

from pilib import RAM_RATIO_WARN, SCRIPT_DIR, compose_render, die, host_memory, human_mib

MIB = 1024 * 1024
UNITS = {"": 1, "b": 1, "k": 1024, "m": MIB, "g": 1024 * MIB}

# Measured, the question is how much room is left. Below this share of MemTotal,
# the next service enabled is paid for in swap.
RAM_FREE_WARN_PCT = 15


class Service(NamedTuple):
    name: str
    container: str
    # Without a profile, a service runs whatever the selection says.
    optional: bool
    # homepage.group, else its companion's.
    section: str
    # pi-pcloud.companion-of: the service it is pointless without, beneath which
    # the picker indents it.
    companion: str
    # Those that name it among their profiles, so that they start with it: it cannot
    # run without them, as qbittorrent without gluetun's network namespace.
    needs: list[str]
    # pi-pcloud.reconfigure-on: the services whose enabling or disabling changes
    # what this one's hooks write.
    reconfigure_on: list[str]
    # homepage.description, or pi-pcloud.description on a service with no tile:
    # Homepage logs an error for homepage.* labels without a name and a group.
    description: str
    # mem_limit, in MiB.
    ceiling: int


def labels_of(service: dict) -> dict[str, str]:
    """Without interpolation, compose leaves them in the form the file has."""
    labels = service.get("labels") or {}
    return labels if isinstance(labels, dict) else dict(label.split("=", 1) for label in labels if "=" in label)


def ceiling_of(service: dict) -> int:
    """mem_limit as the file has it, `1.5g` or a number of bytes, in MiB."""
    size = re.fullmatch(r"([\d.]+)([bkmg]?)b?", str(service.get("mem_limit", 0)).lower())
    return int(float(size[1]) * UNITS[size[2]]) // MIB if size else 0


def read_services() -> list[Service]:
    if dumped := os.environ.get("SERVICES_CATALOGUE"):
        return [Service(*fields) for fields in json.loads(dumped)]
    # No value of .env can then be printed from here. Every service is in it,
    # whatever COMPOSE_PROFILES selects.
    declared = compose_render("--no-interpolate")
    labels = {name: labels_of(service) for name, service in declared.items()}
    services = []
    for name, service in declared.items():
        own = labels[name]
        companion = own.get("pi-pcloud.companion-of", "")
        services.append(
            Service(
                name=name,
                container=service.get("container_name") or "",
                optional=bool(service.get("profiles")),
                section=own.get("homepage.group") or labels.get(companion, {}).get("homepage.group") or "Other",
                companion=companion,
                needs=[
                    other for other in declared if other != name and name in (declared[other].get("profiles") or [])
                ],
                reconfigure_on=own.get("pi-pcloud.reconfigure-on", "").split(),
                description=own.get("homepage.description")
                or own.get("pi-pcloud.description")
                or (f"runs with {companion}" if companion else ""),
                ceiling=ceiling_of(service),
            )
        )
    return services


def by_section(services: list[Service]) -> list[Service]:
    """The optional ones as the picker lists them, a companion under its service."""
    return sorted(
        (service for service in services if service.optional),
        key=lambda service: (service.section, service.companion or service.name, service.companion, service.name),
    )


def ram_usage(command: str) -> list[list[str]]:
    """The fields of each line ram-usage.sh prints; none when it can read nothing."""
    reading = subprocess.run(
        ["/bin/sh", str(SCRIPT_DIR / "ram-usage.sh"), command],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    return [line.split() for line in reading.stdout.splitlines()]


def observed() -> dict[str, tuple[int, int]]:
    """What each service this host has run was last measured holding, and its
    peak, in MiB: the only figures there are for one that is off."""
    return {name: (int(held), int(peak)) for name, held, peak in ram_usage("observed")}


def print_memory(services: list[Service], enabled: set[str]) -> None:
    """What the selection costs. The ceilings are the one figure that follows the
    selection, and the one there is before a container ever ran; on their own they
    match nothing in `free -h`, so what the containers hold leads when it can be
    read."""
    ceilings = sum(service.ceiling for service in services if not service.optional or service.name in enabled)
    memory = host_memory()
    total = memory.get("MemTotal", 0)
    # `record` rather than `snapshot`: the same reading, kept for observed().
    held = [int(fields[1]) for fields in ram_usage("record")]

    if not total:
        print(f"🧠 RAM ceilings {human_mib(ceilings)} (always-on core included)")
        return
    ratio = ceilings / total
    if not held:
        print(
            f"🧠 RAM ceilings {human_mib(ceilings)} of {human_mib(total)} RAM — {ratio:.1f}x (always-on core included)"
        )
        if ratio > RAM_RATIO_WARN:
            print("⚠️  More ceiling than this host was built to carry. Untick a heavy")
            print("   service (make config) or expect swapping when several peak together.")
        return

    free, swap = memory.get("MemAvailable", 0), memory.get("SwapTotal", 0)
    line = f"🧠 RAM {human_mib(sum(held) // MIB)} held by {len(held)} container{'' if len(held) == 1 else 's'}"
    line += f" · {human_mib(free)} free of {human_mib(total)}"
    if swap:
        line += f" · swap {human_mib(swap - memory.get('SwapFree', 0))} of {human_mib(swap)}"
    print(line)
    verdict = "overcommitted by design" if ceilings > total else "fits even if all peak"
    print(f"   ceilings {human_mib(ceilings)} for this selection — {ratio:.1f}x the host, {verdict}")
    if free * 100 < total * RAM_FREE_WARN_PCT:
        print(f"⚠️  Only {human_mib(free)} free: the next service enabled is paid for in swap.")
        print("   `make doctor` says which ceilings are already binding.")


def print_list(services: list[Service], enabled: set[str]) -> None:
    for name in sorted(service.name for service in services if service.optional):
        print(f"  ✅ {name} enabled" if name in enabled else f"  ⛔ {name} disabled")


def print_switched(services: list[Service], on: set[str], off: set[str]) -> None:
    """One line for each service that moved: in the totals, one is a rounding error."""
    measured = observed()
    for service in by_section(services):
        if service.name not in on | off:
            continue
        held, _ = measured.get(service.name, (0, 0))
        here = f"{human_mib(held)} measured here" if held else "never run on this host"
        sign = "+" if service.name in on else "-"
        print(f"   {sign} {service.name:<24} {human_mib(service.ceiling):>6} ceiling · {here}")


def write_picker_rows(services: list[Service], enabled: set[str], path: str) -> None:
    measured = observed()
    with open(path, "w", encoding="utf-8") as rows:
        for service in by_section(services):
            section = "" if service.companion else service.section
            held, peak = measured.get(service.name, (0, 0))
            state = "on" if service.name in enabled else "off"
            fields = (service.name, section, service.companion, " ".join(service.needs), service.ceiling,
                      held, peak, state, service.description)  # fmt: skip
            rows.write(":".join(map(str, fields)) + "\n")
    core = [service for service in services if not service.optional]
    figures = [measured.get(service.name, (0, 0)) for service in core]
    print(sum(service.ceiling for service in core), sum(held for held, _ in figures), sum(peak for _, peak in figures))


def print_dependents(services: list[Service], changed: set[str], enabled: set[str]) -> None:
    """Each after a space, as services.sh appends them to a command."""
    print("", *(s.name for s in services if s.name in enabled - changed and changed.intersection(s.reconfigure_on)))


def main() -> None:
    match sys.argv[1:]:
        case ["list", enabled]:
            services = read_services()
            print_list(services, set(enabled.split()))
            print_memory(services, set(enabled.split()))
        case ["report", enabled, on, off]:
            services = read_services()
            print_switched(services, set(on.split()), set(off.split()))
            print_memory(services, set(enabled.split()))
        case ["picker-rows", enabled, path]:
            write_picker_rows(read_services(), set(enabled.split()), path)
        case ["dependents", changed, enabled]:
            print_dependents(read_services(), set(changed.split()), set(enabled.split()))
        case ["containers"]:
            print(json.dumps({service.container: service.name for service in read_services() if service.container}))
        case ["dump"]:
            print(json.dumps(read_services()))
        case _:
            die("usage: services-catalogue.py list|report|picker-rows|dependents|containers|dump (see its header)")


if __name__ == "__main__":
    main()
