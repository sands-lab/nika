"""MCP server catalog grouped by backend and functional role."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from agent.runtime.contract import SUBMISSION_SERVER as SUBMISSION_SERVER
from nika.platforms import (
    Backend as Backend,
)
from nika.platforms import (
    containerlab_router_servers,
    default_device_profile,
    get_platform,
    platforms_for_backend,
    require_platform,
)
from nika.telemetry import NETFLOW, PINGMESH, PROMETHEUS, SYSLOG

Role = Literal[
    "host", "routing", "switch", "telemetry", "task", "kubernetes", "observability"
]

# Match complete declared tags, never deployment names.
ROUTING_KEYWORDS = frozenset({"bgp", "ebgp", "ospf", "rip", "frr", "routing", "rpki"})
# P4/BMv2 only — OVS SDN scenarios use kathara_sdn_mcp_server.
SWITCH_KEYWORDS = frozenset({"p4", "bmv2", "bloom", "mpls", "int", "counter"})
SDN_KEYWORDS = frozenset({"sdn", "ovs", "openflow", "onos"})
TELEMETRY_KEYWORDS = frozenset({"telemetry"})
KUBERNETES_KEYWORDS = frozenset({"kubernetes", "k3s", "k8s"})


@dataclass(frozen=True)
class MCPServerSpec:
    """One in-process MCP server exposed to troubleshooting agents.

    ``module`` is the Python module whose ``mcp`` attribute is the FastMCP app.
    """

    name: str
    backend: Backend | None
    role: Role
    module: str


MCP_SERVER_SPECS: dict[str, MCPServerSpec] = {
    # Common — any lab backend
    "kathara_base_mcp_server": MCPServerSpec(
        name="kathara_base_mcp_server",
        backend=None,
        role="host",
        module="nika.mcp.servers.common.host_server",
    ),
    "packet_capture_mcp_server": MCPServerSpec(
        name="packet_capture_mcp_server",
        backend=None,
        role="observability",
        module="nika.mcp.servers.common.packet_capture_server",
    ),
    "task_mcp_server": MCPServerSpec(
        name="task_mcp_server",
        backend=None,
        role="task",
        module="nika.mcp.servers.common.task_server",
    ),
    # Kathara — specialised device APIs
    "kathara_frr_mcp_server": MCPServerSpec(
        name="kathara_frr_mcp_server",
        backend=Backend.KATHARA,
        role="routing",
        module="nika.mcp.servers.kathara.frr_server",
    ),
    "kathara_iosxr_mcp_server": MCPServerSpec(
        name="kathara_iosxr_mcp_server",
        backend=Backend.KATHARA,
        role="routing",
        module="nika.mcp.servers.kathara.iosxr_server",
    ),
    "kathara_routeros_mcp_server": MCPServerSpec(
        name="kathara_routeros_mcp_server",
        backend=Backend.KATHARA,
        role="routing",
        module="nika.mcp.servers.kathara.routeros_server",
    ),
    "kathara_bmv2_mcp_server": MCPServerSpec(
        name="kathara_bmv2_mcp_server",
        backend=Backend.KATHARA,
        role="switch",
        module="nika.mcp.servers.kathara.bmv2_server",
    ),
    "kathara_sdn_mcp_server": MCPServerSpec(
        name="kathara_sdn_mcp_server",
        backend=Backend.KATHARA,
        role="switch",
        module="nika.mcp.servers.kathara.sdn_server",
    ),
    "kathara_telemetry_mcp_server": MCPServerSpec(
        name="kathara_telemetry_mcp_server",
        backend=Backend.KATHARA,
        role="telemetry",
        module="nika.mcp.servers.kathara.telemetry_server",
    ),
    "kathara_netflow_mcp_server": MCPServerSpec(
        name="kathara_netflow_mcp_server",
        backend=None,
        role="telemetry",
        module="nika.mcp.servers.kathara.netflow_server",
    ),
    "kathara_prometheus_mcp_server": MCPServerSpec(
        name="kathara_prometheus_mcp_server",
        backend=None,
        role="telemetry",
        module="nika.mcp.servers.kathara.prometheus_server",
    ),
    "kathara_syslog_mcp_server": MCPServerSpec(
        name="kathara_syslog_mcp_server",
        backend=None,
        role="telemetry",
        module="nika.mcp.servers.kathara.syslog_server",
    ),
    # Host-side Kubernetes MCP (session kubeconfig → published API port)
    "k8s_mcp_server": MCPServerSpec(
        name="k8s_mcp_server",
        backend=Backend.KATHARA,
        role="kubernetes",
        module="nika.mcp.k8s.server",
    ),
    # Containerlab — specialised device APIs
    "containerlab_srl_mcp_server": MCPServerSpec(
        name="containerlab_srl_mcp_server",
        backend=Backend.CONTAINERLAB,
        role="routing",
        module="nika.mcp.servers.containerlab.srl_server",
    ),
    "containerlab_sonic_mcp_server": MCPServerSpec(
        name="containerlab_sonic_mcp_server",
        backend=Backend.CONTAINERLAB,
        role="routing",
        module="nika.mcp.servers.containerlab.sonic_server",
    ),
}

# Vendor CLI server for each Containerlab router platform (``device_profile``).
CONTAINERLAB_ROUTER_SERVERS: dict[str, str] = containerlab_router_servers()

DIAGNOSIS_HOST_SERVER = "kathara_base_mcp_server"
DIAGNOSIS_PACKET_CAPTURE_SERVER = "packet_capture_mcp_server"
K8S_MCP_SERVER = "k8s_mcp_server"


def _scenario_capabilities(scenario_name: str) -> set[str]:
    from nika.net_env.net_env_pool import scenario_tags

    try:
        return {tag.lower() for tag in scenario_tags(scenario_name)}
    except ValueError:
        # Older sessions may reference a scenario outside this installation.
        return set()


def _k8s_mcp_enabled(k8s_access: str | None) -> bool:
    """Use the session access mode when available, otherwise the run config."""
    if k8s_access is not None:
        return k8s_access.strip().lower() != "kubectl_only"
    try:
        from nika.run_config.loader import get_run_config

        access = (get_run_config().nika.k8s.access or "auto").strip().lower()
    except Exception:  # noqa: BLE001 - config may be unavailable in sandbox
        access = "auto"
    return access != "kubectl_only"


def select_diagnosis_servers(
    scenario_name: str,
    *,
    backend: str | None = None,
    telemetry: Iterable[str] = (),
    device_profile: str | None = None,
    k8s_access: str | None = None,
) -> list[str]:
    """Return MCP server names needed for diagnosis on *scenario*.

    Scenario tags determine device tools. An explicit platform overrides
    platform tags. Kubernetes access defaults to the configured mode when omitted.

    ``telemetry`` lists the kinds the session was started with (see
    ``nika.telemetry.telemetry_for_session``). ``device_profile`` is the
    session's router platform; Containerlab routers are SR Linux unless it
    names another one, and each Containerlab platform gets its vendor CLI
    server from ``CONTAINERLAB_ROUTER_SERVERS``.
    """
    from nika.runtime.factory import resolve_backend

    backend = backend or resolve_backend({"scenario_name": scenario_name})
    device_profile = device_profile.strip().lower() if device_profile else None
    capabilities = _scenario_capabilities(scenario_name)
    servers = [
        DIAGNOSIS_HOST_SERVER,
        DIAGNOSIS_PACKET_CAPTURE_SERVER,
    ]

    if backend == "containerlab":
        if capabilities & (ROUTING_KEYWORDS | CONTAINERLAB_ROUTER_SERVERS.keys()):
            platform = device_profile or next(
                (
                    p.profile
                    for p in platforms_for_backend("containerlab")
                    if not p.is_default_for_backend
                    and (capabilities & p.capability_aliases)
                ),
                default_device_profile("containerlab"),
            )
            if router_server := CONTAINERLAB_ROUTER_SERVERS.get(platform):
                servers.append(router_server)
    else:
        platforms = {device_profile} if device_profile else capabilities
        matched_native = next(
            (
                p
                for p in platforms_for_backend("kathara")
                if p.native_kathara and (platforms & p.capability_aliases)
            ),
            None,
        )
        if matched_native is not None and matched_native.mcp_server is not None:
            servers.append(matched_native.mcp_server)
        elif "rpki" in capabilities:
            frr_server = (get_platform("frr") or require_platform("frr")).mcp_server
            if frr_server is not None:
                servers.append(frr_server)
        if capabilities & SWITCH_KEYWORDS:
            servers.append("kathara_bmv2_mcp_server")
        if capabilities & SDN_KEYWORDS:
            servers.append("kathara_sdn_mcp_server")
        if capabilities & TELEMETRY_KEYWORDS:
            servers.append("kathara_telemetry_mcp_server")
    telemetry = set(telemetry)
    if NETFLOW in telemetry:
        servers.append("kathara_netflow_mcp_server")
    if telemetry & {PROMETHEUS, NETFLOW, PINGMESH}:
        servers.append("kathara_prometheus_mcp_server")
    if SYSLOG in telemetry:
        servers.append("kathara_syslog_mcp_server")
    if (
        backend == "kathara"
        and capabilities & KUBERNETES_KEYWORDS
        and _k8s_mcp_enabled(k8s_access)
    ):
        servers.append(K8S_MCP_SERVER)

    return servers
