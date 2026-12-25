"""Startup verification signals for campus_lan scenarios."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from nika.net_env.verify import build_lab_verify_result
from nika.probes.collection import (
    VerifyCommand,
    collect_verify_commands,
    http_command,
    ping_command,
)
from nika.runtime.base import LabRuntime

PROBE_HOST = "pc_1_1_1_1"
PEER_HOST = "pc_2_1_1_1"
CORE_ROUTER = "router_core_1"
DIST_ROUTER_DHCP = "router_dist_1_1"
DNS_SERVER = "dns_server"
WEB_SERVER = "web_server_0"
LOAD_BALANCER = "load_balancer"

HOST_GATEWAY = "10.1.1.1"
DNS_SERVER_IP = "10.200.0.2"
WEB0_IP = "10.200.0.3"
WEB0_URL = "http://web0.local/"
WEB3_URL = "http://web3.local/"
WEB99_URL = "http://web99.local/"

MIN_OSPF_NEIGHBORS = 2
DHCP_HOST_RANGE = re.compile(r"10\.1\.1\.(?:[1-9]\d|100)")
_WEB_SERVER_NODE = re.compile(r"web_server_(\d+)")


def web_server_dns_name(host: str) -> str:
    """Name the campus DNS zone gives a web server: ``web_server_2`` is ``web2.local``."""
    match = _WEB_SERVER_NODE.fullmatch(host)
    if match is None:
        raise ValueError(f"{host!r} is not a campus_lan web server")
    return f"web{match.group(1)}.local"


@dataclass(frozen=True)
class CampusRouterQueries:
    """Router commands and readers for one device profile."""

    ospf_process: str
    ospf_running: Callable[[str], bool]
    ospf_neighbors: str
    ospf_full_count: Callable[[str], int]
    gateway_addresses: str
    dhcp_relay: str
    dhcp_relay_running: Callable[[str], bool]
    # First data interface of the core router (container interface name).
    core_interface: str = "eth0"


FRR_QUERIES = CampusRouterQueries(
    ospf_process="vtysh -c 'show ip ospf'",
    ospf_running=lambda output: "Routing Process" in output,
    ospf_neighbors="vtysh -c 'show ip ospf neighbor'",
    ospf_full_count=lambda output: sum(
        1 for line in output.splitlines() if "Full" in line
    ),
    gateway_addresses="ip -4 -o addr show dev br0",
    dhcp_relay="pgrep -a dhcrelay",
    dhcp_relay_running=lambda output: "dhcrelay" in output,
)


def _verify(
    runtime: LabRuntime,
    scenario_name: str,
    queries: CampusRouterQueries,
    *,
    full: bool,
) -> dict:
    # Resolve the DHCP peer from this batch before constructing its ping.
    address = "ip -4 -o addr show dev eth0"
    state = {
        "host": VerifyCommand(PROBE_HOST, address, 10),
        "peer": VerifyCommand(PEER_HOST, address, 10),
        "default": VerifyCommand(PROBE_HOST, "ip route show default", 10),
        "process": VerifyCommand(CORE_ROUTER, queries.ospf_process, 15),
        "neighbors": VerifyCommand(CORE_ROUTER, queries.ospf_neighbors, 15),
        "link": VerifyCommand(
            CORE_ROUTER, f"cat /sys/class/net/{queries.core_interface}/operstate", 10
        ),
        "gateway": VerifyCommand(DIST_ROUTER_DHCP, queries.gateway_addresses, 10),
        # systemctl.py reports notify/simple units inactive. Check the process.
        # Failures act on these daemons right after startup.
        "dhcp": VerifyCommand("dhcp_server", "pgrep -x dhcpd", 10),
        "web": VerifyCommand(WEB_SERVER, "pgrep -f '[w]eb_server.py'", 10),
        "nginx": VerifyCommand(LOAD_BALANCER, "pgrep -x nginx", 10),
    }
    if full:
        state.update(
            named=VerifyCommand(DNS_SERVER, "pgrep -x named", 10),
            relay=VerifyCommand(DIST_ROUTER_DHCP, queries.dhcp_relay, 10),
        )
    collected = collect_verify_commands(runtime, list(state.values()))
    output = {key: collected.exec(cmd.node, cmd.command) for key, cmd in state.items()}
    peer_ip = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", output["peer"])
    probes = {"ping_gateway": VerifyCommand(PROBE_HOST, ping_command(HOST_GATEWAY), 10)}
    if peer_ip:
        probes["ping_peer"] = VerifyCommand(PROBE_HOST, ping_command(peer_ip[1]), 10)
    if full:
        probes.update(
            ping_dns=VerifyCommand(PROBE_HOST, ping_command(DNS_SERVER_IP), 10),
            http_web=VerifyCommand(PROBE_HOST, http_command(WEB0_URL), 15),
            http_lb=VerifyCommand(PROBE_HOST, http_command(WEB99_URL), 15),
            http_peer=VerifyCommand(PEER_HOST, http_command(WEB3_URL), 15),
            dns_web=VerifyCommand(PROBE_HOST, "getent hosts web0.local", 10),
            dns_lb=VerifyCommand(PROBE_HOST, "getent hosts web99.local", 10),
        )
    collected = collected.merged(
        collect_verify_commands(runtime, list(probes.values()), nodes=collected.nodes)
    )
    output.update(
        {key: collected.exec(cmd.node, cmd.command) for key, cmd in probes.items()}
    )

    ready = "inet " in output["host"]
    checks = {
        "ospf_process": queries.ospf_running(output["process"]),
        "ospf_neighbors": queries.ospf_full_count(output["neighbors"])
        >= MIN_OSPF_NEIGHBORS,
        "core_link_up": output["link"].strip() == "up",
        "dist_gateway_configured": HOST_GATEWAY in output["gateway"],
        "host_ipv4": ready,
        "host_default_route": ready and f"via {HOST_GATEWAY}" in output["default"],
        "gateway_reachable": ready and "1 received" in output["ping_gateway"],
        "peer_host_reachable": ready and "1 received" in output.get("ping_peer", ""),
        "dhcp_server_active": bool(output["dhcp"].strip()),
        "web_service_active": bool(output["web"].strip()),
        "load_balancer_nginx": bool(output["nginx"].strip()),
    }
    if full:
        checks.update(
            dns_server_reachable=ready and "1 received" in output["ping_dns"],
            dns_service_active=bool(output["named"].strip()),
            dns_resolution_web0=ready
            and "web0.local" in output["dns_web"]
            and WEB0_IP in output["dns_web"],
            web_http_web0=ready and output["http_web"].strip() == "200",
            cross_pod_web_http="inet " in output["peer"]
            and output["http_peer"].strip() == "200",
            host_dhcp_ip=bool(DHCP_HOST_RANGE.search(output["host"])),
            dhcp_relay_active=queries.dhcp_relay_running(output["relay"]),
            dns_resolution_web99="web99.local" in output["dns_lb"],
            load_balancer_http=output["http_lb"].strip() == "200",
        )
    return collected.finish(
        build_lab_verify_result(
            scenario_name=scenario_name,
            verified=all(checks.values()),
            checks=checks,
            details={
                "probe_host": PROBE_HOST,
                "peer_host": PEER_HOST,
                "core_router": CORE_ROUTER,
                "dist_router": DIST_ROUTER_DHCP,
            },
        )
    )


def verify_campus_lan_lab_startup(
    runtime: LabRuntime,
    *,
    scenario_name: str,
    queries: CampusRouterQueries = FRR_QUERIES,
) -> dict:
    """Check core OSPF, the probe-host to peer-host path, and the service daemons."""
    return _verify(runtime, scenario_name, queries, full=False)


def verify_campus_lan_lab(
    runtime: LabRuntime,
    *,
    scenario_name: str,
    queries: CampusRouterQueries = FRR_QUERIES,
) -> dict:
    """Include DHCP, DNS, web and load-balanced service checks."""
    return _verify(runtime, scenario_name, queries, full=True)
