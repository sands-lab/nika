"""Data structures for Kathara per-node native router conversion and validation."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from nika.net_env.contract import ValidationReport


@dataclass(frozen=True)
class BgpPeerQuery:
    """A router command and parser returning its Established BGP peer addresses."""

    command: str
    established_peers: Callable[[str], set[str]]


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
    """Kathara-layer conversion, deployment admission, and validation hooks.

    Platform sizing, rate caps, verification wait bounds, and ``RouterFaultOps``
    factories live on :class:`nika.platforms.spec.RouterPlatform`.
    """

    convert: Callable[[object, Sequence[str]], NativeConversion]
    # Raises before any container is created (image, memory admission).
    check_deployable: Callable[[object], None]
    validation: NativeRouterValidation | None = None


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
