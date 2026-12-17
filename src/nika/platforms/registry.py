"""Unified registry of NIKA router platforms (all 5 supported profiles)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from nika.platforms.frr.common import frr_rewrite_saved_configs, frr_save_config
from nika.platforms.iosxr.common import (
    IMAGE as IOSXR_IMAGE,
)
from nika.platforms.iosxr.common import (
    ROUTER_CPU_MILLIS as IOSXR_CPU_MILLIS,
)
from nika.platforms.iosxr.common import (
    ROUTER_MEMORY_MIB as IOSXR_MEMORY_MIB,
)
from nika.platforms.iosxr.common import iosxr_capture_interface
from nika.platforms.routeros.common import (
    IMAGE as ROUTEROS_IMAGE,
)
from nika.platforms.routeros.common import (
    INTERFACE_RATE_KBPS as ROUTEROS_RATE_KBPS,
)
from nika.platforms.routeros.common import (
    ROUTER_CPU_MILLIS as ROUTEROS_CPU_MILLIS,
)
from nika.platforms.routeros.common import (
    ROUTER_MEMORY_MIB as ROUTEROS_MEMORY_MIB,
)
from nika.platforms.routeros.common import routeros_container_interface
from nika.platforms.sonic.common import (
    IMAGE as SONIC_IMAGE,
)
from nika.platforms.sonic.common import (
    ROUTER_CPU_MILLIS as SONIC_CPU_MILLIS,
)
from nika.platforms.sonic.common import (
    ROUTER_MEMORY_MIB as SONIC_MEMORY_MIB,
)
from nika.platforms.sonic.common import (
    SONIC_KINDS,
    sonic_capture_interface,
)
from nika.platforms.spec import (
    DEFAULT_BACKEND as DEFAULT_BACKEND,
)
from nika.platforms.spec import (
    Backend,
    DeviceProfile,
    RouterPlatform,
    TelemetryPlatformMeta,
)
from nika.platforms.srlinux.common import (
    ROUTER_CPU_MILLIS as SRL_CPU_MILLIS,
)
from nika.platforms.srlinux.common import (
    ROUTER_MEMORY_MIB as SRL_MEMORY_MIB,
)
from nika.platforms.srlinux.common import (
    SRL_IMAGE,
    SRL_KINDS,
    srl_align_saved_configs,
    srl_linux_intf,
)


def _frr_fault_ops(runtime: Any, node: str):
    from nika.platforms.frr.fault_ops import FrrFaultOps

    return FrrFaultOps(runtime, node)


def _srlinux_fault_ops(runtime: Any, node: str):
    from nika.platforms.srlinux.fault_ops import SrLinuxFaultOps

    return SrLinuxFaultOps(runtime, node)


def _sonic_fault_ops(runtime: Any, node: str):
    from nika.platforms.sonic.fault_ops import SonicFaultOps

    return SonicFaultOps(runtime, node)


def _iosxr_fault_ops(runtime: Any, node: str):
    from nika.platforms.iosxr.fault_ops import IosxrFaultOps

    return IosxrFaultOps(runtime, node)


def _routeros_fault_ops(runtime: Any, node: str):
    from nika.platforms.routeros.fault_ops import RouterOsFaultOps

    return RouterOsFaultOps(runtime, node)


def _srl_capture_interface(_net_env: object, _device: str, interface: str) -> str:
    return srl_linux_intf(interface)


ROUTER_PLATFORMS: dict[DeviceProfile, RouterPlatform] = {
    DeviceProfile.FRR: RouterPlatform(
        profile=DeviceProfile.FRR,
        display_name="FRRRouting",
        backend=Backend.KATHARA,
        is_default_for_backend=True,
        native_provider=False,
        native_kathara=False,
        heavy_resource=False,
        image=None,
        router_memory_mib=None,
        router_cpu_millis=None,
        interface_rate_kbps=None,
        capability_aliases=frozenset({"frr"}),
        mcp_server="kathara_frr_mcp_server",
        cli_tool="exec_shell",
        cli_tool_arg="host_name",
        native_cli_only=False,
        mock_route_command="vtysh -c 'show ip route'",
        routing_models=frozenset({"frr", "frr-isis", "frr-overlay"}),
        batfish_supported=True,
        netlab_supported=True,
        fault_ops_factory=_frr_fault_ops,
        align_saved_configs=frr_rewrite_saved_configs,
        save_baseline_config=frr_save_config,
    ),
    DeviceProfile.NOKIA_SRLINUX: RouterPlatform(
        profile=DeviceProfile.NOKIA_SRLINUX,
        display_name="Nokia SR Linux",
        backend=Backend.CONTAINERLAB,
        is_default_for_backend=True,
        native_provider=False,
        native_kathara=False,
        heavy_resource=False,
        image=SRL_IMAGE,
        router_memory_mib=SRL_MEMORY_MIB,
        router_cpu_millis=SRL_CPU_MILLIS,
        interface_rate_kbps=None,
        capability_aliases=frozenset({"nokia_srlinux", "srlinux", "srl"}),
        mcp_server="containerlab_srl_mcp_server",
        cli_tool="srl_exec_cli",
        cli_tool_arg="device_name",
        native_cli_only=False,
        mock_route_command="show network-instance default route-table ipv4-unicast summary",
        routing_models=frozenset({"srl-bgp", "srl-isp"}),
        batfish_supported=False,
        netlab_supported=True,
        telemetry=TelemetryPlatformMeta(
            containerlab_kinds=SRL_KINDS,
        ),
        fault_ops_factory=_srlinux_fault_ops,
        capture_interface=_srl_capture_interface,
        align_saved_configs=srl_align_saved_configs,
    ),
    DeviceProfile.SONIC: RouterPlatform(
        profile=DeviceProfile.SONIC,
        display_name="SONiC",
        backend=Backend.CONTAINERLAB,
        is_default_for_backend=False,
        native_provider=True,
        native_kathara=False,
        heavy_resource=False,
        image=SONIC_IMAGE,
        router_memory_mib=SONIC_MEMORY_MIB,
        router_cpu_millis=SONIC_CPU_MILLIS,
        interface_rate_kbps=None,
        capability_aliases=frozenset({"sonic"}),
        mcp_server="containerlab_sonic_mcp_server",
        cli_tool="sonic_exec_cli",
        cli_tool_arg="device_name",
        native_cli_only=False,
        mock_route_command="show ip route",
        routing_models=frozenset({"sonic"}),
        batfish_supported=True,
        netlab_supported=False,
        telemetry=TelemetryPlatformMeta(
            containerlab_kinds=SONIC_KINDS,
        ),
        fault_ops_factory=_sonic_fault_ops,
        capture_interface=sonic_capture_interface,
    ),
    DeviceProfile.IOSXR: RouterPlatform(
        profile=DeviceProfile.IOSXR,
        display_name="IOS-XR",
        backend=Backend.KATHARA,
        is_default_for_backend=False,
        native_provider=True,
        native_kathara=True,
        heavy_resource=True,
        image=IOSXR_IMAGE,
        router_memory_mib=IOSXR_MEMORY_MIB,
        router_cpu_millis=IOSXR_CPU_MILLIS,
        interface_rate_kbps=None,
        verify_max_wait_sec=900,
        capability_aliases=frozenset({"iosxr", "xrd"}),
        mcp_server="kathara_iosxr_mcp_server",
        cli_tool="iosxr_exec",
        cli_tool_arg="router_name",
        native_cli_only=True,
        mock_route_command="show route",
        routing_models=frozenset({"iosxr-bgp", "iosxr-isp"}),
        batfish_supported=True,
        netlab_supported=True,
        fault_ops_factory=_iosxr_fault_ops,
        capture_interface=iosxr_capture_interface,
    ),
    DeviceProfile.ROUTEROS: RouterPlatform(
        profile=DeviceProfile.ROUTEROS,
        display_name="MikroTik RouterOS",
        backend=Backend.KATHARA,
        is_default_for_backend=False,
        native_provider=True,
        native_kathara=True,
        heavy_resource=True,
        image=ROUTEROS_IMAGE,
        router_memory_mib=ROUTEROS_MEMORY_MIB,
        router_cpu_millis=ROUTEROS_CPU_MILLIS,
        interface_rate_kbps=ROUTEROS_RATE_KBPS,
        verify_max_wait_sec=600,
        capability_aliases=frozenset({"routeros", "mikrotik"}),
        mcp_server="kathara_routeros_mcp_server",
        cli_tool="routeros_exec",
        cli_tool_arg="router_name",
        native_cli_only=True,
        mock_route_command="/ip route print",
        routing_models=frozenset({"routeros-bgp", "routeros-isp"}),
        batfish_supported=False,
        netlab_supported=True,
        telemetry=TelemetryPlatformMeta(
            kathara_bridged_mgmt=True,
        ),
        fault_ops_factory=_routeros_fault_ops,
        capture_interface=routeros_container_interface,
    ),
}

SUPPORTED_DEVICE_PROFILES: tuple[DeviceProfile, ...] = tuple(ROUTER_PLATFORMS)
SUPPORTED_BACKEND_PROFILE_PAIRS: frozenset[tuple[Backend, DeviceProfile]] = frozenset(
    (platform.backend, platform.profile) for platform in ROUTER_PLATFORMS.values()
)


def all_platforms() -> tuple[RouterPlatform, ...]:
    """Return every registered router platform in canonical profile order."""
    return tuple(ROUTER_PLATFORMS.values())


def get_platform(profile: DeviceProfile | str | None) -> RouterPlatform | None:
    """Return the :class:`RouterPlatform` for ``profile``, or ``None`` if unknown."""
    if not profile:
        return None
    key = str(profile).strip().lower()
    try:
        return ROUTER_PLATFORMS.get(DeviceProfile(key))
    except ValueError:
        return None


def require_platform(profile: DeviceProfile | str) -> RouterPlatform:
    """Return the :class:`RouterPlatform` for ``profile`` or raise ``ValueError``."""
    platform = get_platform(profile)
    if platform is None:
        raise ValueError(
            f"Unsupported device_profile {profile!r}; "
            f"expected one of {SUPPORTED_DEVICE_PROFILES}."
        )
    return platform


def normalize_device_profile(raw: str | DeviceProfile | None) -> DeviceProfile:
    if raw is None:
        raise ValueError(
            f"device_profile is required; expected one of {SUPPORTED_DEVICE_PROFILES}."
        )
    return require_platform(str(raw)).profile


def default_device_profile(backend: Backend | str) -> DeviceProfile:
    for platform in ROUTER_PLATFORMS.values():
        if platform.backend == backend and platform.is_default_for_backend:
            return platform.profile
    raise ValueError(f"No default device_profile for backend {backend!r}.")


def validate_backend_profile(
    backend: Backend | str, device_profile: DeviceProfile | str
) -> None:
    pair = (str(backend), str(device_profile))
    if pair not in SUPPORTED_BACKEND_PROFILE_PAIRS:
        allowed = ", ".join(
            f"{b}+{p}" for b, p in sorted(SUPPORTED_BACKEND_PROFILE_PAIRS)
        )
        raise ValueError(
            f"Unsupported pairing backend={backend!r} "
            f"device_profile={device_profile!r}; allowed: {allowed}."
        )


def default_stack(backend: Backend | str) -> dict[str, str]:
    """Return the default (backend, device_profile) pair for ``backend``."""
    profile = default_device_profile(backend)
    validate_backend_profile(backend, profile)
    return {"backend": str(backend), "device_profile": str(profile)}


def platforms_for_backend(backend: Backend | str) -> tuple[RouterPlatform, ...]:
    """Return all router platforms that run on ``backend``."""
    return tuple(p for p in ROUTER_PLATFORMS.values() if p.backend == backend)


def native_provider_profiles() -> frozenset[str]:
    """Return non-default vendor profiles gated by ``native_router_operations``."""
    return frozenset(p.profile for p in ROUTER_PLATFORMS.values() if p.native_provider)


def native_kathara_profiles() -> frozenset[str]:
    """Return Kathara per-node native router conversion profiles."""
    return frozenset(p.profile for p in ROUTER_PLATFORMS.values() if p.native_kathara)


def heavy_resource_profiles() -> frozenset[str]:
    """Return router profiles that require heavy/exclusive scheduling."""
    return frozenset(p.profile for p in ROUTER_PLATFORMS.values() if p.heavy_resource)


def containerlab_router_servers() -> dict[str, str]:
    """Map each Containerlab router profile to its frozen MCP server name."""
    return {
        p.profile: p.mcp_server
        for p in ROUTER_PLATFORMS.values()
        if p.backend == "containerlab" and p.mcp_server is not None
    }


def native_cli_tools() -> dict[str, str]:
    """Map native-CLI-only router capabilities to their agent MCP CLI tool."""
    return {
        p.profile: p.cli_tool
        for p in ROUTER_PLATFORMS.values()
        if p.native_cli_only and p.cli_tool is not None
    }


def platform_for_mcp_server(server_name: str) -> RouterPlatform | None:
    """Return the router platform owning ``server_name``, if any."""
    for platform in ROUTER_PLATFORMS.values():
        if platform.mcp_server == server_name:
            return platform
    return None


def platform_for_containerlab_kind(kind: str) -> RouterPlatform | None:
    """Return the Containerlab router platform matching ``kind``, if any."""
    if not kind:
        return None
    for platform in ROUTER_PLATFORMS.values():
        if kind in platform.telemetry.containerlab_kinds:
            return platform
    if kind.endswith("srlinux"):
        return ROUTER_PLATFORMS[DeviceProfile.NOKIA_SRLINUX]
    return None


def platform_for_routing_model(routing_model: str | None) -> RouterPlatform | None:
    """Return the router platform declaring ``routing_model``, if any."""
    if not routing_model:
        return None
    for platform in ROUTER_PLATFORMS.values():
        if routing_model in platform.routing_models:
            return platform
    return None


def platform_for_capabilities(capabilities: Iterable[str]) -> RouterPlatform | None:
    """Identify the router platform implied by a node's declared capabilities.

    Checks non-default vendor platforms first (RouterOS, IOS XR, SR Linux, SONiC)
    before FRR so nodes that carry both ``linux``/``frr`` and a vendor tag resolve
    to the vendor platform.
    """
    caps = {str(c).lower() for c in capabilities}
    for profile in (
        DeviceProfile.ROUTEROS,
        DeviceProfile.IOSXR,
        DeviceProfile.NOKIA_SRLINUX,
        DeviceProfile.SONIC,
        DeviceProfile.FRR,
    ):
        platform = ROUTER_PLATFORMS[profile]
        if caps & platform.capability_aliases:
            return platform
    return None


def platform_label(capabilities: Iterable[str]) -> str:
    """Human-readable router platform label for agent-facing network briefs."""
    caps = {str(c).lower() for c in capabilities}
    for profile in (
        DeviceProfile.ROUTEROS,
        DeviceProfile.IOSXR,
        DeviceProfile.NOKIA_SRLINUX,
        DeviceProfile.SONIC,
    ):
        platform = ROUTER_PLATFORMS[profile]
        if caps & platform.capability_aliases:
            return platform.display_name
    if "frr" not in caps and "linux" in caps:
        return "Linux, static routes"
    return ROUTER_PLATFORMS[DeviceProfile.FRR].display_name


def node_platform(net_env: Any, node: str) -> RouterPlatform:
    """Resolve the :class:`RouterPlatform` for ``node`` in ``net_env``.

    Checks ``net_env.machine_identities[node].capabilities`` first, then
    ``net_env.native_routers`` / ``net_env.device_profile``, and finally
    defaults by backend (``nokia_srlinux`` for Containerlab, ``frr`` for Kathara).
    """
    identities = getattr(net_env, "machine_identities", None) or {}
    identity = identities.get(node)
    if identity is not None:
        platform = platform_for_capabilities(identity.capabilities)
        if platform is not None:
            return platform
    native_routers = getattr(net_env, "native_routers", None) or {}
    if node in native_routers:
        platform = get_platform(native_routers[node])
        if platform is not None:
            return platform
    backend = getattr(net_env, "backend", None) or DEFAULT_BACKEND
    if backend == Backend.CONTAINERLAB:
        env_profile = get_platform(getattr(net_env, "device_profile", None))
        if env_profile is not None and env_profile.backend == Backend.CONTAINERLAB:
            return env_profile
        return ROUTER_PLATFORMS[DeviceProfile.NOKIA_SRLINUX]
    return ROUTER_PLATFORMS[DeviceProfile.FRR]


def router_memory_mib(profile: str | None) -> int | None:
    """Per-router memory sizing figure in MiB for ``profile``, or ``None``."""
    platform = get_platform(profile)
    return platform.router_memory_mib if platform is not None else None


def router_cpu_millis(profile: str | None) -> int | None:
    """Per-router CPU sizing figure in millicores for ``profile``, or ``None``."""
    platform = get_platform(profile)
    return platform.router_cpu_millis if platform is not None else None


def platform_image(profile: str) -> str:
    """Container image tag deployed by ``profile``."""
    platform = require_platform(profile)
    if platform.image is None:
        raise ValueError(f"Router platform {profile!r} has no static vendor image.")
    return platform.image
