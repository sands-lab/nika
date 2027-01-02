"""Role-keyed inventory queries and IspBgpCapability for ISP scenarios."""

from __future__ import annotations

import ipaddress
import random
from collections.abc import Mapping
from typing import Any

# Synthetic prefix permitted by BGP policy but unowned in the healthy baseline.
DEFAULT_HIJACK_PREFIX = "198.18.0.0/24"


def link_peer_endpoint(
    isp_inventory: Mapping[str, Any], device: str, iface: str
) -> tuple[str, str]:
    """Return ``(peer_device, peer_iface)`` for one backbone link endpoint."""
    for link in isp_inventory.get("links") or []:
        for side, peer_side in (
            ("endpoint_a", "endpoint_b"),
            ("endpoint_b", "endpoint_a"),
        ):
            ep = link.get(side) or {}
            if ep.get("device") == device and ep.get("iface") == iface:
                peer = link.get(peer_side) or {}
                peer_device = peer.get("device")
                peer_iface = peer.get("iface")
                if peer_device and peer_iface:
                    return str(peer_device), str(peer_iface)
    raise ValueError(f"ISP inventory has no link for endpoint {device!r} {iface!r}")


def stub_host_for_router(router_device: str) -> str:
    from nika.traffic.matrix.models import stub_host_name

    return stub_host_name(router_device)


def stub_host_ip(isp_inventory: Mapping[str, Any], router_device: str) -> str:
    want = stub_host_for_router(router_device)
    for row in isp_inventory.get("hosts") or []:
        host = str(row.get("host") or "")
        if host == want or row.get("router_device") == router_device:
            address = str(row.get("address") or "")
            if address:
                return address.split("/")[0]
    raise ValueError(f"ISP inventory has no stub host for router {router_device!r}")


def isp_link_symptom_targets(
    isp_inventory: Mapping[str, Any], device: str, iface: str
) -> dict[str, str]:
    """Probe endpoints that traverse ``device``/``iface`` toward the link peer."""
    peer_device, _ = link_peer_endpoint(isp_inventory, device, iface)
    src = stub_host_for_router(device)
    return {
        "symptom_host": src,
        "probe_dst_ip": stub_host_ip(isp_inventory, peer_device),
        "peer_host": stub_host_for_router(peer_device),
    }


def isp_default_probe_path(
    isp_inventory: Mapping[str, Any], asn_of: Mapping[str, int] | None = None
):
    """Default inter-PoP probe path from the first backbone link.

    With ``asn_of`` (eBGP), only a link inside one AS qualifies: edge stubs do
    not reach stubs of another AS by design.
    """
    from nika.net_env.base import ProbePath

    device, iface = link_endpoint(isp_inventory, asn_of)
    targets = isp_link_symptom_targets(isp_inventory, device, iface)
    return ProbePath(
        src_host=targets["symptom_host"],
        dst_ip=targets["probe_dst_ip"],
        dst_host=targets["peer_host"],
        control_plane_host=device,
        peer_host=targets["peer_host"],
    )


def isp_topology_probe_path(topo: str, bgp_mode: str | None = None):
    """Default probe path for an SNDlib topology, compiled offline (OSPF layout)."""
    from nika.net_env.isp.bgp import compile_bgp_plan
    from nika.net_env.isp.traffic_stubs import attach_router_stubs
    from nika.net_env.routing.igp import IgpConfig, compile_routing_plan

    plan = compile_routing_plan(IgpConfig(topology=topo, igp="ospf"))
    attachment = attach_router_stubs(plan, render_frr=False)
    bgp_plan = compile_bgp_plan(plan, bgp_mode) if bgp_mode else None
    asn_of = (
        {node.device_name: node.asn for node in bgp_plan.nodes}
        if bgp_plan is not None and bgp_plan.mode == "ebgp"
        else None
    )
    return isp_default_probe_path(attachment.plan.inventory, asn_of)


def link_endpoint(
    isp_inventory: Mapping[str, Any],
    asn_of: Mapping[str, int] | None = None,
    *,
    rng: random.Random | None = None,
) -> tuple[str, str]:
    """Return (device, iface) for the selected backbone link endpoint.

    ``asn_of`` restricts the choice to links whose two ends share an AS.
    """
    links = list(isp_inventory.get("links") or [])
    if asn_of is not None:
        links = [
            link
            for link in links
            if asn_of.get((link.get("endpoint_a") or {}).get("device", ""))
            == asn_of.get((link.get("endpoint_b") or {}).get("device", ""))
        ]
    if not links:
        raise ValueError("ISP inventory has no links")
    links.sort(key=lambda item: str(item.get("link_id") or ""))
    # The topology-wide default probe is stable. Fault probes follow their selected endpoint.
    link = rng.choice(links) if rng else links[0]
    side = rng.choice(("endpoint_a", "endpoint_b")) if rng else "endpoint_a"
    ep = link.get(side) or {}
    device = ep.get("device")
    iface = ep.get("iface")
    if not device or not iface:
        raise ValueError(f"link {link.get('link_id')!r} missing {side} device/iface")
    return str(device), str(iface)


def router_target(inventory: Mapping[str, Any], rng: random.Random) -> str:
    devices = sorted(
        {n["device"] for n in inventory.get("nodes") or [] if n.get("device")}
    )
    if not devices:
        raise ValueError("ISP inventory has no router devices")
    return rng.choice(devices)


def business_originated(
    bgp_inventory: Mapping[str, Any] | None,
) -> list[Mapping[str, Any]]:
    """Originated business prefixes, without the RPKI profile's content prefixes.

    Default fault targets then stay the same with and without the profile.
    """
    overlay = set(map(str, (bgp_inventory or {}).get("leak_prefixes") or ()))
    return [
        item
        for item in (bgp_inventory or {}).get("originated") or []
        if str(item.get("prefix") or "") not in overlay
    ]


def originator_target(inventory: Mapping[str, Any] | None, rng: random.Random) -> str:
    if not inventory:
        raise ValueError("bgp inventory required for BGP inject targets")
    devices = sorted(
        {row["device"] for row in business_originated(inventory) if row.get("device")}
    )
    return rng.choice(devices) if devices else router_target(inventory, rng)


def hijack_speaker_and_prefix(
    bgp_inventory: Mapping[str, Any] | None,
    *,
    hijack_prefix: str = DEFAULT_HIJACK_PREFIX,
) -> tuple[str, str]:
    """Prefer a non-originator BGP speaker; fall back to first BGP node."""
    if not bgp_inventory:
        raise ValueError("bgp inventory required for BGP hijack target selection")
    originators = {
        str(item["device"])
        for item in business_originated(bgp_inventory)
        if item.get("device")
    }
    nodes = sorted(
        str(n["device"]) for n in (bgp_inventory.get("nodes") or []) if n.get("device")
    )
    if not nodes:
        raise ValueError("bgp inventory has no devices")
    non_orig = [d for d in nodes if d not in originators]
    speaker = non_orig[0] if non_orig else nodes[0]
    return speaker, hijack_prefix


def customer_route_session(
    bgp_inventory: Mapping[str, Any] | None,
) -> dict[str, str]:
    """The session over which the partner AS learns the customer site's route.

    Returns it as receiver (partner) / peer (provider) / neighbor_ip (the
    provider's address seen from the partner). Losing that session strands
    the customer prefix in the partner AS.
    """
    site = (bgp_inventory or {}).get("customer_site")
    if not isinstance(site, Mapping):
        raise ValueError(
            "customer route session needs a plain eBGP ISP with a customer site"
        )
    return {
        "receiver_name": str(site["partner"]),
        "peer_name": str(site["provider"]),
        "neighbor_ip": str(site["provider_ip"]),
    }


def rpki_leaker_device(bgp_inventory: Mapping[str, Any] | None) -> str:
    """Return the designated RPKI leak speaker from BGP inventory."""
    if not bgp_inventory or not bgp_inventory.get("rpki"):
        raise ValueError("RPKI leaker target requires ISP eBGP RPKI inventory")
    leaker = bgp_inventory.get("leaker_device")
    if not leaker:
        raise ValueError("bgp inventory missing leaker_device")
    return str(leaker)


def rtbh_leaker_device(bgp_inventory: Mapping[str, Any] | None) -> str:
    """Return the designated RTBH leak speaker from BGP inventory."""
    if not bgp_inventory or not bgp_inventory.get("rtbh"):
        raise ValueError("RTBH leaker target requires ISP eBGP RTBH inventory")
    leaker = bgp_inventory.get("leaker_device")
    if not leaker:
        raise ValueError("bgp inventory missing leaker_device")
    return str(leaker)


def originated_prefix_for_device(
    bgp_inventory: Mapping[str, Any] | None, router_device: str
) -> str | None:
    if not bgp_inventory:
        return None
    rows = sorted(
        (
            item
            for item in business_originated(bgp_inventory)
            if str(item.get("device") or "") == router_device and item.get("prefix")
        ),
        key=lambda item: str(item.get("prefix") or ""),
    )
    if not rows:
        return None
    return str(rows[0]["prefix"])


def rtbh_symptom_targets(
    bgp_inventory: Mapping[str, Any] | None, router_device: str
) -> dict[str, str]:
    """Cross-PoP probe endpoints for an RTBH blackhole community leak."""
    if bgp_inventory is None:
        return {}
    observer = str(bgp_inventory.get("data_plane_observer_host") or "")
    ping_addr = str(bgp_inventory.get("target_ping_address") or "")
    leaker = str(bgp_inventory.get("leaker_device") or router_device)
    if observer and ping_addr:
        return {
            "symptom_host": observer,
            "probe_dst_ip": ping_addr,
            "peer_host": stub_host_for_router(leaker),
        }
    return {}


def bgp_prefix_symptom_targets(
    isp_inventory: Mapping[str, Any],
    bgp_inventory: Mapping[str, Any] | None,
    router_device: str,
    prefix: str,
) -> dict[str, str]:
    """Cross-PoP probe endpoints observing ``prefix`` originated or hijacked by ``router_device``."""
    if not prefix:
        return {}
    net = ipaddress.ip_network(prefix, strict=False)
    dst = str(net.network_address + 1)
    observers = [
        str(item.get("observer") or "")
        for item in (bgp_inventory or {}).get("expect_reachable") or []
        if str(item.get("prefix") or "") == prefix and item.get("observer")
    ]
    remote = ""
    if observers:
        remote = sorted(observers)[0]
    if not remote:
        nodes = sorted(
            str(n["device"])
            for n in (isp_inventory.get("nodes") or [])
            if n.get("device") and str(n["device"]) != router_device
        )
        remote = nodes[0] if nodes else ""
    if remote:
        return {
            "symptom_host": remote,
            "probe_dst_ip": dst,
            "peer_host": stub_host_for_router(router_device),
        }
    return {}


def backbone_egress(
    inventory: Mapping[str, Any],
    bgp_inventory: Mapping[str, Any] | None,
    rng: random.Random,
) -> tuple[str, str]:
    # The stub-to-stub probe can traverse only intra-AS links under eBGP.
    bgp = bgp_inventory or {}
    asn_of = (
        {n["device"]: n["asn"] for n in bgp["nodes"]}
        if bgp.get("bgp_mode") == "ebgp"
        else None
    )
    return link_endpoint(inventory, asn_of, rng=rng)


class IspTargets:
    """Target and probe selection shared by all ISP deployments."""

    inventory: dict[str, Any]

    @classmethod
    def default_probe_path(cls, *, topo_size: str = "s", topo=None, **deploy_kwargs):
        if not isinstance(topo, str):
            return None
        return isp_topology_probe_path(topo, deploy_kwargs.get("bgp_mode"))

    def backbone_egress(self, rng: random.Random) -> tuple[str, str]:
        return backbone_egress(self.inventory, self.inventory.get("bgp"), rng)

    def benchmark_link_observers(self, node: str, intf: str) -> dict[str, str] | None:
        try:
            return isp_link_symptom_targets(self.inventory, node, intf)
        except ValueError:
            # Stub and edge attachments are outside the backbone inventory.
            return None


def isp_protocol_for(
    required_protocols: Mapping[str, Any] | None, tags: set[str]
) -> dict[str, Any]:
    """Pick ISP protocol options from declared protocol needs and tags.

    Declared ``required_protocols`` wins; otherwise the stack follows ``tags``.
    """
    from nika.net_env.routing.bgp.config import DEFAULT_BGP_MODE
    from nika.net_env.routing.igp.config import DEFAULT_IGP

    if required_protocols is not None:
        base: dict[str, Any] = {
            "igp": "ospf",
            "bgp_mode": DEFAULT_BGP_MODE,
            "rpki": False,
        }
        base.update(required_protocols)
        return base
    if "ospf" in tags:
        return {"igp": "ospf", "bgp_mode": "none", "rpki": False}
    if "bgp" in tags:
        return {"igp": DEFAULT_IGP, "bgp_mode": "ibgp_rr", "rpki": False}
    return {"igp": DEFAULT_IGP, "bgp_mode": DEFAULT_BGP_MODE, "rpki": False}
