"""Router-platform specification types."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class Backend(StrEnum):
    """Supported NIKA lab execution backends."""

    KATHARA = "kathara"
    CONTAINERLAB = "containerlab"


class DeviceProfile(StrEnum):
    """Supported NIKA router platform profiles."""

    FRR = "frr"
    NOKIA_SRLINUX = "nokia_srlinux"
    SONIC = "sonic"
    IOSXR = "iosxr"
    ROUTEROS = "routeros"


DEFAULT_BACKEND: Backend = Backend.KATHARA


@dataclass(frozen=True)
class TelemetryPlatformMeta:
    """Platform-specific telemetry metadata consumed by ``nika.telemetry``."""

    # Containerlab node ``kind`` values identifying this platform.
    containerlab_kinds: frozenset[str] = frozenset()
    # Whether Kathara telemetry needs a post-conversion management interface bridge.
    kathara_bridged_mgmt: bool = False


@dataclass(frozen=True)
class RouterPlatform:
    """Unified declaration for one supported NIKA router platform.

    Consolidates backend pairing, image/sizing metadata, MCP server and CLI
    tool identity, packet-capture interface mapping, baseline config alignment,
    validation projection capabilities, and ``RouterFaultOps`` factory.
    """

    profile: DeviceProfile
    display_name: str
    backend: Backend
    is_default_for_backend: bool = False
    # True for non-default vendor platforms whose failure eligibility is gated
    # by ``Failure.native_router_operations`` (IOS XR, RouterOS, SONiC).
    native_provider: bool = False
    # True for Kathara per-node native conversion platforms (IOS XR, RouterOS)
    # that scenarios opt into via ``NetEnvSpec.device_profiles``.
    native_kathara: bool = False
    # True when labs using this router platform require heavy/exclusive scheduling.
    heavy_resource: bool = False
    # Default container image tag (``None`` when resolved via ``nika_image``).
    image: str | None = None
    # Per-router VM sizing figures used by Firecracker and native admission control.
    router_memory_mib: int | None = None
    router_cpu_millis: int | None = None
    # Per-interface egress cap imposed by the vendor image, when any.
    interface_rate_kbps: int | None = None
    # Minimum readiness verification timeout (seconds) for native-converted labs.
    verify_max_wait_sec: int | None = None
    # Node capability tags and scenario keywords that identify this platform.
    capability_aliases: frozenset[str] = frozenset()
    # Frozen agent-facing MCP server name, CLI tool name, and target node arg.
    mcp_server: str | None = None
    cli_tool: str | None = None
    cli_tool_arg: str | None = None
    # True when ``exec_shell`` reaches a wrapper container rather than the router OS.
    native_cli_only: bool = False
    # Deterministic route-inspection command used by the mock agent.
    mock_route_command: str | None = None
    # Validation / synthesis metadata.
    routing_models: frozenset[str] = frozenset()
    batfish_supported: bool = True
    netlab_supported: bool = True
    telemetry: TelemetryPlatformMeta = TelemetryPlatformMeta()
    # Runtime hooks:
    # (runtime, node) -> RouterFaultOps
    fault_ops_factory: Callable[[Any, str], Any] | None = None
    # (net_env, node, interface) -> Linux capture interface name (or None to keep input)
    capture_interface: Callable[[Any, str, str], str | None] | None = None
    # (runtime, nodes, timestamp) -> None; saves and aligns baseline config timestamps
    align_saved_configs: Callable[[Any, Sequence[str], float], None] | None = None
    # (runtime, node) -> None; saves running config during baseline sealing
    save_baseline_config: Callable[[Any, str], None] | None = None

    @property
    def router_memory_bytes(self) -> int:
        """Memory one router reserves in native lab admission estimates (bytes)."""
        return (self.router_memory_mib or 1024) * 1024**2
