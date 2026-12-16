"""Per-node native router profiles for Kathara Ethernet environments.

An environment groups its routers into roles and declares which roles may run
each native profile. Selecting a profile with ``device_profile`` converts only
the routers in those roles; bridging gateways, tunnel edges, hosts and services
keep their FRR/Linux design, so topology, tasks and ground truth are unchanged.
Without a native profile the environment is built exactly as before.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib import import_module

from nika.net_env.contract import ValidationReport


@dataclass(frozen=True)
class NativeConversion:
    """Native configuration per converted router, plus Linux commands (such as
    egress shaping) that the native image cannot run itself."""

    configs: dict[str, str]
    netns_commands: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class NativeInterface:
    """A native router interface under its Kathara (Linux) name."""

    name: str
    address: str
    ospf_area: str | None = None
    # The platform's port name when it does not follow from ``name``.
    port: str | None = None


@dataclass(frozen=True)
class NativeRouterNode:
    device_name: str
    interfaces: tuple[NativeInterface, ...]
    loopback: str | None = None
    # (contract VRF, native routing table) where the platform names the
    # table that holds the design's routes differently.
    route_tables: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class NativeRouterPlan:
    """Concrete native routers, as the vendor runtime verifiers address them."""

    nodes: tuple[NativeRouterNode, ...]


@dataclass(frozen=True)
class NativeRouterValidation:
    """Vendor projection used by specification-driven validation."""

    # Linux interface name -> interface name in the Batfish snapshot (the
    # native name, or the Linux name when the design is analyzed as FRR).
    interface: Callable[[str], str]
    # (config, snapshot interfaces shut down) -> Batfish snapshot file content.
    # None when Batfish has no parser for the platform: static analysis then
    # reads the router's routing design rendered by netlab as FRR.
    batfish_config: Callable[[str, Sequence[str]], str] | None
    # (node, config) -> concrete interfaces for the runtime verifier.
    node: Callable[[str, str], NativeRouterNode]
    # (runtime, contract, plan) -> ValidationReport for native observations.
    verify_contract: Callable[..., ValidationReport]
    # Shell command that applies configuration lines (runtime negative controls).
    config_command: Callable[[Sequence[str]], str]
    route_inspection_command: str
    # Where a deployable native configuration is installed on the Kathara
    # machine, and the netlab device that generates it (if any).
    config_file: str | None = None
    netlab_device: str | None = None
    # (router design, bound (peer, direction) policies) -> native statements
    # NIKA appends to netlab output for capabilities netlab does not emit.
    netlab_retained: Callable[[object, set[tuple[str, str]]], str] | None = None
    # Capability and netlab limitation that the retained statements cover.
    netlab_retained_capability: tuple[str, str] | None = None


@dataclass(frozen=True)
class NativeRouterPlatform:
    """How a vendor module converts declared FRR routers and admits the lab."""

    convert: Callable[[object, Sequence[str]], NativeConversion]
    # Raises before any container is created (image, memory admission).
    check_deployable: Callable[[object], None]
    verify_max_wait_sec: int
    validation: NativeRouterValidation | None = None
    # (runtime, node) -> provider of failure operations; see
    # ``nika.failures.support.router_ops``. None when no failure is supported.
    fault_ops: Callable[[object, str], object] | None = None
    # Most kbit/s an interface of this platform sends, when the image caps it.
    interface_rate_kbps: int | None = None
    # Memory one router reserves in the admission estimate (bytes).
    memory_per_router: int = 1024**3


# Vendor modules exposing ``PLATFORM``; add a profile here to support it.
_PLATFORMS = {
    "iosxr": "nika.net_env.utils.iosxr.platform",
    "routeros": "nika.net_env.utils.routeros.platform",
}


def platform_rate_limit_kbps(profile: str | None) -> int | None:
    """Per-interface send cap of native ``profile``'s routers, or ``None``."""
    if profile not in _PLATFORMS:
        return None
    return native_platform(profile).interface_rate_kbps


def native_profiles() -> frozenset[str]:
    """Return the device profiles that run native router images."""
    return frozenset(_PLATFORMS)


def native_platform(profile: str) -> NativeRouterPlatform:
    if profile not in _PLATFORMS:
        raise ValueError(f"No native router platform for device_profile={profile!r}")
    return import_module(_PLATFORMS[profile]).PLATFORM


def native_validation(profile: str) -> NativeRouterValidation:
    validation = native_platform(profile).validation
    if validation is None:
        raise ValueError(f"Native platform {profile} has no validation projection")
    return validation


def design_analyzed_routers(env) -> dict[str, str]:
    """Return native routers analyzed through their FRR design, with profiles."""
    return {
        name: profile
        for name, profile in getattr(env, "native_routers", {}).items()
        if (validation := native_platform(profile).validation) is not None
        and validation.batfish_config is None
    }


def require_native_validation(env) -> None:
    """Reject native routers whose platform has no validation projection."""
    for name, profile in getattr(env, "native_routers", {}).items():
        if native_platform(profile).validation is None:
            raise ValueError(
                f"No mixed-vendor validation projection for {profile} router {name}"
            )


def router_sketches(env) -> dict[str, tuple[str, str]]:
    """Return each router's FRR design and startup, including converted routers."""

    def startup(name):
        path = f"{name}.startup"
        return env.lab.fs.readtext(path) if env.lab.fs.exists(path) else ""

    sketches = {
        name: (machine.fs.readtext("etc/frr/frr.conf"), startup(name))
        for name, machine in env.lab.machines.items()
        if machine.fs and machine.fs.exists("etc/frr/frr.conf")
    }
    sketches.update(getattr(env, "native_sources", {}))
    return sketches


def native_router_plan(env) -> NativeRouterPlan:
    """Describe the environment's native routers from their concrete configs."""
    nodes = []
    for name, profile in sorted(env.native_routers.items()):
        validation = native_validation(profile)
        nodes.append(validation.node(name, env.deployment_configs[name]))
    return NativeRouterPlan(tuple(nodes))


def verify_native_router_contract(env, fallback):
    """Return a runtime verifier that observes each intent on its own platform.

    Intents observed on a native router (the adjacency's local node, the
    route's node or the probe source) use that vendor's verifier; all others
    use ``fallback``, the environment's FRR/Linux verifier. Results keep the
    contract's order, so reports compare across vendors.
    """
    routers = native_router_plan(env)

    def observer(intent):
        for candidate in (intent.adjacency, intent.route_next_hops, intent.bgp_route):
            if candidate is not None:
                return getattr(candidate, "local_node", None) or candidate.node
        return intent.source.name if intent.source is not None else None

    def verify(runtime, *, contract, plan=None):
        groups = {}
        for intent in contract.intents:
            profile = env.native_routers.get(observer(intent))
            groups.setdefault(profile, []).append(intent)
        rows = {}
        for profile, intents in groups.items():
            part = contract.model_copy(update={"intents": tuple(intents)})
            if profile is None:
                report = fallback(runtime, contract=part, plan=None)
            else:
                report = native_validation(profile).verify_contract(
                    runtime, part, routers
                )
            rows.update({row.intent: row for row in report.results})
        name = "+".join(sorted(p or "frr" for p in groups)) + "-runtime"
        # Each row keeps the platform verifier that observed it as evidence.
        return ValidationReport.from_results(
            contract,
            name,
            [
                rows[intent.id].model_copy(
                    update={
                        "verifier": name,
                        "evidence": {
                            **rows[intent.id].evidence,
                            "platform_verifier": rows[intent.id].verifier,
                        },
                    }
                )
                for intent in contract.intents
            ],
        )

    return verify
