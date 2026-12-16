"""Vendor dispatch for failure operations on native routers.

Failure classes stay vendor-neutral: they ask :func:`router_fault_ops` for the
target node's provider. Nodes without a router platform provider (FRR, SR
Linux, Linux) get ``None`` and keep the failure's default implementation. A
Kathara native profile supplies its provider through
``NativeRouterPlatform.fault_ops``, and a Containerlab router platform through
``FAULT_OPS`` in its module; any operation a provider does not implement
raises ``RuntimeCapabilityError``.
"""

from __future__ import annotations

from functools import cache
from importlib import import_module

from nika.failures.support.router_ops_facets import (
    BgpFaultOps,
    InterfaceFaultOps,
    IsisFaultOps,
    NatTunnelVrfFaultOps,
    OspfFaultOps,
    OspfNeighbor,
    RouterFaultOpsBase,
    SourceNat,
    TunnelPeer,
)
from nika.runtime.base import LabRuntime, RuntimeCapabilityError

__all__ = [
    "BgpFaultOps",
    "InterfaceFaultOps",
    "IsisFaultOps",
    "NatTunnelVrfFaultOps",
    "OspfFaultOps",
    "OspfNeighbor",
    "RouterFaultOps",
    "RouterFaultOpsBase",
    "SourceNat",
    "TARGET_PARAM_KEYS",
    "TunnelPeer",
    "failure_supports_profile",
    "native_fault_ops",
    "native_router_profile",
    "profile_fault_operations",
    "profile_routes_with_frr",
    "router_fault_ops",
    "router_platform_has_provider",
    "srl_api",
    "target_nodes",
    "unsupported_native_targets",
]


class RouterFaultOps(
    BgpFaultOps,
    OspfFaultOps,
    IsisFaultOps,
    InterfaceFaultOps,
    NatTunnelVrfFaultOps,
):
    """Failure operations on one native router. Vendors override what they support."""

    def supports(self, operation: str) -> bool:
        """Return whether this provider implements ``operation``."""
        return getattr(type(self), operation) is not getattr(RouterFaultOps, operation)


# Containerlab router platforms whose module exposes a ``FAULT_OPS`` provider.
_CONTAINERLAB_PLATFORMS = {"sonic": "nika.net_env.utils.sonic.fault_ops"}


@cache
def _router_platforms() -> frozenset[str]:
    from nika.net_env.native_routers import native_profiles

    return native_profiles() | frozenset(_CONTAINERLAB_PLATFORMS)


def router_platform_has_provider(device_profile: str | None) -> bool:
    """Whether ``device_profile``'s routers dispatch failures to a provider.

    FRR and SR Linux routers do not: failures implement them directly.
    """
    return device_profile in _router_platforms()


def _fault_ops_factory(profile: str):
    if profile in _CONTAINERLAB_PLATFORMS:
        return import_module(_CONTAINERLAB_PLATFORMS[profile]).FAULT_OPS
    from nika.net_env.native_routers import native_platform

    return native_platform(profile).fault_ops


def native_router_profile(net_env, node: str) -> str | None:
    """Return the native router profile ``node`` declares, or ``None``.

    The profile comes from the node capabilities the environment declares;
    FRR, SR Linux and Linux nodes have none.
    """
    identities = getattr(net_env, "machine_identities", None) or {}
    identity = identities.get(node)
    profiles = sorted(
        set(identity.capabilities if identity else ()) & _router_platforms()
    )
    if len(profiles) > 1:
        raise RuntimeCapabilityError(
            f"Node {node!r} declares several native router profiles: {profiles}."
        )
    return profiles[0] if profiles else None


def srl_api(runtime: LabRuntime):
    """Require the SR Linux adapter before issuing router commands."""
    from nika.service.containerlab.adapters import LabRuntimeContainerlabAPI

    api = runtime.lab_api
    if not isinstance(api, LabRuntimeContainerlabAPI):
        raise RuntimeCapabilityError(
            "SR Linux operations require a Containerlab adapter."
        )
    return api


def _provider(factory, runtime, node: str) -> RouterFaultOps:
    provider = factory(runtime, node)
    if not isinstance(provider, RouterFaultOps):
        raise RuntimeCapabilityError(
            f"Invalid router fault provider: {type(provider).__name__}"
        )
    return provider


def router_fault_ops(failure, node: str) -> RouterFaultOps | None:
    """Return the failure-operations provider for ``node``'s native profile.

    Returns ``None`` for nodes without a native router profile.
    """
    profile = native_router_profile(failure.net_env, node)
    if profile is None:
        return None
    factory = _fault_ops_factory(profile)
    if factory is None:
        raise RuntimeCapabilityError(
            f"No failure operations are implemented for {profile} router {node!r}."
        )
    return _provider(factory, failure.runtime, node)


_OPERATIONS = frozenset(
    name
    for cls in RouterFaultOps.__mro__
    if issubclass(cls, RouterFaultOpsBase)
    for name, value in vars(cls).items()
    if callable(value) and not name.startswith("_") and name != "supports"
)


# The installed provider classes define capabilities for the process lifetime.
# Cache immutable operation names, never a provider bound to a running node.
@cache
def profile_fault_operations(profile: str) -> frozenset[str]:
    """Return the operations ``profile``'s provider implements.

    An operation is implemented when the provider overrides it; the base
    class only raises ``RuntimeCapabilityError``.
    """
    factory = _fault_ops_factory(profile)
    if factory is None:
        return frozenset()
    # Providers only bind their runtime and node, so a detached instance
    # answers ``supports`` without touching a lab.
    provider = _provider(factory, None, "")
    return frozenset(name for name in _OPERATIONS if provider.supports(name))


def profile_routes_with_frr(profile: str | None) -> bool:
    """Whether ``profile``'s routers run FRR behind their provider (SONiC)."""
    return router_platform_has_provider(profile) and (
        "frr_shell" in profile_fault_operations(profile)
    )


def failure_supports_profile(failure_cls, profile: str) -> bool:
    """Whether a failure can target a router running native ``profile``.

    ``failure_cls.native_router_operations`` lists the operations its native
    path needs; ``None`` means it has none, so it only targets FRR/Linux nodes.
    """
    needed = getattr(failure_cls, "native_router_operations", None)
    return needed is not None and needed <= profile_fault_operations(profile)


# Failure parameters that name a node the failure acts on or reads.
TARGET_PARAM_KEYS = (
    "host_name",
    "host_name_2",
    "attacker_device",
    "control_node",
    "node_name",
    "symptom_host",
    "forwarding_device",
)


def target_nodes(params) -> list[str]:
    """Nodes named by a failure's parameters (a model or a mapping)."""
    if params is None:
        return []
    data = params.model_dump() if hasattr(params, "model_dump") else params
    if not isinstance(data, dict):
        return []
    return [str(data[key]) for key in TARGET_PARAM_KEYS if data.get(key)]


def unsupported_native_targets(failure_cls, net_env, nodes) -> dict[str, str]:
    """Map each of ``nodes`` whose native profile cannot run the failure to it."""
    unsupported: dict[str, str] = {}
    for node in nodes:
        profile = native_router_profile(net_env, node)
        if profile is not None and not failure_cls.runs_on_device_profile(profile):
            unsupported[node] = profile
    return unsupported


def native_fault_ops(
    failure, node: str, operation: str, *, frr_fallback: bool = False
) -> RouterFaultOps | None:
    """Return ``node``'s provider, checked to implement ``operation``.

    Returns ``None`` for nodes without a native router profile, which keep the
    failure's default implementation. A native router never falls back to that
    implementation unless ``frr_fallback`` permits its declared FRR shell path.
    Otherwise, if its provider lacks ``operation``, this raises
    ``RuntimeCapabilityError`` before the failure changes anything.
    """
    ops = router_fault_ops(failure, node)
    if ops is not None and not ops.supports(operation):
        if frr_fallback and ops.supports("frr_shell"):
            return None
        raise RuntimeCapabilityError(
            f"{operation} is not supported on {ops.profile} router {node!r}."
        )
    return ops
