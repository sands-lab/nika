"""Add FRR-only security policy to netlab-generated eBGP configurations."""

from __future__ import annotations

import re

from nika.net_env.routing.bgp.frr import (
    EXPORT_DENY_PREFIX_LIST,
    RTBH_NEXT_HOP_RESOLUTION,
    leak_prefix_list,
    leaker_outbound_route_maps,
    rpki_reject_route_map,
    rpki_stanza,
    rtbh_discard_static,
    rtbh_import_route_map,
)
from nika.net_env.routing.bgp.plan import BgpNodePlan, BgpPlan

_BINDING = re.compile(
    r"^\s*neighbor ([0-9.]+) route-map ([A-Za-z0-9_.-]+) (in|out)$", re.M
)


def has_security_policy(node: BgpNodePlan) -> bool:
    return bool(
        node.rpki_cache
        or node.rov_reject_invalid
        or node.export_deny_prefixes
        or node.rtbh_import_policy
        or node.ebgp_outbound_route_maps
    )


def apply_netlab_security_overlay(
    configs: dict[str, str], transformed: dict, plan: BgpPlan
) -> dict[str, str]:
    """Append the plan's RPKI/RTBH policy to actual netlab FRR output.

    netlab remains responsible for BGP sessions, origins, and ordinary policy
    maps. This function only adds profile-specific FRR statements and verifies
    that every target is bound in the transformed output.
    """
    rpki = bool(plan.inventory.get("rpki"))
    rtbh = bool(plan.inventory.get("rtbh"))
    if not rpki and not rtbh:
        if plan.inventory.get("leak_prefixes") or any(
            has_security_policy(node) for node in plan.nodes
        ):
            raise ValueError("BGP plan contains security fields without a profile")
        return dict(configs)
    if plan.mode != "ebgp" or rpki == rtbh:
        raise ValueError("netlab security overlays require one eBGP security profile")
    nodes = {node.device_name: node for node in plan.nodes}
    transformed_nodes = transformed.get("nodes", {})
    if set(configs) != set(nodes) or set(transformed_nodes) != set(nodes):
        raise ValueError("netlab configs, transformed nodes, and BGP plan differ")

    result = dict(configs)
    for name, node_plan in nodes.items():
        config = result[name]
        neighbors = _verified_peers(node_plan, transformed_nodes[name])
        if not neighbors:
            if has_security_policy(node_plan):
                raise ValueError(
                    f"Security overlay has no transformed BGP peers on {name}"
                )
            continue
        bindings = _bindings(config, neighbors, name)
        imports = sorted({row["in"] for row in bindings.values() if "in" in row})
        lines = _rpki_policy(node_plan, config, neighbors, bindings, imports)
        if node_plan.rtbh_import_policy or node_plan.ebgp_outbound_route_maps:
            lines.extend(_rtbh_policy(plan, node_plan, config, neighbors, imports))
        if lines:
            result[name] = config.rstrip() + "\n\n" + "\n".join(lines) + "\n"
    return result


def _verified_peers(node_plan: BgpNodePlan, model: dict) -> list[dict]:
    name = node_plan.device_name
    if model.get("device") != "frr" or model.get("bgp", {}).get("as") != node_plan.asn:
        raise ValueError(f"netlab FRR node identity differs from BGP plan: {name}")
    neighbors = model.get("bgp", {}).get("neighbors", [])
    expected_peers = {
        (session.remote_ip, session.remote_asn, session.session_type)
        for session in node_plan.sessions
    }
    actual_peers = {
        (str(row.get("ipv4")), int(row.get("as")), row.get("type")) for row in neighbors
    }
    if actual_peers != expected_peers:
        raise ValueError(f"netlab BGP peers differ from plan on {name}")
    expected_origins = {origin.prefix for origin in node_plan.originated}
    actual_origins = {
        str(prefix["ipv4"])
        for prefix in model.get("bgp", {}).get("advertise", [])
        if "ipv4" in prefix
    }
    if actual_origins != expected_origins:
        raise ValueError(f"netlab BGP origins differ from plan on {name}")
    return neighbors


def _rpki_policy(
    node_plan: BgpNodePlan,
    config: str,
    neighbors: list[dict],
    bindings: dict[str, dict[str, str]],
    imports: list[str],
) -> list[str]:
    name = node_plan.device_name
    lines: list[str] = []

    if node_plan.rpki_cache:
        lines.extend(rpki_stanza(node_plan.rpki_cache))
    if node_plan.rov_reject_invalid:
        for policy in imports:
            _require_map(config, policy, name)
            lines.extend(rpki_reject_route_map(policy))
    if node_plan.export_deny_prefixes:
        maps = sorted({row["out"] for row in bindings.values() if "out" in row})
        if not maps and any(row.get("type") == "ebgp" for row in neighbors):
            raise ValueError(f"Export deny overlay has no output policy on {name}")
        if not maps and re.search(r"^route-map BGP-OUT-ipv4 ", config, re.M):
            # The design defines the leak denial on every router's export
            # policy, including routers without external peers.
            maps = ["BGP-OUT-ipv4"]
        if maps:
            _require_business_list(config, name)
            lines.extend(leak_prefix_list(tuple(node_plan.export_deny_prefixes)))
            for policy in maps:
                _require_map(config, policy, name)
                lines.extend(
                    [
                        f"route-map {policy} deny 5",
                        f" match ip address prefix-list {EXPORT_DENY_PREFIX_LIST}",
                        "!",
                    ]
                )
    return lines


def _rtbh_policy(
    plan: BgpPlan,
    node_plan: BgpNodePlan,
    config: str,
    neighbors: list[dict],
    imports: list[str],
) -> list[str]:
    name = node_plan.device_name
    lines: list[str] = []
    if node_plan.rtbh_import_policy:
        community = str(plan.inventory.get("blackhole_community") or "")
        discard = str(plan.inventory.get("discard_next_hop") or "")
        if not community or not discard:
            raise ValueError("RTBH plan lacks community or discard next hop")
        _require_business_list(config, name)
        if not imports:
            raise ValueError(f"RTBH provider has no actual import policy on {name}")
        lines.extend(rtbh_discard_static(discard))
        lines.extend([f"router bgp {node_plan.asn}", RTBH_NEXT_HOP_RESOLUTION, "!"])
        for policy in imports:
            _require_map(config, policy, name)
            lines.extend(
                rtbh_import_route_map(
                    policy,
                    prefix_list="BUSINESS-ipv4",
                    blackhole_community=community,
                    discard_next_hop=discard,
                )
            )

    if node_plan.ebgp_outbound_route_maps:
        outbound = dict(node_plan.ebgp_outbound_route_maps)
        if len(outbound) != len(node_plan.ebgp_outbound_route_maps):
            raise ValueError(f"Duplicate RTBH outbound peer on {name}")
        for peer, policy in outbound.items():
            neighbor = next((row for row in neighbors if row.get("ipv4") == peer), None)
            if neighbor is None or neighbor.get("type") != "ebgp":
                raise ValueError(
                    f"RTBH peer is absent from transformed BGP: {name} {peer}"
                )
            _require_business_list(config, name)
            lines.extend(
                leaker_outbound_route_maps(
                    ((peer, policy),), prefix_list="BUSINESS-ipv4"
                )
            )
            lines.extend(
                [
                    f"router bgp {node_plan.asn}",
                    " address-family ipv4 unicast",
                    f"  neighbor {peer} route-map {policy} out",
                    " exit-address-family",
                    "!",
                ]
            )

    return lines


def _bindings(
    config: str, neighbors: list[dict], node: str
) -> dict[str, dict[str, str]]:
    actual = {}
    for ip, policy, direction in _BINDING.findall(config):
        actual.setdefault(ip, {})[direction] = policy
    expected = {str(row["ipv4"]) for row in neighbors if row.get("type") == "ebgp"}
    if any(not {"in", "out"} <= set(actual.get(ip, {})) for ip in expected):
        raise ValueError(f"netlab eBGP policy bindings are incomplete on {node}")
    return actual


def _require_map(config: str, policy: str, node: str) -> None:
    if not re.search(
        rf"^route-map {re.escape(policy)} (?:permit|deny) [0-9]+$", config, re.M
    ):
        raise ValueError(f"netlab policy {policy!r} is undefined on {node}")


def _require_business_list(config: str, node: str) -> None:
    if not re.search(r"^ip prefix-list BUSINESS-ipv4\b", config, re.M):
        raise ValueError(f"netlab BUSINESS-ipv4 list missing on {node}")
