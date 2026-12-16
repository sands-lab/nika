"""OSPF configuration observations and FRR binding styles."""

import ipaddress
import re

from nika.failures.support.frr import FRR_CONF
from nika.runtime.base import RuntimeCapabilityError

_NETWORK_RE = re.compile(r"^\s*network\s+(\S+)\s+area\s+(\S+)\s*$", re.MULTILINE)


def ospf_block(config: str) -> str:
    """The ``router ospf`` block of an FRR config (indented member lines)."""
    match = re.search(r"^router ospf\b.*?(?=^\S)", config + "\n!", re.M | re.S)
    return match.group(0) if match else ""


def ospf_networks(config: str) -> list[tuple[str, str]]:
    """``(prefix, area)`` of each ``network`` statement in the ``router ospf`` block."""
    return _NETWORK_RE.findall(ospf_block(config))


_INTERFACE_RE = re.compile(r"^interface\s+(\S+)\s*$")
_INTERFACE_AREA_RE = re.compile(r"^\s+ip ospf area\s+(\S+)\s*$")


_INTERFACE_ADDRESS_RE = re.compile(r"^\s+ip address\s+(\S+)\s*$")


def _interface_settings(config: str):
    areas = []
    addresses = {}
    interface = None
    for line in config.splitlines():
        if match := _INTERFACE_RE.fullmatch(line):
            interface = match[1]
        elif line and not line[0].isspace() and not line.startswith("!"):
            interface = None
        elif interface:
            if match := _INTERFACE_AREA_RE.fullmatch(line):
                areas.append((interface, match[1]))
            elif match := _INTERFACE_ADDRESS_RE.fullmatch(line):
                addresses.setdefault(interface, []).append(match[1])
    return areas, addresses


def ospf_interface_areas(config: str) -> list[tuple[str, str]]:
    return _interface_settings(config)[0]


def ospf_area_prefixes(config: str) -> list[tuple[str, str]]:
    """Read prefixes from FRR network statements or per-interface addresses."""
    networks = ospf_networks(config)
    if networks:
        return networks
    areas, addresses = _interface_settings(config)
    return [
        (str(ipaddress.ip_interface(address).network), area)
        for interface, area in areas
        for address in addresses.get(interface, [])
    ]


def ospf_area_bindings(
    config: str,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Extract one supported OSPF binding style, rejecting mixed active syntax."""
    networks = ospf_networks(config)
    interfaces = ospf_interface_areas(config)
    if networks and interfaces:
        raise RuntimeCapabilityError(
            "OSPF configuration mixes network statements and interface area bindings"
        )
    return networks, interfaces


def frr_binding_views(runtime, host):
    """Read startup and live bindings together, rejecting mixed syntax in either."""
    startup = runtime.exec(host, f"cat {FRR_CONF}")
    running = runtime.exec(host, "vtysh -c 'show running-config' 2>/dev/null")
    return ospf_area_bindings(startup), ospf_area_bindings(running)


# sed address range for the ``router ospf`` block: FRR indents block members, so
# the block ends at the next unindented line (``!``, ``exit``, next ``router``).
OSPF_BLOCK_RANGE = "/^router ospf/,/^[^[:space:]]/"

_FRR_NETWORK_TYPE = {
    "BROADCAST": "broadcast",
    "POINTOPOINT": "point-to-point",
    "NBMA": "non-broadcast",
    "POINTOMULTIPOINT": "point-to-multipoint",
}


def normalize_ospf_network_type(raw: str) -> str:
    """Map a platform token to ``broadcast``, ``point-to-point``, or ``non-broadcast``."""
    token = raw.lower().replace("_", "-").replace(" ", "")
    if token in {"point-to-point", "pointtopoint", "ptp", "p2p"}:
        return "point-to-point"
    if token in {"non-broadcast", "nonbroadcast", "nbma"}:
        return "non-broadcast"
    if token == "broadcast":
        return "broadcast"
    return _FRR_NETWORK_TYPE.get(raw.upper(), raw.lower())
