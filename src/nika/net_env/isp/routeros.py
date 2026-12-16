"""Render typed ISP plans as RouterOS 7.21.5 auto-import commands."""

from __future__ import annotations

from ipaddress import IPv4Network

from nika.net_env.isp.bgp.plan import BgpNodePlan, BgpPlan
from nika.net_env.isp.bgp.policy import business_prefixes
from nika.net_env.isp.igp.frr import isis_net_from_router_id
from nika.net_env.isp.igp.plan import IspPlan, PlannedNode, active_igp_links
from nika.net_env.utils.routeros.common import MAX_DATA_INTERFACES, routeros_interface

__all__ = ["render_routeros_isp", "routeros_interface", "routeros_isp_readiness"]

LOOPBACK = routeros_interface("lo")

SUPPORTED_IGPS = ("ospf", "isis")


def render_routeros_isp(
    plan: IspPlan, bgp_plan: BgpPlan | None = None
) -> dict[str, str]:
    """Return device-name to startup script, preserving the planned route graph."""
    if plan.igp not in SUPPORTED_IGPS:
        raise ValueError(
            f"RouterOS ISP supports IPv4 {' and '.join(SUPPORTED_IGPS)}, "
            f"not {plan.igp!r}"
        )
    if any(i.name == "eth0" for n in plan.nodes for i in n.interfaces):
        raise ValueError(
            "RouterOS reserves eth0 for management; plan data ports from eth1"
        )
    if oversized := [
        n.device_name for n in plan.nodes if len(n.interfaces) > MAX_DATA_INTERFACES
    ]:
        raise ValueError(
            f"RouterOS routers support at most {MAX_DATA_INTERFACES} data "
            f"interfaces; {', '.join(sorted(oversized))} need more"
        )
    bgp_nodes = {}
    filters = []
    if bgp_plan is not None:
        if bgp_plan.mode not in {"ibgp_rr", "ebgp"}:
            raise ValueError(f"Unsupported RouterOS BGP mode {bgp_plan.mode!r}")
        if any(
            bgp_plan.inventory.get(key) for key in ("rpki", "rtbh", "leak_prefixes")
        ):
            raise ValueError("RouterOS ISP does not support BGP security profiles")
        bgp_nodes = {node.device_name: node for node in bgp_plan.nodes}
        if set(bgp_nodes) != {node.device_name for node in plan.nodes}:
            raise ValueError("RouterOS BGP and ISP plans must cover the same devices")
        filters = _business_filters(bgp_plan)
    result = {}
    for node in plan.nodes:
        lines = [
            f"/system identity set name={node.device_name}",
            f"/interface bridge add name={LOOPBACK} protocol-mode=none",
            f"/ip address add address={node.loopback}/32 interface={LOOPBACK}",
            *(
                f"/ip address add address={iface.address}/{iface.prefixlen} "
                f"interface={routeros_interface(iface.name)}"
                for iface in node.interfaces
            ),
            *(_render_ospf(node) if plan.igp == "ospf" else _render_isis(node)),
        ]
        site = bgp_plan.customer_site if bgp_plan is not None else None
        if site is not None and node.device_name == site.provider:
            lines.append(
                f"/ip address add address={site.gateway}/{site.prefix.split('/')[1]} "
                f"interface={routeros_interface(site.provider_interface(node))}"
            )
        if bgp_plan is not None:
            lines.extend(_render_bgp(bgp_nodes[node.device_name], bgp_plan, filters))
        result[node.device_name] = "\n".join(lines) + "\n"
    return result


def _render_ospf(node: PlannedNode) -> list[str]:
    lines = [
        f"/routing ospf instance add name=CORE version=2 router-id={node.router_id}",
        "/routing ospf area add name=backbone instance=CORE area-id=0.0.0.0",
        f"/routing ospf interface-template add area=backbone interfaces={LOOPBACK} "
        f"networks={node.loopback}/32 type=broadcast passive cost=1",
    ]
    for iface in node.interfaces:
        lines.append(
            "/routing ospf interface-template add area=backbone "
            f"interfaces={routeros_interface(iface.name)} networks={iface.subnet} "
            f"type={'broadcast' if iface.passive else 'ptp'} "
            f"cost={iface.metric}{' passive' if iface.passive else ''}"
        )
    return lines


def isis_identity(router_id: str) -> tuple[str, str]:
    """Return the (area, system-id) pair of the FRR NET for ``router_id``."""
    parts = isis_net_from_router_id(router_id).split(".")
    return ".".join(parts[:2]), ".".join(parts[2:5])


def _render_isis(node: PlannedNode) -> list[str]:
    # Match FRR: one level-2 domain, wide metrics, point-to-point backbone
    # circuits, and passive loopback, edge and AS-boundary interfaces.
    area, system_id = isis_identity(node.router_id)
    lines = [
        f"/routing isis instance add name=CORE afi=ip areas={area} "
        f"system-id={system_id} metric-type=wide",
        f"/routing isis interface-template add instance=CORE interfaces={LOOPBACK} "
        "levels=l2 passive",
    ]
    for iface in node.interfaces:
        name = routeros_interface(iface.name)
        # RouterOS passive circuits take no metric and advertise their prefix
        # with metric 0. Each passive prefix has one origin, so path
        # selection matches FRR; only the reported route metric differs.
        circuit = "passive" if iface.passive else f"ptp ptp.l2.metric={iface.metric}"
        lines.append(
            "/routing isis interface-template add instance=CORE "
            f"interfaces={name} levels=l2 {circuit}"
        )
    return lines


def filter_rule(chain: str, rule: str) -> str:
    return f'/routing filter rule add chain={chain} rule="{rule}"'


def _business_filters(plan: BgpPlan) -> list[str]:
    prefixes = business_prefixes(origin.prefix for origin in plan.originated)
    inbound = [*prefixes, plan.customer_site.prefix] if plan.customer_site else prefixes
    lines = []
    for chain, allowed in (("BGP-IN", inbound), ("BGP-OUT", prefixes)):
        for prefix in allowed:
            lines.append(filter_rule(chain, f"if (dst == {prefix}) {{ accept; }}"))
        lines.append(filter_rule(chain, "reject;"))
    return lines


def _render_bgp(node: BgpNodePlan, plan: BgpPlan, filters: list[str]) -> list[str]:
    if (
        node.rov_reject_invalid
        or node.rpki_cache
        or node.export_deny_prefixes
        or node.rtbh_import_policy
        or node.ebgp_outbound_route_maps
    ):
        raise ValueError("RouterOS ISP does not support BGP security profiles")
    lines = []
    site = plan.customer_site
    customer_provider = (
        site if site is not None and node.device_name == site.provider else None
    )
    if node.originated:
        lines.append("/interface bridge add name=lo1 protocol-mode=none")
    for origin in node.ordered_origins:
        plen = IPv4Network(origin.prefix).prefixlen
        lines.extend(
            [
                f"/ip address add address={origin.ping_address}/{plen} interface=lo1",
                "/ip firewall address-list add list=BGP-ORIGINS "
                f"address={origin.prefix}",
            ]
        )
    if customer_provider:
        lines.append(
            f"/ip firewall address-list add list=BGP-ORIGINS address={customer_provider.prefix}"
        )
    lines.extend(filters)
    if customer_provider:
        lines += [
            filter_rule(
                "CUSTOMER-OUT", f"if (dst == {customer_provider.prefix}) {{ accept; }}"
            ),
            filter_rule("CUSTOMER-OUT", "jump BGP-OUT;"),
        ]
    for _, chain, terms in node.named_imports():
        for term in terms:
            action = "reject;"
            if term.permit:
                action = "jump BGP-IN;"
                if term.local_preference is not None:
                    action = f"set bgp-local-pref {term.local_preference}; {action}"
            lines.append(
                filter_rule(chain, f"if (dst == {term.prefix}) {{ {action} }}")
            )
        lines.append(filter_rule(chain, "jump BGP-IN;"))
    instance = (
        f"/routing bgp instance add name=CORE as={node.asn} router-id={node.router_id}"
    )
    if node.cluster_id:
        instance += f" cluster-id={node.cluster_id}"
    lines.append(instance)
    policies = node.session_policies(site, default_import="BGP-IN")
    for index, (session, inbound_chain, outbound_chain) in enumerate(policies):
        role = session.session_type
        if session.route_reflector_client:
            role = "ibgp-rr"
        command = (
            f"/routing bgp connection add name=peer-{index} instance=CORE "
            f"local.role={role} local.address={session.local_ip} "
            f"remote.address={session.remote_ip} remote.as={session.remote_asn} "
            "afi=ip connect=yes listen=yes "
            f"input.filter={inbound_chain} "
            f"output.filter-chain={outbound_chain}"
        )
        if node.originated or customer_provider:
            command += " output.network=BGP-ORIGINS"
        if plan.mode == "ebgp":
            # Keep reflected next hops unchanged (RFC 4456 section 4).
            # External-link subnets are already advertised passively in the IGP,
            # so unmodified eBGP next hops remain reachable throughout the AS.
            command += " nexthop-choice=default"
        lines.append(command)
    return lines


def _bgp_route_count(prefix: str, *, exact: bool) -> str:
    match = f"dst-address={prefix}" if exact else f"dst-address in {prefix}"
    # Routes rejected by an input filter stay visible as filtered candidates.
    return f"/routing/route/print count-only where bgp and !filtered and {match}"


def routeros_isp_readiness(
    runtime, plan: IspPlan, bgp_plan: BgpPlan | None = None, *, full: bool = False
) -> dict[str, bool]:
    """Return RouterOS checks that the shared ISP contract does not express.

    Every router must have imported its startup script; a rejected script
    raises immediately instead of waiting for the readiness deadline. IS-IS
    adjacencies are checked per planned link because the shared contract
    declares IGP adjacencies only for OSPF. As on FRR, readiness requires
    every expected BGP prefix at its observer; the full check also requires
    that no BGP speaker accepted an infrastructure prefix.
    """
    from nika.net_env.utils.routeros.common import (
        CONFIG_LOG_COMMAND,
        routeros_config_applied,
    )
    from nika.net_env.utils.routeros.parse import routeros_terse_rows
    from nika.probes.collection import VerifyCommand, collect_verify_commands
    from nika.service.lab.routeros_api import CLI_COMMAND

    neighbors = CLI_COMMAND.format(
        command="/routing/isis/neighbor/print terse where state=up"
    )
    commands = [VerifyCommand(n.device_name, CONFIG_LOG_COMMAND) for n in plan.nodes]
    if plan.igp == "isis":
        commands.extend(VerifyCommand(n.device_name, neighbors) for n in plan.nodes)
    route_counts: dict[str, list[tuple[str, str]]] = {}
    if bgp_plan is not None:
        route_counts["bgp_prefixes_propagated"] = [
            (observer, CLI_COMMAND.format(command=_bgp_route_count(p, exact=True)))
            for observer, p in bgp_plan.expect_reachable
        ]
        if full:
            speakers = sorted({s.local_device for s in bgp_plan.sessions})
            route_counts["bgp_infra_denied"] = [
                (node, CLI_COMMAND.format(command=_bgp_route_count(p, exact=False)))
                for node in speakers
                for p in bgp_plan.deny_prefixes
            ]
    commands.extend(
        VerifyCommand(node, command)
        for queries in route_counts.values()
        for node, command in queries
    )
    collected = collect_verify_commands(runtime, commands)
    checks = {
        "routeros_config_applied": routeros_config_applied(
            (n.device_name, collected.exec(n.device_name, CONFIG_LOG_COMMAND))
            for n in plan.nodes
        )
    }

    def counts(queries: list[tuple[str, str]]) -> list[int | None]:
        values = [collected.exec(node, command).strip() for node, command in queries]
        return [int(value) if value.isdigit() else None for value in values]

    if "bgp_prefixes_propagated" in route_counts:
        checks["bgp_prefixes_propagated"] = all(
            count is not None and count > 0
            for count in counts(route_counts["bgp_prefixes_propagated"])
        )
    if "bgp_infra_denied" in route_counts:
        checks["bgp_infra_denied"] = all(
            count == 0 for count in counts(route_counts["bgp_infra_denied"])
        )
    if plan.igp == "isis":
        system_ids = {n.device_name: isis_identity(n.router_id)[1] for n in plan.nodes}
        active = {link.link_id for link in active_igp_links(plan)}

        def node_ok(node: PlannedNode) -> bool:
            try:
                rows = routeros_terse_rows(collected.exec(node.device_name, neighbors))
            except ValueError:
                return False
            up = {(row.get("interface"), row.get("srcid")) for row in rows}
            return all(
                (routeros_interface(i.name), system_ids[i.peer_device]) in up
                for i in node.interfaces
                if i.link_id in active and not i.passive
            )

        checks["isis_adjacencies"] = all(node_ok(node) for node in plan.nodes)
    return checks
