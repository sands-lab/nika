"""Nokia SR Linux platform constants, interface mappers, and JSON parsers."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Sequence
from typing import Any

from nika.platforms.exec_helpers import rewrite_saved_config_files
from nika.utils.errors import RuntimeCapabilityError
from nika.utils.parallel import bounded_parallel_map

SRL_IMAGE = "ghcr.io/nokia/srlinux:24.10@sha256:20064faa8c2fbb2fa6d8812496c28bcfdad40a965da8831da43e55a1eccda14d"
SRL_TYPE = "ixr-d2l"
SRL_PASSWORD = "NokiaSrl1!"
SRL_KINDS = frozenset({"nokia_srlinux", "srl_nokia", "srl"})

# Memory one SR Linux router needs: Containerlab ISP labs with 10-11 SR Linux
# routers peak at 14.2-15.7 GiB with their hosts (docs/benchmarks/scenario_perf.md).
# Firecracker sizes SR Linux lab VMs from it.
ROUTER_MEMORY_MIB = 1536
# CPU one SR Linux router needs, millicores. 11-router labs use about 10 host
# cores natively; Firecracker gives 1 vCPU per router plus 1 for the guest.
ROUTER_CPU_MILLIS = 1000

_ETH_RE = re.compile(r"^eth(\d+)$")
_SRL_SUBIF_TO_LINUX: dict[str, str] = {
    "ethernet-1/1.0": "e1-1",
    "ethernet-1/2.0": "e1-2",
}


def srl_e1_name(iface_name: str) -> str:
    """Map plan ``ethN`` -> Containerlab endpoint ``e1-{N+1}``."""
    match = _ETH_RE.match(iface_name)
    if not match:
        raise ValueError(f"Expected ethN interface name, got {iface_name!r}.")
    return f"e1-{int(match.group(1)) + 1}"


def srl_linux_intf(name: str) -> str:
    """Linux port device in an SRL container's default netns for *name*.

    Accepts SRL names (``ethernet-1/2``, ``ethernet-1/2.0``), Containerlab
    endpoint names (``e1-2``, ``e1-2.0``), and NIKA plan names (``eth1``);
    all map to ``e1-2``. Other names (``mgmt0``, ``any``) pass through.
    """
    name = name.strip()
    if name in _SRL_SUBIF_TO_LINUX:
        return _SRL_SUBIF_TO_LINUX[name]
    if name.startswith("ethernet-1/"):
        return name.replace("ethernet-1/", "e1-").split(".")[0]
    if _ETH_RE.match(name):
        return srl_e1_name(name)
    return name.split(".")[0]


def srl_subif(name: str) -> str:
    """Map a plan, Containerlab, or NOS interface name to an SR Linux subinterface."""
    base, _, index = name.partition(".")
    port = srl_linux_intf(base)
    if port.startswith("e1-"):
        return port.replace("e1-", "ethernet-1/", 1) + "." + (index or "0")
    return name if "." in name else name + ".0"


def srl_json(output: str) -> dict:
    """Decode SR Linux JSON and remove YANG module prefixes from object keys."""

    def unqualified(value: Any) -> Any:
        if isinstance(value, dict):
            return {k.split(":")[-1]: unqualified(v) for k, v in value.items()}
        if isinstance(value, list):
            return [unqualified(v) for v in value]
        return value

    result = (
        unqualified(json.loads(output)) if output.lstrip().startswith("{") else None
    )
    if not isinstance(result, dict):
        raise ValueError(f"SR Linux did not return JSON: {output[:200]}")
    return result


def srl_instance(output: str, protocol: str) -> dict:
    """Read the single configured protocol instance in network-instance default."""
    data = srl_json(output)
    ni = next(n for n in data["network-instance"] if n["name"] == "default")
    instances = ni["protocols"][protocol]["instance"]
    if len(instances) != 1:
        raise ValueError(f"Expected one SR Linux {protocol} instance")
    return instances[0]


def srl_bgp_prefix_paths(output: str, prefix: str) -> list[dict]:
    """Normalize IPv4 local-RIB paths and their referenced attribute sets."""
    data = srl_json(output)
    ni = next(n for n in data["network-instance"] if n["name"] == "default")
    rib = ni["bgp-rib"]
    attrs = {str(a["index"]): a for a in rib.get("attr-sets", {}).get("attr-set", [])}
    routes = [
        route
        for family in rib.get("afi-safi", [])
        if family["afi-safi-name"].split(":")[-1] == "ipv4-unicast"
        for route in family.get("ipv4-unicast", {})
        .get("local-rib", {})
        .get("route", [])
    ]
    paths = []
    for route in routes:
        if route["prefix"] != prefix:
            continue
        attr = attrs[str(route["attr-id"])]
        segments = sorted(
            attr.get("as-path", {}).get("segment", []),
            key=lambda row: row["as-path-index"],
        )
        tokens = []
        for segment in segments:
            members = " ".join(str(n) for n in segment.get("member", []))
            tokens.append(
                members if segment["type"] == "as-sequence" else "{" + members + "}"
            )
        paths.append(
            {
                "aspath": " ".join(tokens),
                "best": bool(route.get("best-route")),
                "nexthops": [attr["next-hop"]] if attr.get("next-hop") else [],
                "originator": attr.get("originator-id"),
                "peer_router_id": None,
            }
        )
    return paths


def srl_align_saved_configs(
    runtime: Any, nodes: Sequence[str], timestamp: float
) -> None:
    """Save SR Linux startup configs and refresh saved-file metadata."""
    node_list = list(nodes)
    if not node_list:
        return
    lab_api = getattr(runtime, "lab_api", None)
    align = getattr(lab_api, "srl_align_saved_configs", None)
    if align is not None:
        align(node_list, timestamp)
        return
    if lab_api is not None:
        raise RuntimeCapabilityError(
            "SR Linux routers require saved configuration alignment"
        )

    def save(node: str) -> None:
        output = ""
        for attempt in range(3):
            output = runtime.exec(
                node,
                "PYTHONDONTWRITEBYTECODE=1 sr_cli 'save startup'",
                timeout=45.0,
            )
            if "Saved current running configuration" in output:
                return
            if attempt < 2:
                time.sleep(2.0 * (attempt + 1))
        raise RuntimeError(f"Could not save SR Linux configuration on {node}: {output}")

    bounded_parallel_map(save, node_list, max_workers=4)
    rewrite_saved_config_files(
        runtime.exec, node_list, "/etc/opt/srlinux", "config.json", timestamp
    )
