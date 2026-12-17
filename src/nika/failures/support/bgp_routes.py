"""Stateless BGP RIB, prefix-path, and origin-identity readers (cross-domain)."""

from __future__ import annotations

import json
from typing import Any

from nika.failures.support.oracle import srl_cli
from nika.platforms.fault_ops import profile_routes_with_frr, router_fault_ops
from nika.probes.routing import host_addresses
from nika.probes.routing import vtysh_exec as _vtysh
from nika.runtime.base import LabRuntime
from nika.service.containerlab.srl_api import srl_bgp_prefix_paths, srl_json


def _json(runtime: LabRuntime, node: str, command: str) -> Any:
    raw = _vtysh(runtime, node, command).strip()
    if not raw.startswith("{"):
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def prefix_paths(failure: Any, router: str, prefix: str) -> list[dict] | None:
    """Paths ``router`` holds for exactly ``prefix``; ``None`` when unreadable."""
    try:
        ops = (
            router_fault_ops(failure, router) if not router.startswith("pod:") else None
        )
        if ops is not None and not profile_routes_with_frr(ops.profile):
            return ops.bgp_prefix_paths(prefix)
    except Exception:  # noqa: BLE001 - unreadable is distinct from an empty table
        return None
    data = _json(failure.runtime, router, f"show bgp ipv4 unicast {prefix} json")
    if not isinstance(data, dict) or (data and "paths" not in data):
        return None
    return [
        {
            "aspath": str((path.get("aspath") or {}).get("string") or ""),
            "best": bool((path.get("bestpath") or {}).get("overall")),
            "nexthops": [hop.get("ip") for hop in path.get("nexthops") or []],
            "originator": path.get("originatorId"),
            "peer_router_id": (path.get("peer") or {}).get("routerId"),
        }
        for path in data.get("paths") or []
    ]


def bgp_table(failure: Any, router: str) -> dict[str, list[dict]] | None:
    if srl_cli(failure.net_env, router):
        try:
            output = failure.runtime.lab_api.srl_exec_cli(
                router, "info from state network-instance default bgp-rib | as json"
            )
            data = srl_json(output)
            prefixes = {
                row["prefix"]
                for instance in data["network-instance"]
                for family in instance["bgp-rib"].get("afi-safi", [])
                if family["afi-safi-name"].split(":")[-1] == "ipv4-unicast"
                for row in family.get("ipv4-unicast", {})
                .get("local-rib", {})
                .get("route", [])
            }
            return {prefix: srl_bgp_prefix_paths(output, prefix) for prefix in prefixes}
        except (KeyError, ValueError):
            return None
    try:
        ops = (
            router_fault_ops(failure, router) if not router.startswith("pod:") else None
        )
        if ops is not None and not profile_routes_with_frr(ops.profile):
            return ops.bgp_table()
    except Exception:  # noqa: BLE001 - unreadable is distinct from an empty table
        return None
    data = _json(failure.runtime, router, "show bgp ipv4 unicast json")
    if data == {}:
        return {}
    if data is None or not isinstance(data.get("routes"), dict):
        return None
    return {
        prefix: [
            {
                "aspath": str(path.get("path") or ""),
                "best": bool(path.get("bestpath")),
                "nexthops": [hop.get("ip") for hop in path.get("nexthops") or []],
                "originator": path.get("originatorId"),
                "peer_router_id": (path.get("peer") or {}).get("routerId"),
            }
            for path in paths
        ]
        for prefix, paths in data["routes"].items()
    }


def local_asn(failure: Any, router: str) -> int | None:
    try:
        if srl_cli(failure.net_env, router):
            return failure.runtime.lab_api.srl_get_bgp_as(router)
        ops = (
            router_fault_ops(failure, router) if not router.startswith("pod:") else None
        )
        if ops is not None:
            return ops.bgp_asn()
    except Exception:  # noqa: BLE001 - an unreadable identity cannot identify an origin
        return None
    data = _json(failure.runtime, router, "show bgp summary json")
    unicast = (data or {}).get("ipv4Unicast") or {}
    asn = unicast.get("as")
    return int(asn) if isinstance(asn, int) else None


def router_addresses(failure: Any, router: str) -> set[str] | None:
    try:
        ops = router_fault_ops(failure, router)
        if ops is not None:
            return ops.ipv4_addresses()
    except Exception:  # noqa: BLE001 - unreadable addresses cannot identify an origin
        return None
    return host_addresses(failure.runtime, router)


def origin_asn(path: dict) -> int | None:
    tokens = [t for t in path["aspath"].replace("{", " ").replace("}", " ").split()]
    return int(tokens[-1]) if tokens and tokens[-1].isdigit() else None


def from_router(
    path: dict, addrs: set[str], asn: int | None, observer_asn: Any
) -> bool:
    """Whether ``path`` was originated by the router owning ``addrs`` / ``asn``.

    Across eBGP the origin AS decides, since a transit hub that rewrites the
    next hop also forwards routes it did not originate.
    """
    origin = origin_asn(path)
    if asn is not None and asn != observer_asn and origin is not None:
        return origin == asn
    return bool(set(path["nexthops"]) & addrs) or path.get("originator") in addrs
