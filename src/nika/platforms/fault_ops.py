"""Router fault-operations dispatch across all 5 router platforms.

Every router platform (FRR, Nokia SR Linux, SONiC, IOS XR, RouterOS) registers
its :class:`RouterFaultOps` provider in :mod:`nika.platforms.registry`:

* Native vendor providers (``IosxrFaultOps``, ``RouterOsFaultOps``,
  ``SonicFaultOps``) implement their full supported fault-operation sets and
  are resolved via :func:`router_fault_ops` / :func:`native_fault_ops` (which
  return ``None`` for FRR, SR Linux, and plain Linux nodes).
* :func:`platform_fault_ops` resolves any node's provider across all five
  platforms, including ``FrrFaultOps`` and ``SrLinuxFaultOps``, for the BGP,
  OSPF, and IS-IS operations migrated onto the unified facet interface.
* Remaining legacy FRR and SR Linux failure paths (for example CPM/iptables
  ACL filters, OSPF area/timer/neighbor config edits, BGP multihop/hijack/policy
  rewrites, and host/kernel faults) still issue direct ``vtysh`` /
  ``srl_configure`` / container commands inside their failure modules until
  migrated.
"""

from __future__ import annotations

from functools import cache
from typing import Any

from nika.platforms.fault_ops_facets import (
    BgpFaultOps,
    InterfaceFaultOps,
    IsisFaultOps,
    NatTunnelVrfFaultOps,
    OspfFaultOps,
    OspfNeighbor,
    RouterFaultOps,
    RouterFaultOpsBase,
    SourceNat,
    TunnelPeer,
)
from nika.platforms.registry import (
    get_platform,
    native_provider_profiles,
    node_platform,
)
from nika.utils.errors import RuntimeCapabilityError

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
    "platform_fault_ops",
    "profile_fault_operations",
    "profile_routes_with_frr",
    "router_fault_ops",
    "router_platform_has_provider",
    "target_nodes",
    "unsupported_native_targets",
]


def router_platform_has_provider(device_profile: str | None) -> bool:
    """Whether ``device_profile``'s routers dispatch failures via a native provider.

    True for non-default vendor platforms (IOS XR, RouterOS, SONiC). FRR and
    SR Linux are backend defaults whose eligibility is declared via
    ``supported_backends``.
    """
    platform = get_platform(device_profile)
    return bool(platform is not None and platform.native_provider)


def _fault_ops_factory(profile: str):
    platform = get_platform(profile)
    if platform is None:
        raise ValueError(f"No router platform for device_profile={profile!r}")
    return platform.fault_ops_factory


def native_router_profile(net_env: Any, node: str) -> str | None:
    """Return the native vendor router profile ``node`` declares, or ``None``.

    The profile comes from the node capabilities the environment declares;
    FRR, SR Linux, and Linux nodes return ``None``.
    """
    identities = getattr(net_env, "machine_identities", None) or {}
    identity = identities.get(node)
    profiles = sorted(
        set(identity.capabilities if identity else ()) & native_provider_profiles()
    )
    if len(profiles) > 1:
        raise RuntimeCapabilityError(
            f"Node {node!r} declares several native router profiles: {profiles}."
        )
    return profiles[0] if profiles else None


def _provider(factory: Any, runtime: Any, node: str) -> RouterFaultOps:
    provider = factory(runtime, node)
    if not isinstance(provider, RouterFaultOps):
        raise RuntimeCapabilityError(
            f"Invalid router fault provider: {type(provider).__name__}"
        )
    return provider


def platform_fault_ops(
    failure: Any,
    node: str,
    operation: str | None = None,
    *,
    frr_fallback: bool = False,
) -> RouterFaultOps:
    """Return the :class:`RouterFaultOps` provider for ``node`` across all 5 platforms.

    Resolves IOS XR, RouterOS, SONiC, SR Linux, and FRR uniformly. When
    ``operation`` is provided and the resolved provider does not implement it,
    raises ``RuntimeCapabilityError`` (or falls back to ``FrrFaultOps`` when
    ``frr_fallback=True`` and the provider supports ``frr_shell``).
    """
    platform = node_platform(getattr(failure, "net_env", None), node)
    factory = platform.fault_ops_factory
    if factory is None:
        raise RuntimeCapabilityError(
            f"No failure operations are implemented for {platform.profile} router {node!r}."
        )
    ops = _provider(factory, failure.runtime, node)
    if operation is not None and not ops.supports(operation):
        if frr_fallback and ops.supports("frr_shell"):
            frr_factory = _fault_ops_factory("frr")
            return _provider(frr_factory, failure.runtime, node)
        raise RuntimeCapabilityError(
            f"{operation} is not supported on {ops.profile} router {node!r}."
        )
    return ops


def router_fault_ops(failure: Any, node: str) -> RouterFaultOps | None:
    """Return the failure-operations provider for ``node``'s native vendor profile.

    Returns ``None`` for FRR, SR Linux, and Linux nodes.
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
    provider = _provider(factory, None, "")
    return frozenset(name for name in _OPERATIONS if provider.supports(name))


def profile_routes_with_frr(profile: str | None) -> bool:
    """Whether ``profile``'s routers run FRR behind a native vendor provider (SONiC)."""
    return router_platform_has_provider(profile) and (
        "frr_shell" in profile_fault_operations(profile)
    )


def failure_supports_profile(failure_cls: Any, profile: str) -> bool:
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


def target_nodes(params: Any) -> list[str]:
    """Nodes named by a failure's parameters (a model or a mapping)."""
    if params is None:
        return []
    data = params.model_dump() if hasattr(params, "model_dump") else params
    if not isinstance(data, dict):
        return []
    return [str(data[key]) for key in TARGET_PARAM_KEYS if data.get(key)]


def unsupported_native_targets(
    failure_cls: Any, net_env: Any, nodes: Any
) -> dict[str, str]:
    """Map each of ``nodes`` whose native profile cannot run the failure to it."""
    unsupported: dict[str, str] = {}
    for node in nodes:
        profile = native_router_profile(net_env, node)
        if profile is not None and not failure_cls.runs_on_device_profile(profile):
            unsupported[node] = profile
    return unsupported


def native_fault_ops(
    failure: Any, node: str, operation: str, *, frr_fallback: bool = False
) -> RouterFaultOps | None:
    """Return ``node``'s native vendor provider, checked to implement ``operation``.

    Returns ``None`` for nodes without a native vendor profile (FRR, SR Linux,
    Linux), which keep the failure's default implementation. A native router
    never falls back to that implementation unless ``frr_fallback`` permits its
    declared FRR shell path. Otherwise, if its provider lacks ``operation``,
    this raises ``RuntimeCapabilityError`` before the failure changes anything.
    """
    ops = router_fault_ops(failure, node)
    if ops is not None and not ops.supports(operation):
        if frr_fallback and ops.supports("frr_shell"):
            return None
        raise RuntimeCapabilityError(
            f"{operation} is not supported on {ops.profile} router {node!r}."
        )
    return ops
