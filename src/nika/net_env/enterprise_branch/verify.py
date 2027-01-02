"""Healthy-state verification for enterprise_branch."""

from __future__ import annotations

from collections.abc import Sequence
from ipaddress import IPv4Network
from itertools import combinations
from typing import TYPE_CHECKING, Any

from nika.net_env.enterprise_branch.addressing import (
    edge_name_for,
    isp_name_for,
    vrf_name,
)
from nika.net_env.enterprise_branch.edge_view import FrrEdgeView
from nika.net_env.enterprise_branch.topology import (
    LOCAL_ONLY_ROLES,
    BuiltTunnel,
    LanSpec,
    TopoSize,
    TopoSpec,
    build_topo_spec,
    overlay_qos_for,
)
from nika.net_env.verify import build_lab_verify_result
from nika.probes.collection import (
    VerifyCollection,
    VerifyCommand,
    collect_verify_commands,
    http_command,
    ping_command,
)
from nika.probes.exec import exec_or_empty, host_has_ipv4, nodes_deployed
from nika.probes.network import http_ok, ping_ok
from nika.runtime.base import LabRuntime

if TYPE_CHECKING:
    from nika.net_env.synthesis.parameters import ImportPreference

FRR_EDGES = FrrEdgeView()


def _lan_host_ip(lan: LanSpec, host_index: int = 0) -> str:
    """IPv4 of a LAN host; default is the primary (.2) endpoint."""
    # prefix is 10.x.y.0/24 → host N is .2+N
    base = lan.prefix.split("/")[0]  # 10.x.y.0
    parts = base.split(".")
    parts[-1] = str(2 + host_index)
    return ".".join(parts)


def _corp_lan(spec: TopoSpec, site: str) -> LanSpec:
    return next(lan for lan in spec.sites[site].lans if lan.role == "corp")


def _server_lan(spec: TopoSpec, site: str) -> LanSpec:
    return next(lan for lan in spec.sites[site].lans if lan.role == "server")


def _prefix_net(prefix: str) -> str:
    """Return network address without mask (FRR show ip bgp match)."""
    return prefix.split("/")[0]


def _overlay_sessions(tunnels: list[BuiltTunnel]) -> dict[str, dict[str, str]]:
    """Every designed overlay BGP session: edge -> tunnel interface -> peer."""
    sessions: dict[str, dict[str, str]] = {}
    for bt in tunnels:
        sessions.setdefault(edge_name_for(bt.spoke), {})[bt.spoke_iface] = (
            bt.hub_tunnel_ip
        )
        sessions.setdefault(edge_name_for(bt.hub), {})[bt.hub_iface] = (
            bt.spoke_tunnel_ip
        )
    return sessions


def _preferred_peers(
    tunnels: list[BuiltTunnel],
    spoke: str,
    prefix: str,
    import_preferences: Sequence[ImportPreference] = (),
) -> set[str]:
    """Peers whose designed import local preference for ``prefix`` is highest.

    Every hub re-advertises enterprise prefixes, so the spoke selects among
    these peers on local preference. Solved import preferences replace the
    tunnel's default; a denied prefix is not learned from that peer.
    """
    candidates: dict[str, int] = {}
    for bt in tunnels:
        if bt.spoke != spoke:
            continue
        preference: int | None = bt.local_pref
        for solved in import_preferences:
            if (solved.node, solved.interface) != (
                edge_name_for(spoke),
                bt.spoke_iface,
            ):
                continue
            if solved.prefix is None:
                preference = solved.local_preference
            elif IPv4Network(solved.prefix) == IPv4Network(prefix):
                preference = solved.local_preference if solved.permit else None
                break
        if preference is not None:
            candidates[bt.hub_tunnel_ip] = preference
    best = max(candidates.values(), default=None)
    return {peer for peer, value in candidates.items() if value == best}


# Provider routing-table query; native provider routers supply their own.
FRR_PROVIDER_ROUTES = "vtysh -c 'show ip route'"


def _collect(
    runtime, spec, tunnels, view, *, full, provider_routes=FRR_PROVIDER_ROUTES
):
    commands = []

    def add(node, command, timeout=20):
        commands.append(VerifyCommand(node, command, timeout))

    def ping(node, target):
        add(node, ping_command(target), 15)

    hq_corp = _corp_lan(spec, "hq")
    hq_srv = _server_lan(spec, "hq")
    hq_ip, srv_ip = _lan_host_ip(hq_corp), _lan_host_ip(hq_srv)
    if not full:
        add(hq_corp.host_name, "ip -4 -o addr show dev eth0", 10)
        add(edge_name_for("hq"), view.routing_process, 10)
        for edge in _overlay_sessions(tunnels):
            add(edge, view.bgp_peers.command)
        for spoke in spec.branch_names():
            add(edge_name_for(spoke), view.bgp_rib)
            for lan in (hq_corp, hq_srv):
                add(edge_name_for(spoke), view.installed_route(lan.prefix))
            ping(_corp_lan(spec, spoke).host_name, srv_ip)
        return collect_verify_commands(runtime, commands)
    for site in spec.sites.values():
        add(edge_name_for(site.name), view.vrf_list, 15)
        for lan in site.lans:
            for host in lan.host_names:
                add(host, "ip -4 -o addr show dev eth0", 10)
            if lan.role in LOCAL_ONLY_ROLES:
                remote = (
                    _corp_lan(spec, spec.branch_names()[0])
                    if site.name == "hq" and spec.branch_names()
                    else hq_corp
                )
                for host in lan.host_names:
                    ping(host, _lan_host_ip(remote))
                    ping(host, _lan_host_ip(_corp_lan(spec, site.name)))
    seen = set()
    for tunnel in tunnels:
        left, right = edge_name_for(tunnel.spoke), edge_name_for(tunnel.hub)
        add(left, view.ping(tunnel.hub_wan_ip), 15)
        add(right, view.ping(tunnel.spoke_wan_ip), 15)
        for edge, interface in ((left, tunnel.spoke_iface), (right, tunnel.hub_iface)):
            add(edge, view.wireguard(interface), 15)
            add(edge, view.bgp_peers.command)
            if (edge, interface) not in seen:
                seen.add((edge, interface))
                for command in view.qos(interface):
                    add(edge, command, 15)
        if not tunnel.primary and tunnel.spoke in spec.branch_names():
            add(left, view.bgp_route(hq_corp.prefix))
    dc2 = _corp_lan(spec, "dc2")
    dc2_ip = _lan_host_ip(dc2)
    dc2_srv_ip = _lan_host_ip(_server_lan(spec, "dc2"))
    for spoke in spec.branch_names():
        edge, corp = edge_name_for(spoke), _corp_lan(spec, spoke)
        add(edge, view.bgp_rib)
        for command in view.vrf_ribs(vrf_name("corp"), routing_table_first=True):
            add(edge, command, 15)
        for lan in spec.sites[spoke].lans:
            if lan.role in LOCAL_ONLY_ROLES:
                for command in view.vrf_ribs(lan.vrf, routing_table_first=False):
                    add(edge, command, 15)
        ping(corp.host_name, hq_ip)
        ping(hq_corp.host_name, _lan_host_ip(corp))
        add(corp.host_name, http_command(f"http://{srv_ip}/"))
        ping(corp.host_name, dc2_ip)
        ping(dc2.host_name, _lan_host_ip(corp))
        add(corp.host_name, http_command(f"http://{dc2_srv_ip}/"))
    ping(hq_corp.host_name, dc2_ip)
    ping(dc2.host_name, hq_ip)
    add(dc2.host_name, http_command(f"http://{srv_ip}/"))
    for source, destination in combinations(spec.branch_names(), 2):
        target_lan = _corp_lan(spec, destination)
        target = _lan_host_ip(target_lan)
        ping(_corp_lan(spec, source).host_name, target)
        add(
            edge_name_for(source),
            view.route_lookup(vrf_name("corp"), target, target_lan.prefix),
            15,
        )
    for provider in spec.providers:
        add(isp_name_for(provider), "ip route", 15)
        add(isp_name_for(provider), provider_routes, 15)
    return collect_verify_commands(runtime, commands)


def verify_enterprise_branch_lab_startup(
    runtime: LabRuntime,
    *,
    scenario_name: str,
    topo_size: TopoSize,
    built_tunnels: list[BuiltTunnel] | None = None,
    spec: TopoSpec | None = None,
    edge_view: FrrEdgeView = FRR_EDGES,
    import_preferences: Sequence[ImportPreference] = (),
    **_kwargs: Any,
) -> dict[str, Any]:
    """Bounded readiness: nodes, HQ edge routing, and every branch overlay to HQ.

    Every designed overlay BGP session must be Established, and each branch
    must forward to HQ through its preferred peer, so a late primary session
    cannot change the best path after readiness.
    """
    spec = spec or build_topo_spec(topo_size)
    view = edge_view
    tunnels = list(built_tunnels or [])
    collected = _collect(runtime, spec, tunnels, view, full=False)
    hq_corp = _corp_lan(spec, "hq")
    hq_srv = _server_lan(spec, "hq")
    hq_srv_ip = _lan_host_ip(hq_srv)
    checks = {
        "nodes_deployed": nodes_deployed(collected, spec.all_node_names()),
        "hq_corp_ipv4": host_has_ipv4(collected, hq_corp.host_name, "10.0.10.2"),
        "hq_edge_frr": view.routing_process_ok(
            edge_name_for("hq"),
            exec_or_empty(
                collected, edge_name_for("hq"), view.routing_process, timeout=10
            ),
        ),
    }

    for edge, peers in _overlay_sessions(tunnels).items():
        established = view.bgp_peers.established_peers(
            exec_or_empty(collected, edge, view.bgp_peers.command)
        )
        for iface, peer in peers.items():
            checks[f"bgp_established_{edge}_{iface}"] = peer in established

    for spoke in spec.branch_names():
        edge = edge_name_for(spoke)
        rib = exec_or_empty(collected, edge, view.bgp_rib)
        for role, lan in (("corp", hq_corp), ("server", hq_srv)):
            checks[f"overlay_hq_{role}_on_{spoke}"] = _prefix_net(lan.prefix) in rib
            if built_tunnels is None:
                continue
            preferred = _preferred_peers(tunnels, spoke, lan.prefix, import_preferences)
            installed = view.installed_next_hops(
                lan.prefix,
                exec_or_empty(collected, edge, view.installed_route(lan.prefix)),
            )
            checks[f"preferred_path_hq_{role}_on_{spoke}"] = (
                bool(installed) and installed <= preferred
            )
        checks[f"e2e_{spoke}_to_hq_server"] = ping_ok(
            collected, _corp_lan(spec, spoke).host_name, hq_srv_ip
        )
    return collected.finish(
        build_lab_verify_result(
            scenario_name=scenario_name,
            verified=all(checks.values()),
            checks=checks,
            details={"startup_check": True, "topo_size": topo_size},
        )
    )


def _tunnel_checks(
    observations: VerifyCollection,
    tunnels: list[BuiltTunnel],
    view: FrrEdgeView,
    established: dict[str, set[str]],
) -> dict[str, bool]:
    if not tunnels:
        return {"underlay_any_tunnel": False}
    checks = {}
    for tunnel in tunnels:
        spoke = edge_name_for(tunnel.spoke)
        hub = edge_name_for(tunnel.hub)
        tag = f"{tunnel.spoke}_{tunnel.hub}_{tunnel.provider}_{'pri' if tunnel.primary else 'bak'}"
        checks[f"underlay_{tag}_spoke_to_hub"] = view.ping_ok(
            observations, spoke, tunnel.hub_wan_ip
        )
        checks[f"underlay_{tag}_hub_to_spoke"] = view.ping_ok(
            observations, hub, tunnel.spoke_wan_ip
        )
        for role, edge, iface in (
            ("spoke", spoke, tunnel.spoke_iface),
            ("hub", hub, tunnel.hub_iface),
        ):
            output = exec_or_empty(observations, edge, view.wireguard(iface))
            checks[f"wg_{tag}_{role}"] = view.wireguard_ok(iface, output)
        checks[f"bgp_{tag}_spoke"] = tunnel.hub_tunnel_ip in established[spoke]
        checks[f"bgp_{tag}_hub"] = tunnel.spoke_tunnel_ip in established[hub]
    return checks


def _overlay_checks(
    observations: VerifyCollection, spec: TopoSpec, view: FrrEdgeView
) -> dict[str, bool]:
    checks = {}
    corp = _prefix_net(_corp_lan(spec, "hq").prefix)
    server = _prefix_net(_server_lan(spec, "hq").prefix)
    local = [_prefix_net(p) for p in spec.local_only_prefixes()]
    for spoke in spec.branch_names():
        edge = edge_name_for(spoke)
        bgp = exec_or_empty(observations, edge, view.bgp_rib)
        corp_rib = ""
        for command in view.vrf_ribs(vrf_name("corp"), routing_table_first=True):
            corp_rib = exec_or_empty(observations, edge, command)
            if corp_rib.strip():
                break
        for name, rib in (("overlay", bgp), ("vrf_corp", corp_rib)):
            checks[f"{name}_hq_corp_on_{spoke}"] = corp in rib
            checks[f"{name}_hq_server_on_{spoke}"] = server in rib
            for net in local:
                checks[f"{name}_no_{net}_on_{spoke}"] = net not in rib
        for lan in spec.sites[spoke].lans:
            if lan.role not in LOCAL_ONLY_ROLES:
                continue
            rib = "".join(
                exec_or_empty(observations, edge, command)
                for command in view.vrf_ribs(lan.vrf, routing_table_first=False)
            )
            checks[f"vrf_{lan.role}_no_hq_corp_on_{spoke}"] = corp not in rib
            checks[f"vrf_{lan.role}_no_hq_server_on_{spoke}"] = server not in rib
    return checks


def _reachability_checks(
    observations: VerifyCollection, spec: TopoSpec, view: FrrEdgeView
) -> dict[str, bool]:
    checks = {}
    spokes = spec.branch_names()
    corp = {site: _corp_lan(spec, site) for site in ("hq", "dc2", *spokes)}
    servers = {
        hub: f"http://{_lan_host_ip(_server_lan(spec, hub))}/" for hub in ("hq", "dc2")
    }
    for spoke in spokes:
        host = corp[spoke].host_name
        for hub, url in servers.items():
            checks[f"e2e_{spoke}_to_{hub}_corp"] = ping_ok(
                observations, host, _lan_host_ip(corp[hub])
            )
            checks[f"e2e_{hub}_to_{spoke}_corp"] = ping_ok(
                observations, corp[hub].host_name, _lan_host_ip(corp[spoke])
            )
            checks[f"e2e_{spoke}_http_{hub}_server"] = http_ok(observations, host, url)

    hq, dc2 = corp["hq"], corp["dc2"]
    checks["e2e_hq_to_dc2_corp"] = ping_ok(
        observations, hq.host_name, _lan_host_ip(dc2)
    )
    checks["e2e_dc2_to_hq_corp"] = ping_ok(
        observations, dc2.host_name, _lan_host_ip(hq)
    )
    checks["e2e_dc2_http_hq_server"] = http_ok(
        observations, dc2.host_name, servers["hq"]
    )
    for a, b in combinations(spokes, 2):
        target = _lan_host_ip(corp[b])
        command = view.route_lookup(vrf_name("corp"), target, corp[b].prefix)
        route = exec_or_empty(observations, edge_name_for(a), command)
        checks[f"e2e_{a}_to_{b}"] = ping_ok(observations, corp[a].host_name, target)
        checks[f"overlay_path_{a}_to_{b}"] = view.overlay_path_ok(route)
    return checks


def _isolation_checks(
    observations: VerifyCollection, spec: TopoSpec, provider_routes: str
) -> dict[str, bool]:
    checks = {}
    prefixes = [_prefix_net(p) for p in spec.advertised_prefixes()]
    for provider in spec.providers:
        isp = isp_name_for(provider)
        routes = exec_or_empty(observations, isp, "ip route")
        rib = exec_or_empty(observations, isp, provider_routes)
        checks[f"provider_{provider}_no_enterprise"] = not any(
            net in routes or net in rib for net in prefixes
        )
    spokes = spec.branch_names()
    for site in spec.sites.values():
        remote = next(iter(spokes), None) if site.name == "hq" else "hq"
        for lan in site.lans:
            if lan.role not in LOCAL_ONLY_ROLES:
                continue
            if not remote:
                checks.update(
                    {f"{lan.role}_{host}_isolated": True for host in lan.host_names}
                )
                continue
            for suffix, name in (("isolated", remote), ("no_local_corp", site.name)):
                ip = _lan_host_ip(_corp_lan(spec, name))
                for host in lan.host_names:
                    checks[f"{lan.role}_{host}_{suffix}"] = not ping_ok(
                        observations, host, ip
                    )
    return checks


def _path_checks(
    observations: VerifyCollection,
    spec: TopoSpec,
    tunnels: list[BuiltTunnel],
    view: FrrEdgeView,
    topo_size: TopoSize,
    established: dict[str, set[str]],
) -> dict[str, bool]:
    checks = {}
    qos = overlay_qos_for(topo_size)
    interfaces = dict.fromkeys(
        endpoint
        for t in tunnels
        for endpoint in (
            (edge_name_for(t.spoke), t.spoke_iface),
            (edge_name_for(t.hub), t.hub_iface),
        )
    )
    for edge, iface in interfaces:
        outputs = tuple(
            exec_or_empty(observations, edge, cmd) for cmd in view.qos(iface)
        )
        for key, value in view.qos_checks(outputs, qos).items():
            checks[f"qos_{key}_{edge}_{iface}"] = value

    backups = [t for t in tunnels if not t.primary]
    checks["backup_paths_present"] = bool(backups)
    for t in backups:
        tag = f"{t.spoke}_{t.hub}_{t.provider}"
        checks[f"backup_bgp_{tag}"] = (
            t.hub_tunnel_ip in established[edge_name_for(t.spoke)]
        )

    # The primary-path preference applies only to spokes with a backup.
    hq = _corp_lan(spec, "hq")
    for spoke in sorted({t.spoke for t in backups}.intersection(spec.branch_names())):
        primary = next((t for t in tunnels if t.primary and t.spoke == spoke), None)
        if primary:
            best = exec_or_empty(
                observations, edge_name_for(spoke), view.bgp_route(hq.prefix)
            )
            checks[f"primary_path_{spoke}"] = primary.hub_tunnel_ip in best
    return checks


def verify_enterprise_branch_lab(
    runtime: LabRuntime,
    *,
    scenario_name: str,
    topo_size: TopoSize,
    built_tunnels: list[BuiltTunnel] | None = None,
    spec: TopoSpec | None = None,
    edge_view: FrrEdgeView = FRR_EDGES,
    provider_routes: str = FRR_PROVIDER_ROUTES,
    **_kwargs: Any,
) -> dict[str, Any]:
    spec = spec or build_topo_spec(topo_size)
    tunnels = list(built_tunnels or [])
    # Remote reads already run in parallel in the collector. All checks below
    # evaluate the same in-memory observations.
    observations = _collect(
        runtime, spec, tunnels, edge_view, full=True, provider_routes=provider_routes
    )
    checks = {"nodes_deployed": nodes_deployed(observations, spec.all_node_names())}
    for site in spec.sites.values():
        for lan in site.lans:
            for index, host in enumerate(lan.host_names):
                checks[f"host_ipv4_{host}"] = host_has_ipv4(
                    observations, host, _lan_host_ip(lan, index)
                )
    for site in spec.sites.values():
        vrfs = exec_or_empty(observations, edge_name_for(site.name), edge_view.vrf_list)
        for lan in site.lans:
            checks[f"vrf_{site.name}_{lan.role}"] = lan.vrf in vrfs

    peers = edge_view.bgp_peers
    established = {
        edge: peers.established_peers(exec_or_empty(observations, edge, peers.command))
        for edge in _overlay_sessions(tunnels)
    }
    checks.update(_tunnel_checks(observations, tunnels, edge_view, established))
    checks.update(_overlay_checks(observations, spec, edge_view))
    checks.update(_reachability_checks(observations, spec, edge_view))
    checks.update(_isolation_checks(observations, spec, provider_routes))
    checks.update(
        _path_checks(observations, spec, tunnels, edge_view, topo_size, established)
    )
    return observations.finish(
        build_lab_verify_result(
            scenario_name=scenario_name,
            verified=all(checks.values()),
            checks=checks,
            details={
                "topo_size": topo_size,
                "failed": [key for key, ok in checks.items() if not ok],
                "check_count": len(checks),
            },
        )
    )
