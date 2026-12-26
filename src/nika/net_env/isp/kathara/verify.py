"""Startup verification for the ISP scenario."""

from __future__ import annotations

from collections import defaultdict
from ipaddress import IPv4Network
from typing import Any

from nika.net_env.contract import (
    ValidationContract,
)
from nika.net_env.frr_validation import (
    intent_commands,
    selected_bgp_path,
    verify_frr_contract,
)
from nika.net_env.isp.traffic_stubs import IspTrafficAttachment
from nika.net_env.isp.verify_support import (
    check_forwarding,
    finish_isp_checks,
    sample_traffic,
)
from nika.net_env.routing.bgp.plan import BgpPlan
from nika.net_env.routing.fib import LINUX_FIB_COMMAND, linux_fib
from nika.net_env.routing.igp.plan import RoutingPlan, active_igp_links, igp_components
from nika.net_env.verify import frr_active_or_heal
from nika.probes.collection import (
    VerifyCollection,
    VerifyCommand,
    collect_verify_commands,
    ping_command,
)
from nika.probes.exec import exec_or_empty, host_has_ipv4, nodes_deployed
from nika.probes.network import ping_ok
from nika.probes.routing import frr_bgp_established_peers
from nika.runtime.base import LabRuntime
from nika.utils.parallel import bounded_parallel_map


def _collect(runtime, plan, bgp_plan, traffic, contract, healed, *, full):
    commands = []
    for node in plan.nodes:
        device = node.device_name
        commands.extend(
            [
                VerifyCommand(device, "systemctl is-active frr"),
                VerifyCommand(device, "pgrep -x zebra"),
            ]
        )
        commands.append(
            VerifyCommand(
                device,
                "vtysh -c 'show isis neighbor'"
                if plan.igp == "isis"
                else "vtysh -c 'show ip ospf neighbor'",
            )
        )
        if full:
            commands.extend(
                [
                    VerifyCommand(device, "ip -j -4 addr show", 10),
                    VerifyCommand(device, LINUX_FIB_COMMAND),
                ]
            )
        if bgp_plan:
            commands.extend(
                [
                    VerifyCommand(device, "vtysh -c 'show bgp summary json'"),
                    VerifyCommand(device, _BGP_TABLE),
                ]
            )
    commands.extend(
        VerifyCommand(source, ping_command(target), 15)
        for source, target in _loopback_probes(plan)
    )
    if traffic and full:
        by_router = {host.router_device: host for host in traffic.hosts}
        for host in traffic.hosts:
            commands.extend(
                [
                    VerifyCommand(
                        host.host_name, f"ip -4 -o addr show dev {host.host_iface}", 10
                    ),
                    VerifyCommand(host.host_name, ping_command(host.gateway), 15),
                ]
            )
        for component in igp_components(plan):
            hosts = [by_router[router] for router in component if router in by_router]
            if len(hosts) >= 2:
                commands.append(
                    VerifyCommand(
                        hosts[0].host_name, ping_command(hosts[-1].address), 15
                    )
                )
    if contract:
        commands.extend(intent_commands(contract))
    if bgp_plan:
        site = bgp_plan.customer_site
        if full and site is not None:
            commands.append(
                VerifyCommand(site.host_name, ping_command(site.service_address), 15)
            )
        if bgp_plan.inventory.get("rpki"):
            commands.append(
                VerifyCommand(
                    str(bgp_plan.inventory["rov_observer"]),
                    "vtysh -c 'show rpki cache-connection'",
                )
            )
        if full and bgp_plan.inventory.get("rtbh"):
            info = bgp_plan.inventory
            provider, prefix = (
                str(info["rtbh_provider_device"]),
                str(info["target_prefix"]),
            )
            commands.extend(
                [
                    VerifyCommand(
                        provider, f"vtysh -c 'show bgp ipv4 unicast {prefix}'"
                    ),
                    VerifyCommand(provider, f"vtysh -c 'show ip route {prefix}'"),
                ]
            )
            if traffic and info.get("data_plane_observer_host"):
                commands.append(
                    VerifyCommand(
                        str(info["data_plane_observer_host"]),
                        ping_command(str(info["target_ping_address"]), count=3),
                        15,
                    )
                )
    observed = collect_verify_commands(runtime, commands)
    refresh = set()
    if healed is not None:
        for node in plan.nodes:
            device = node.device_name
            if (
                observed.exec(device, "systemctl is-active frr") != "active"
                and observed.exec(device, "pgrep -x zebra")
                and device not in healed
            ):
                frr_active_or_heal(runtime, device, healed)
                refresh.add(device)
    if (
        bgp_plan
        and bgp_plan.inventory.get("rpki")
        and not _rpki_rtr_ok(observed, bgp_plan)
    ):
        observer = str(bgp_plan.inventory["rov_observer"])
        exec_or_empty(
            runtime,
            observer,
            "vtysh -c 'rpki start' >/dev/null 2>&1 || true",
            timeout=20,
        )
        refresh.add(observer)
    if refresh:
        observed = observed.merged(
            collect_verify_commands(
                runtime,
                [command for command in commands if command.node in refresh],
                nodes=observed.nodes,
            )
        )
    return observed


def verify_isp_lab(
    runtime: LabRuntime,
    *,
    plan: RoutingPlan,
    scenario_name: str,
    bgp_plan: BgpPlan | None = None,
    traffic: IspTrafficAttachment | None = None,
    full: bool = True,
    contract: ValidationContract | None = None,
    frr_healed: set[str] | None = None,
) -> dict[str, Any]:
    expected = [node.device_name for node in plan.nodes]
    if traffic is not None:
        expected.extend(h.host_name for h in traffic.hosts)
    if bgp_plan is not None and bgp_plan.inventory.get("rpki"):
        rtr = bgp_plan.inventory.get("rpki_rtr") or {}
        machine = rtr.get("machine")
        if machine:
            expected.append(str(machine))
    if bgp_plan is not None and bgp_plan.customer_site is not None:
        expected.append(bgp_plan.customer_site.host_name)
    host_count = len(traffic.hosts) if traffic else 0
    if not full:
        contract = None
    traffic = sample_traffic(traffic, contract, bgp_plan) if full else None
    collected = _collect(
        runtime, plan, bgp_plan, traffic, contract, frr_healed, full=full
    )
    checks = {
        "nodes_deployed": nodes_deployed(collected, expected),
        "frr_active": _frr_active(collected, plan, frr_healed),
        "igp_adjacencies": _igp_adjacencies_ok(collected, plan),
        # Adjacencies can form before SPF installs the loopback routes.
        "loopbacks_reachable": _loopbacks_reachable(collected, plan),
    }
    details: dict[str, Any] = {
        "topology_name": plan.topology_name,
        "igp": plan.igp,
        "bgp_mode": bgp_plan.mode if bgp_plan is not None else "none",
    }
    if not full:
        if bgp_plan is not None:
            checks["bgp_sessions"] = _bgp_sessions_ok(collected, bgp_plan)
            checks["bgp_prefixes_propagated"] = _bgp_prefixes_propagated_ok(
                collected, bgp_plan
            )
            if bgp_plan.inventory.get("rpki"):
                checks["rpki_rtr_connected"] = _rpki_rtr_ok(collected, bgp_plan)
        return finish_isp_checks(collected, scenario_name, checks, details)

    checks["inventory_addresses"] = _inventory_addresses_ok(collected, plan)
    details.update(
        node_count=len(plan.nodes),
        link_count=len(plan.links),
        inventory=plan.inventory,
        traffic_stubs=bool(
            (plan.inventory.get("traffic") or {}).get("stubs")
            or plan.inventory.get("hosts")
        ),
    )
    if traffic is not None:
        checks["stub_hosts_addressed"] = _stub_hosts_addressed_ok(collected, traffic)
        checks["stub_gateway_reachable"] = _stub_gateway_ok(collected, traffic)
        checks["stub_remote_reachable"] = _stub_remote_ok(collected, traffic)
        details["hosts"] = plan.inventory.get("hosts")
    if bgp_plan is not None:
        checks["bgp_sessions"] = _bgp_sessions_ok(collected, bgp_plan)
        checks["bgp_prefixes_originated"] = _bgp_prefixes_originated_ok(
            collected, bgp_plan
        )
        checks["bgp_prefixes_propagated"] = _bgp_prefixes_propagated_ok(
            collected, bgp_plan
        )
        checks["bgp_infra_denied"] = _bgp_infra_denied_ok(collected, bgp_plan)
        if bgp_plan.inventory.get("rpki"):
            checks["rpki_rtr_connected"] = _rpki_rtr_ok(collected, bgp_plan)
            checks["rpki_leak_absent"] = _rpki_leak_absent_ok(collected, bgp_plan)
        if bgp_plan.customer_site is not None:
            site = bgp_plan.customer_site
            checks["customer_site_reaches_service"] = ping_ok(
                collected, site.host_name, site.service_address
            )
        if bgp_plan.inventory.get("rtbh"):
            checks["rtbh_baseline_healthy"] = _rtbh_baseline_healthy_ok(
                collected, bgp_plan, traffic
            )
        details["bgp"] = bgp_plan.inventory
    check_forwarding(collected, plan, LINUX_FIB_COMMAND, linux_fib, checks, details)
    details["host_coverage"] = {
        "total": host_count,
        "checked": [host.host_name for host in traffic.hosts] if traffic else [],
        "selection": "component endpoints and explicit contract/RTBH endpoints",
    }
    if contract is not None:
        report = verify_frr_contract(collected, contract=contract, plan=plan)
        checks["contract_required_intents"] = report.status == "passed"
        details["validation"] = report.model_dump(mode="json")
    return finish_isp_checks(collected, scenario_name, checks, details)


def _igp_adjacencies_ok(
    runtime: LabRuntime | VerifyCollection, plan: RoutingPlan
) -> bool:
    if not plan.links:
        return True
    if plan.igp == "isis":
        return _isis_adjacencies_ok(runtime, plan)
    if plan.igp == "ospf":
        return _ospf_adjacencies_ok(runtime, plan)
    return False


def _frr_active(
    runtime: LabRuntime, plan: RoutingPlan, healed: set[str] | None = None
) -> bool:
    return all(
        bounded_parallel_map(
            lambda node: frr_active_or_heal(runtime, node.device_name, healed),
            plan.nodes,
        )
    )


def _isis_adjacencies_ok(
    runtime: LabRuntime | VerifyCollection, plan: RoutingPlan
) -> bool:
    degree: dict[str, int] = defaultdict(int)
    for link in active_igp_links(plan):
        degree[link.endpoint_a] += 1
        degree[link.endpoint_b] += 1

    def node_ok(node) -> bool:
        need = degree[node.device_name]
        if need == 0:
            return True
        output = exec_or_empty(
            runtime, node.device_name, "vtysh -c 'show isis neighbor'", timeout=20
        )
        up = sum(1 for line in output.splitlines() if _isis_up(line))
        return up >= need

    return all(bounded_parallel_map(node_ok, plan.nodes))


def _isis_up(line: str) -> bool:
    fields = line.split()
    return len(fields) >= 4 and fields[3] == "Up"


def _ospf_adjacencies_ok(
    runtime: LabRuntime | VerifyCollection, plan: RoutingPlan
) -> bool:
    degree: dict[str, int] = defaultdict(int)
    for link in active_igp_links(plan):
        degree[link.endpoint_a] += 1
        degree[link.endpoint_b] += 1

    def node_ok(node) -> bool:
        need = degree[node.device_name]
        if need == 0:
            return True
        output = exec_or_empty(
            runtime,
            node.device_name,
            "vtysh -c 'show ip ospf neighbor'",
            timeout=20,
        )
        full = 0
        for line in output.splitlines():
            fields = line.split()
            if any(field.startswith("Full") for field in fields):
                full += 1
        return full >= need

    return all(bounded_parallel_map(node_ok, plan.nodes))


def _loopback_probes(plan):
    loopbacks = {node.device_name: node.loopback for node in plan.nodes}
    return [
        (component[0], loopbacks[peer])
        for component in igp_components(plan)
        for peer in component
    ]


def _loopbacks_reachable(runtime: LabRuntime, plan: RoutingPlan) -> bool:
    return all(
        ping_ok(runtime, source, target) for source, target in _loopback_probes(plan)
    )


def _inventory_addresses_ok(runtime: VerifyCollection, plan: RoutingPlan) -> bool:
    for node in plan.nodes:
        try:
            addresses = {
                row["ifname"]: {
                    entry["local"]
                    for entry in row.get("addr_info", [])
                    if entry.get("family") == "inet"
                }
                for row in runtime.json(node.device_name, "ip -j -4 addr show")
            }
        except (ValueError, KeyError, TypeError):
            return False
        if node.loopback not in addresses.get("lo", set()):
            return False
        if any(
            interface.address not in addresses.get(interface.name, set())
            for interface in node.interfaces
        ):
            return False
    return True


def _stub_hosts_addressed_ok(
    runtime: VerifyCollection, traffic: IspTrafficAttachment
) -> bool:
    for host in traffic.hosts:
        if not host_has_ipv4(runtime, host.host_name, host.address, intf="eth0"):
            return False
    for edge in traffic.edge_links:
        rows = runtime.json(edge.router_device, "ip -j -4 addr show")
        if not any(
            row["ifname"] == edge.router_iface
            and any(
                entry.get("local") == edge.router_address
                for entry in row.get("addr_info", [])
            )
            for row in rows
        ):
            return False
    return True


def _stub_gateway_ok(
    runtime: LabRuntime | VerifyCollection, traffic: IspTrafficAttachment
) -> bool:
    if not traffic.hosts:
        return True
    for host in traffic.hosts:
        if not ping_ok(runtime, host.host_name, host.gateway, count=1):
            return False
    return True


def _stub_remote_ok(runtime: LabRuntime, traffic: IspTrafficAttachment) -> bool:
    host_by_router = {host.router_device: host for host in traffic.hosts}
    for component in igp_components(traffic.plan):
        hosts = sorted(
            (
                host_by_router[router]
                for router in component
                if router in host_by_router
            ),
            key=lambda host: host.host_name,
        )
        if len(hosts) >= 2 and not ping_ok(
            runtime, hosts[0].host_name, hosts[-1].address, count=1
        ):
            return False
    return True


def _bgp_sessions_ok(runtime: LabRuntime | VerifyCollection, bgp_plan: BgpPlan) -> bool:
    """Every planned session endpoint should show Established for the peer IP."""
    needed: dict[str, set[str]] = defaultdict(set)
    for sess in bgp_plan.sessions:
        needed[sess.local_device].add(sess.remote_ip)

    def device_ok(item: tuple[str, set[str]]) -> bool:
        device, peers = item
        output = exec_or_empty(
            runtime, device, "vtysh -c 'show bgp summary json'", timeout=20
        )
        established = frr_bgp_established_peers(output)
        return peers.issubset(established)

    return all(bounded_parallel_map(device_ok, needed.items()))


_BGP_TABLE = "vtysh -c 'show bgp ipv4 unicast json'"


def _bgp_routes(runtime, device):
    data = runtime.json(device, _BGP_TABLE)
    if not isinstance(data.get("routes"), dict):
        raise ValueError(f"missing BGP route table on {device}")
    return data["routes"]


def _bgp_prefixes_originated_ok(runtime, bgp_plan):
    try:
        return all(
            bool(_bgp_routes(runtime, origin.device).get(origin.prefix))
            for origin in bgp_plan.originated
        )
    except (ValueError, KeyError, TypeError):
        return False


def _bgp_prefixes_propagated_ok(runtime, bgp_plan):
    # Propagation is a control-plane property. An unbound ping may choose an
    # infrastructure source that another AS intentionally does not import.
    # Data-plane checks use the explicit endpoints in the validation contract.
    try:
        return all(
            any(
                path.get("valid") and selected_bgp_path(path)
                for path in _bgp_routes(runtime, observer).get(prefix, [])
            )
            for observer, prefix in bgp_plan.expect_reachable
        )
    except (ValueError, KeyError, TypeError):
        return False


def _bgp_infra_denied_ok(runtime, bgp_plan):
    """No BGP speaker carries a route inside an infrastructure prefix."""
    try:
        denied = [IPv4Network(prefix) for prefix in bgp_plan.deny_prefixes]
        return not any(
            IPv4Network(prefix, strict=False).subnet_of(network)
            for device in {session.local_device for session in bgp_plan.sessions}
            for prefix in _bgp_routes(runtime, device)
            for network in denied
        )
    except (ValueError, KeyError, TypeError):
        return False


def _rtbh_baseline_healthy_ok(
    runtime: LabRuntime,
    bgp_plan: BgpPlan,
    traffic: IspTrafficAttachment | None,
) -> bool:
    """Healthy RTBH lab: no community tag, no discard forwarding, observer can ping."""
    prefix = str(bgp_plan.inventory.get("target_prefix") or "")
    community = str(bgp_plan.inventory.get("blackhole_community") or "")
    ping_addr = str(bgp_plan.inventory.get("target_ping_address") or "")
    provider = str(bgp_plan.inventory.get("rtbh_provider_device") or "")
    observer = str(bgp_plan.inventory.get("data_plane_observer_host") or "")
    discard_nh = str(bgp_plan.inventory.get("discard_next_hop") or "")
    if not prefix or not community or not ping_addr or not provider:
        return False

    route_out = exec_or_empty(
        runtime,
        provider,
        f"vtysh -c 'show bgp ipv4 unicast {prefix}'",
        timeout=20,
    )
    if community in route_out and "Community" in route_out:
        # Ignore incidental matches in unrelated output; require community attribute.
        comm_lines = [
            line
            for line in route_out.splitlines()
            if "community" in line.lower() and community in line
        ]
        if comm_lines:
            return False

    fib_out = exec_or_empty(
        runtime,
        provider,
        f"vtysh -c 'show ip route {prefix}'",
        timeout=20,
    )
    if discard_nh and discard_nh in fib_out and "blackhole" in fib_out.lower():
        return False
    if "Null0" in fib_out and prefix.split("/")[0] in fib_out:
        return False

    if traffic is not None and observer:
        return ping_ok(runtime, observer, ping_addr, count=3)
    return True


def _rpki_rtr_ok(runtime: LabRuntime | VerifyCollection, bgp_plan: BgpPlan) -> bool:
    """ROV observer has an established RPKI cache connection."""
    observer = str(bgp_plan.inventory.get("rov_observer") or "")
    if not observer:
        return False
    output = exec_or_empty(
        runtime, observer, "vtysh -c 'show rpki cache-connection'", timeout=20
    )
    # FRR marks the cache "(connected)" only while the RTR session is up.
    return "(connected)" in output


def _path_origin_asn(path: dict) -> str:
    aspath = path.get("path")
    if aspath is None:
        aspath = (path.get("aspath") or {}).get("string")
    tokens = str(aspath or "").split()
    return tokens[-1] if tokens else ""


def _rpki_leak_absent_ok(runtime, bgp_plan):
    """Healthy state: observers hold the leak-target prefixes only from their
    legitimate origin, never with the leaker AS as origin."""
    inventory = bgp_plan.inventory
    prefixes = [str(p) for p in (inventory.get("leak_prefixes") or [])]
    leaker_asn = str(inventory.get("leaker_asn") or "")
    observers = [
        str(inventory.get(key) or "") for key in ("rov_observer", "non_rov_observer")
    ]
    observers = [observer for observer in observers if observer]
    if not prefixes or not observers or not leaker_asn:
        return False
    try:
        for observer in observers:
            routes = _bgp_routes(runtime, observer)
            for prefix in prefixes:
                paths = routes.get(prefix) or []
                if not paths or any(
                    _path_origin_asn(path) == leaker_asn for path in paths
                ):
                    return False
    except (ValueError, KeyError, TypeError):
        return False
    return True
