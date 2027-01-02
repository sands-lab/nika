"""Forward a two-port Kathará segment directly between its host veths."""

from __future__ import annotations

import re
import shlex
from collections import defaultdict
from itertools import batched

from nika.runtime.base import RuntimeCapabilityError
from nika.runtime.shared.host_tc import HostTcController
from nika.runtime.shared.link_faults import redirect_batch, redirect_filter
from nika.utils.logger import log_warning_event


def _bridges(lab, containers, links: set[str]) -> set[str]:
    """Require both declared endpoints to be attached to the same Docker network."""
    networks = defaultdict(dict)
    for container in containers:
        node = container.labels["name"]
        if container.labels.get("lab_hash") != lab.hash:
            raise RuntimeCapabilityError(f"Unexpected lab for {node}")
        for attachment in container.attrs["NetworkSettings"]["Networks"].values():
            opts = attachment.get("DriverOpts") or {}
            link = opts.get("kathara.link")
            if link not in links:
                continue
            number = opts.get("kathara.iface") or ""
            if not number.isdecimal() or node not in lab.links[link].machines:
                raise RuntimeCapabilityError(f"Unexpected endpoint on {link}")
            iface = lab.machines[node].interfaces.get(int(number))
            if iface is None or iface.link.name != link or node in networks[link]:
                raise RuntimeCapabilityError(
                    f"Unexpected attachment on {node}:eth{number}"
                )
            network = attachment.get("NetworkID") or ""
            if not re.fullmatch(r"[0-9a-f]{64}", network):
                raise RuntimeCapabilityError(f"Invalid Docker network for {link}")
            networks[link][node] = network

    bridges = set()
    for name in links:
        ids = networks[name]
        if (
            len(ids) != 2
            or ids.keys() != lab.links[name].machines.keys()
            or len(set(ids.values())) != 1
        ):
            raise RuntimeCapabilityError(f"Unexpected Docker attachments on {name}")
        bridges.add(f"kt-{next(iter(ids.values()))[:12]}")
    if len(bridges) != len(links):
        raise RuntimeCapabilityError("Ambiguous Kathara bridge names")
    return bridges


def _wire_pairs(bridges: set[str], rows: str) -> list[tuple[str, str]]:
    """Pair only the two veths on each of this deployment's isolated bridges."""
    ports = defaultdict(list)
    for row in rows.splitlines():
        bridge = re.search(r" master (kt-[0-9a-f]{12}) ", row)
        if not bridge or bridge[1] not in bridges:
            continue
        match = re.match(r"^\d+: ([a-zA-Z0-9_.-]{1,15})@if\d+:", row)
        if not match or " link-netns" not in row:
            raise RuntimeCapabilityError(f"Unexpected member of {bridge[1]}")
        ports[bridge[1]].append(match[1])
    wires = []
    for bridge in sorted(bridges):
        if len(ports[bridge]) != 2:
            raise RuntimeCapabilityError(f"Expected two host veths on {bridge}")
        near, far = ports[bridge]
        wires.append((near, far))
    return wires


def connect_wires(runtime, containers, links: set[str]) -> None:
    """Keep egress available for faults and skip bridge processing on ingress."""
    if not links:
        return
    bridges = _bridges(runtime._net_env.lab, containers, links)
    controller = HostTcController(runtime)
    wires = _wire_pairs(bridges, controller.bridge_veths(bridges))
    directions: list[tuple[str, str]] = [
        pair for near, far in wires for pair in ((near, far), (far, near))
    ]

    # Probe the first port before batching. A kernel without matchall or
    # mirred can still forward the whole lab through its original bridges.
    src, dst = directions[0]
    try:
        controller.add_clsact(src)
        try:
            controller._command("tc", *redirect_filter(src, dst, action="add").split())
        except RuntimeCapabilityError:
            controller.delete_clsact(src)
            raise
    except RuntimeCapabilityError as exc:
        log_warning_event(
            "bridge_forwarding",
            f"Using Linux bridge forwarding: {exc}",
            lab_name=runtime.lab_name,
        )
        return

    # Keep each command below Linux's argv limit, including large ISP labs.
    # An error after the probe aborts deployment and the normal teardown
    # removes the new veths together with their qdiscs.
    for chunk in batched(directions[1:], 256):
        batch = redirect_batch(chunk, action="add")
        controller._command("sh", "-c", f"printf %s {shlex.quote(batch)} | tc -batch -")
