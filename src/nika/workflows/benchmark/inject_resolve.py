"""Resolve inject parameters when generating benchmark YAML (offline only)."""

from __future__ import annotations

import hashlib
import random
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from types import MappingProxyType
from typing import TYPE_CHECKING

from nika.failures.base import Failure
from nika.failures.registry import get_failure_class
from nika.failures.support.benchmark_targets import (
    InjectTargetContext,
    InjectValidationContext,
    MultiInjectContext,
    workload_exercises,
)
from nika.failures.support.benchmark_targets import (
    all_device_names as _all_device_names,
)
from nika.failures.support.benchmark_targets import (
    choice as _choice,
)
from nika.failures.support.benchmark_targets import (
    device_interfaces as _device_interfaces,
)
from nika.failures.support.router_ops import (
    TARGET_PARAM_KEYS,
    unsupported_native_targets,
)
from nika.net_env.isp.identity import (
    ISP_PROTOCOL_KEYS,
    is_isp_base_topology,
    is_isp_scenario,
)
from nika.net_env.net_env_pool import get_net_env_instance
from nika.runtime.spec import MachineInventory, NodeRole

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase


@dataclass(frozen=True)
class TargetInventory:
    """Topology indexes scoped to one offline deployment during generation."""

    net_env: NetworkEnvBase

    @classmethod
    def from_deployment(
        cls,
        scenario: str,
        topo_size: str = "",
        *,
        isp_options: dict[str, str] | None = None,
        net_env: NetworkEnvBase | None = None,
    ) -> TargetInventory:
        """Prepare target roles once for all faults on the same deployment."""
        if net_env is None:
            options = isp_options or {}
            kwargs: dict[str, str] = {
                "backend": _resolve_benchmark_backend(scenario, isp_options)
            }
            if (profile := options.get("device_profile")) not in (None, "", "-"):
                kwargs["device_profile"] = str(profile)
            # Named ISP scenarios have fixed protocols, and all ISPs bake
            # the topology into their scenario ID.
            if is_isp_base_topology(scenario):
                for key in ISP_PROTOCOL_KEYS:
                    if options.get(key) not in (None, "", "-"):
                        kwargs[key] = options[key]
            elif topo_size and not is_isp_scenario(scenario):
                kwargs["topo_size"] = topo_size
            net_env = get_net_env_instance(scenario, **kwargs)
        _load_inventory(net_env)
        return cls(net_env)

    @cached_property
    def devices(self) -> frozenset[str]:
        return frozenset(_all_device_names(self.net_env))

    @cached_property
    def interfaces(self) -> Mapping[str, tuple[str, ...]]:
        return MappingProxyType(
            {
                node: tuple(names)
                for node, names in _device_interfaces(self.net_env).items()
            }
        )


DEFAULT_SEED = 42


class UnsupportedNativeTargetError(ValueError):
    """A case targets a native router whose platform cannot run the failure."""


def _case_rng(
    seed: int,
    scenario: str,
    failure: str,
    topo_size: str,
    isp_key: str = "",
) -> random.Random:
    key = f"{seed}|{scenario}|{failure}|{topo_size}"
    if isp_key:
        key = f"{key}|{isp_key}"
    digest = int.from_bytes(
        hashlib.blake2b(key.encode(), digest_size=8).digest(), "big"
    )
    return random.Random(digest)


def _deploy_rng_key(isp_options: dict[str, str] | None) -> str:
    """Deployment part of a case's RNG key (empty for default deployments)."""
    if not isp_options:
        return ""
    return (
        f"{isp_options.get('igp', '')}|"
        f"{isp_options.get('bgp_mode', '')}|"
        f"{isp_options.get('rpki', False)}|"
        f"{isp_options.get('backend', '')}|"
        f"{isp_options.get('device_profile', '')}"
    )


def _resolve_benchmark_backend(
    scenario: str, isp_options: dict[str, str] | None
) -> str:
    from nika.net_env.isp.profiles import DEFAULT_BACKEND_FOR_ISP
    from nika.net_env.net_env_pool import resolve_scenario_backend

    requested = None
    if isp_options:
        raw = isp_options.get("backend")
        if raw not in (None, "", "-"):
            requested = str(raw)
    return resolve_scenario_backend(
        scenario,
        backend=requested,
        default_when_ambiguous=DEFAULT_BACKEND_FOR_ISP,
    )


def _load_inventory(net_env) -> None:
    if net_env.lab is not None:
        net_env.load_machines()
        return

    spec = net_env.get_lab_spec()
    if spec is None:
        raise ValueError(f"Cannot derive benchmark inventory for {net_env.name!r}.")

    if net_env.machine_identities:
        inventory = MachineInventory(net_env.machine_identities)
        inventory.validate({node.name for node in spec.nodes})
        net_env.bmv2_switches = inventory.names_for_capability("bmv2")
        net_env.ovs_switches = inventory.names_for_capability("ovs")
        net_env.sdn_controllers = inventory.names_for_role(NodeRole.CONTROLLER)
        net_env.hosts = inventory.names_for_role(NodeRole.HOST)
        net_env.routers = inventory.names_for_role(NodeRole.ROUTER)
        net_env.switches = inventory.names_for_role(NodeRole.SWITCH)
        net_env.servers = {**inventory.services(), **(net_env.servers or {})}
        return

    net_env.bmv2_switches = []
    net_env.ovs_switches = []
    net_env.sdn_controllers = []
    net_env.hosts = []
    net_env.routers = []
    net_env.switches = []
    net_env.servers = defaultdict(
        list, MachineInventory(net_env.machine_identities).services()
    )

    for node in spec.nodes:
        name = node.name
        kind = node.kind.lower()
        image = node.image.lower()
        if any(key in name for key in ("client", "pc", "host")) or kind == "linux":
            net_env.hosts.append(name)
        elif any(key in kind for key in ("srl", "ceos", "sonic", "router")) or any(
            key in image for key in ("srl", "ceos", "frr")
        ):
            net_env.routers.append(name)
        else:
            net_env.switches.append(name)

    net_env.hosts = sorted(net_env.hosts)
    net_env.routers = sorted(net_env.routers)
    net_env.switches = sorted(net_env.switches)


def _benchmark_failure_class(failure: str) -> type[Failure]:
    return get_failure_class(failure) or Failure


def _resolve(
    failure: str,
    scenario: str,
    topo_size: str,
    *,
    seed: int,
    isp_options: dict[str, str] | None,
    inventory: TargetInventory,
) -> tuple[dict[str, str], InjectTargetContext]:
    rng = _case_rng(
        seed,
        scenario,
        failure,
        topo_size,
        _deploy_rng_key(isp_options),
    )
    net_env = inventory.net_env
    backend = _resolve_benchmark_backend(scenario, isp_options)

    hosts = net_env.hosts or []
    routers = net_env.routers or []
    servers = net_env.servers or {}
    bmv2 = net_env.bmv2_switches or []
    controllers = net_env.sdn_controllers or []

    pools = net_env.target_roles()
    host_pool = pools.get("hosts") or hosts
    router_pool = pools.get("routers") or routers

    host0 = _choice(rng, host_pool, "pc1")
    router0 = _choice(rng, router_pool, host0)
    dns0 = _choice(rng, servers.get("dns"), host0)
    dhcp0 = _choice(rng, servers.get("dhcp"), dns0)
    web0 = _choice(rng, pools.get("web") or servers.get("web"), host0)
    lb0 = _choice(rng, servers.get("load_balancer"), web0)

    ctx = InjectTargetContext(
        failure=failure,
        scenario=scenario,
        topo_size=topo_size,
        seed=seed,
        isp_options=isp_options,
        net_env=net_env,
        rng=rng,
        backend=backend,
        roles=pools,
        hosts=hosts,
        routers=routers,
        switches=net_env.switches or [],
        servers=servers,
        bmv2=bmv2,
        controllers=controllers,
        host_pool=host_pool,
        router_pool=router_pool,
        host0=host0,
        router0=router0,
        dns0=dns0,
        dhcp0=dhcp0,
        web0=web0,
        lb0=lb0,
    )
    params = _benchmark_failure_class(failure).benchmark_inject_params(ctx)

    net_env.enrich_symptom_params(failure, params)
    return params, ctx


def resolve_inject_params(
    failure: str,
    scenario: str,
    topo_size: str = "",
    *,
    seed: int = DEFAULT_SEED,
    isp_options: dict[str, str] | None = None,
    net_env=None,
) -> dict[str, str]:
    """Return inject params for one benchmark row."""
    params, _ctx = _resolve(
        failure,
        scenario,
        topo_size,
        seed=seed,
        isp_options=isp_options,
        inventory=TargetInventory.from_deployment(
            scenario, topo_size, isp_options=isp_options, net_env=net_env
        ),
    )
    return params


def validate_benchmark_case(
    scenario: str,
    failure: str,
    inject: dict[str, str],
    topo_size: str = "",
    *,
    isp_options: dict[str, str] | None = None,
    net_env=None,
    inventory: TargetInventory | None = None,
) -> None:
    """Raise ValueError if a benchmark row is inconsistent with tags or topology."""
    from nika.net_env.net_env_pool import resolve_scenario_id, scenario_tags

    canonical = resolve_scenario_id(scenario)
    try:
        registered_tags = scenario_tags(canonical)
    except ValueError:
        raise ValueError(f"Unknown scenario {scenario!r}") from None
    failure_cls = get_failure_class(failure)
    if failure_cls is None:
        raise ValueError(f"Unknown failure {failure!r}")

    backend = _resolve_benchmark_backend(canonical, isp_options)
    if not failure_cls.is_compatible(
        canonical,
        (isp_options or {}).get("device_profile"),
        backend=backend,
    ):
        compatible_columns = failure_cls.COMPATIBLE_COLUMNS
        raise ValueError(
            f"Incompatible {failure} on {scenario}: failure tags "
            f"{sorted(failure_cls.TAGS)}, scenario tags {sorted(registered_tags)}, "
            f"compatible columns "
            f"{sorted(compatible_columns) if compatible_columns is not None else 'any'}"
        )

    if inventory is None:
        inventory = (
            TargetInventory(net_env)
            if net_env is not None
            else TargetInventory.from_deployment(
                canonical, topo_size, isp_options=isp_options
            )
        )
    elif net_env is not None and net_env is not inventory.net_env:
        raise ValueError("Target inventory belongs to a different deployment")
    net_env = inventory.net_env
    unsupported = unsupported_native_targets(
        failure_cls,
        net_env,
        [inject[key] for key in TARGET_PARAM_KEYS if inject.get(key)],
    )
    if unsupported:
        raise UnsupportedNativeTargetError(
            f"{failure} has no native implementation for target routers "
            f"{unsupported} in {scenario}."
        )
    devices = inventory.devices
    ifaces_by_device = inventory.interfaces

    for key in TARGET_PARAM_KEYS:
        value = inject.get(key)
        if value and value not in devices:
            raise ValueError(
                f"Inject device {key}={value!r} not in {scenario} topology "
                f"(topo_size={topo_size!r}); known devices: {sorted(devices)}"
            )

    host_name = inject.get("host_name")
    intf_name = inject.get("intf_name")
    tunnel_iface = failure_cls.BENCHMARK_TUNNEL_IFACE
    # Tunnel ifaces are not Kathara L2 link endpoints; failures validate them.
    if host_name and intf_name and not tunnel_iface:
        device_ifaces = ifaces_by_device.get(host_name) or []
        if device_ifaces and intf_name not in device_ifaces:
            raise ValueError(
                f"Inject interface {intf_name!r} not on {host_name!r} in {scenario} "
                f"(topo_size={topo_size!r}); known interfaces: {list(device_ifaces)}"
            )

    if (
        failure_cls.BENCHMARK_POINT_TO_POINT
        and host_name
        and intf_name
        and not tunnel_iface
    ):
        from nika.failures.rca.inventory import links_at_endpoint

        needle = f"{host_name}:{intf_name}"
        links = links_at_endpoint(net_env, needle)
        if not links:
            raise ValueError(
                f"{failure} inject {needle} is not a link endpoint on {scenario} "
                f"(topo_size={topo_size!r})"
            )
        endpoints = links[0]
        if len(endpoints) != 2:
            raise ValueError(
                f"{failure} requires a point-to-point link at {needle} "
                f"on {scenario} (topo_size={topo_size!r}); "
                f"found {len(endpoints)} endpoints: {list(endpoints)}"
            )

    if not workload_exercises(failure_cls, net_env, inject):
        raise ValueError(
            f"{failure} needs {failure_cls.SYMPTOM_WORKLOAD} traffic, but the "
            f"{scenario} business workload does not exercise "
            f"{failure_cls.symptom_workload_target(inject)} "
            f"(topo_size={topo_size!r})"
        )

    ctx = InjectValidationContext(
        scenario=scenario,
        canonical=canonical,
        topo_size=topo_size,
        isp_options=isp_options,
        net_env=net_env,
        devices=devices,
        ifaces_by_device=ifaces_by_device,
    )
    failure_cls.validate_benchmark_inject(ctx, inject)


def _coordinate_multi_inject_params(
    failures: list[str],
    params_by_failure: dict[str, dict[str, str]],
    ctx: MultiInjectContext,
) -> dict[str, dict[str, str]]:
    """Let the failure that declares the other co-injected ones adjust params."""
    names = set(failures)
    for failure in failures:
        failure_cls = _benchmark_failure_class(failure)
        coordinates = failure_cls.BENCHMARK_COORDINATES
        if coordinates and coordinates == names - {failure}:
            return failure_cls.coordinate_benchmark_inject(ctx, params_by_failure)
    return params_by_failure


def resolve_multi_inject_params(
    failures: list[str],
    scenario: str,
    topo_size: str = "",
    *,
    seed: int = DEFAULT_SEED,
    isp_options: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    """Return per-failure inject params for a coordinated multi-fault case."""
    if len(failures) < 2:
        raise ValueError("resolve_multi_inject_params requires at least two failures.")
    inventory = TargetInventory.from_deployment(
        scenario, topo_size, isp_options=isp_options
    )
    resolved: dict[str, dict[str, str]] = {}
    for failure in failures:
        resolved[failure], _ = _resolve(
            failure,
            scenario,
            topo_size,
            seed=seed,
            isp_options=isp_options,
            inventory=inventory,
        )
    rng = _case_rng(
        seed,
        scenario,
        "+".join(sorted(failures)),
        topo_size,
        _deploy_rng_key(isp_options),
    )
    ctx = MultiInjectContext(
        scenario=scenario,
        topo_size=topo_size,
        net_env=inventory.net_env,
        rng=rng,
        backend=_resolve_benchmark_backend(scenario, isp_options),
    )
    return _coordinate_multi_inject_params(failures, resolved, ctx)
