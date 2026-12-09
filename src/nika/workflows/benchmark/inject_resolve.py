"""Resolve inject parameters when generating benchmark YAML (offline only)."""

from __future__ import annotations

import hashlib
import random
from collections import defaultdict

from nika.net_env.net_env_pool import get_net_env_instance
from nika.runtime.spec import MachineInventory, NodeRole
from nika.problems.base import ProblemBase
from nika.problems.registry import get_problem_class, list_avail_problem_instances
from nika.problems.support.router_ops import (
    TARGET_PARAM_KEYS,
    unsupported_native_targets,
)
from nika.problems.support.benchmark_targets import (
    InjectTargetContext,
    InjectValidationContext,
    MultiInjectContext,
    all_device_names as _all_device_names,
    choice as _choice,
    device_interfaces as _device_interfaces,
    workload_exercises,
)
from nika.workflows.benchmark.isp_options import (
    is_isp_base_topology,
    is_isp_scenario,
)

DEFAULT_SEED = 42


class UnsupportedNativeTargetError(ValueError):
    """A case targets a native router whose platform cannot run the failure."""


_DEVICE_KEYS = TARGET_PARAM_KEYS


def _case_rng(
    seed: int,
    scenario: str,
    problem: str,
    topo_size: str,
    isp_key: str = "",
) -> random.Random:
    key = f"{seed}|{scenario}|{problem}|{topo_size}"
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


def _isp_protocol_kwargs(
    scenario: str, isp_options: dict[str, str] | None
) -> dict[str, object]:
    """Protocol kwargs for get_net_env_instance (topo comes from deploy_defaults)."""
    if not is_isp_base_topology(scenario) or not isp_options:
        return {}
    kwargs: dict[str, object] = {}
    for key in ("igp", "bgp_mode", "rpki"):
        if key in isp_options and isp_options[key] not in (None, "", "-"):
            kwargs[key] = isp_options[key]
    return kwargs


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


def _stack_kwargs(
    scenario: str, isp_options: dict[str, str] | None
) -> dict[str, object]:
    """Backend / device_profile kwargs for any lab (ISP or native profile)."""
    kwargs: dict[str, object] = {
        "backend": _resolve_benchmark_backend(scenario, isp_options),
    }
    if isp_options:
        profile = isp_options.get("device_profile")
        if profile not in (None, "", "-"):
            kwargs["device_profile"] = str(profile)
    return kwargs


def _get_net_env_for_benchmark(
    scenario: str,
    topo_size: str = "",
    *,
    isp_options: dict[str, str] | None = None,
    release: str | None = None,
):
    kwargs: dict = {}
    if release is not None:
        kwargs["environment_release"] = release
    if topo_size and not is_isp_scenario(scenario):
        kwargs["topo_size"] = topo_size
    kwargs.update(_isp_protocol_kwargs(scenario, isp_options))
    kwargs.update(_stack_kwargs(scenario, isp_options))
    return get_net_env_instance(scenario, **kwargs)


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


def _benchmark_problem_class(problem: str) -> type[ProblemBase]:
    """Failure class owning ``problem``'s benchmark targets.

    Exact registry names only: aliases keep the ``ProblemBase`` default targets.
    """
    return list_avail_problem_instances().get(problem) or ProblemBase


def _resolve(
    problem: str,
    scenario: str,
    topo_size: str,
    *,
    seed: int,
    isp_options: dict[str, str] | None,
    net_env,
) -> tuple[dict[str, str], InjectTargetContext]:
    rng = _case_rng(
        seed,
        scenario,
        problem,
        topo_size,
        _deploy_rng_key(isp_options),
    )
    if net_env is None:
        net_env = _get_net_env_for_benchmark(
            scenario, topo_size, isp_options=isp_options
        )
    _load_inventory(net_env)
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
        problem=problem,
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
    params = _benchmark_problem_class(problem).benchmark_inject_params(ctx)

    if is_isp_scenario(scenario):
        from nika.net_env.isp.inject_targets import enrich_isp_symptom_params

        inventory = getattr(net_env, "inventory", None)
        if not isinstance(inventory, dict):
            inventory = {}
        bgp_inv = inventory.get("bgp")
        enrich_isp_symptom_params(
            params,
            problem,
            inventory,
            bgp_inv if isinstance(bgp_inv, dict) else None,
        )

    return params, ctx


def resolve_inject_params(
    problem: str,
    scenario: str,
    topo_size: str = "",
    *,
    seed: int = DEFAULT_SEED,
    isp_options: dict[str, str] | None = None,
    net_env=None,
) -> dict[str, str]:
    """Return inject params for one benchmark row."""
    params, _ctx = _resolve(
        problem,
        scenario,
        topo_size,
        seed=seed,
        isp_options=isp_options,
        net_env=net_env,
    )
    return params


def validate_benchmark_case(
    scenario: str,
    problem: str,
    inject: dict[str, str],
    topo_size: str = "",
    *,
    isp_options: dict[str, str] | None = None,
    net_env=None,
    release: str | None = None,
    combined: bool = False,
) -> None:
    """Raise ValueError if a benchmark row is inconsistent with tags or topology.

    ``combined`` validates one member of a failure combination, which need not
    show its single-failure symptom on its own.
    """
    from nika.net_env.net_env_pool import resolve_scenario_id, scenario_tags

    canonical = resolve_scenario_id(scenario)
    try:
        registered_tags = scenario_tags(canonical)
    except ValueError:
        raise ValueError(f"Unknown scenario {scenario!r}") from None
    problem_cls = get_problem_class(problem, canonical, release)
    if problem_cls is None:
        raise ValueError(f"Unknown problem {problem!r}")

    if problem_cls.combination_only and not combined:
        raise ValueError(f"{problem} is available only in multi-fault tasks")

    if not problem_cls.is_compatible(
        canonical,
        (isp_options or {}).get("device_profile"),
        backend=_resolve_benchmark_backend(canonical, isp_options),
    ):
        compatible_columns = problem_cls.COMPATIBLE_COLUMNS
        raise ValueError(
            f"Incompatible {problem} on {scenario}: problem tags "
            f"{sorted(problem_cls.TAGS)}, scenario tags {sorted(registered_tags)}, "
            f"compatible columns "
            f"{sorted(compatible_columns) if compatible_columns is not None else 'any'}"
        )

    if net_env is None:
        net_env = _get_net_env_for_benchmark(
            canonical,
            topo_size,
            isp_options=isp_options,
            release=release,
        )
        _load_inventory(net_env)
    unsupported = unsupported_native_targets(
        problem_cls, net_env, [inject[key] for key in _DEVICE_KEYS if inject.get(key)]
    )
    if unsupported:
        raise UnsupportedNativeTargetError(
            f"{problem} has no native implementation for target routers "
            f"{unsupported} in {scenario}."
        )
    if (
        problem_cls.BENCHMARK_LINK_PROXY
        and _resolve_benchmark_backend(canonical, isp_options) == "kathara"
        and inject.get("host_name")
        and inject.get("intf_name")
    ):
        from nika.problems.rca.inventory import link_containing_endpoint, parse_endpoint
        from nika.runtime.kathara.vde_proxy import proxy_can_attach

        try:
            link = link_containing_endpoint(
                net_env, inject["host_name"], inject["intf_name"]
            )
        except Exception:  # noqa: BLE001 - other checks report bad endpoints
            link = None
        if link is not None:
            nodes = [parse_endpoint(ep)[0] for ep in str(link.name).split("--")]
            if not proxy_can_attach(net_env, nodes):
                raise UnsupportedNativeTargetError(
                    f"{problem} needs a movable port on {link.name}, but every "
                    "endpoint is a RouterOS router."
                )
    devices = _all_device_names(net_env)
    ifaces_by_device = _device_interfaces(net_env)

    for key in _DEVICE_KEYS:
        value = inject.get(key)
        if value and value not in devices:
            raise ValueError(
                f"Inject device {key}={value!r} not in {scenario} topology "
                f"(topo_size={topo_size!r}); known devices: {sorted(devices)}"
            )

    host_name = inject.get("host_name")
    intf_name = inject.get("intf_name")
    tunnel_iface = problem_cls.BENCHMARK_TUNNEL_IFACE
    # Tunnel ifaces are not Kathara L2 link endpoints; failures validate them.
    if host_name and intf_name and not tunnel_iface:
        device_ifaces = ifaces_by_device.get(host_name) or []
        if device_ifaces and intf_name not in device_ifaces:
            raise ValueError(
                f"Inject interface {intf_name!r} not on {host_name!r} in {scenario} "
                f"(topo_size={topo_size!r}); known interfaces: {device_ifaces}"
            )

    if (
        problem_cls.BENCHMARK_POINT_TO_POINT
        and host_name
        and intf_name
        and not tunnel_iface
    ):
        from nika.problems.rca.inventory import iter_link_termination_points

        needle = f"{host_name}:{intf_name}"
        matched = False
        for _key, tps in iter_link_termination_points(net_env):
            endpoints = [str(ep) for ep in tps]
            if needle not in endpoints:
                continue
            matched = True
            if len(endpoints) != 2:
                raise ValueError(
                    f"{problem} requires a point-to-point link at {needle} "
                    f"on {scenario} (topo_size={topo_size!r}); "
                    f"found {len(endpoints)} endpoints: {endpoints}"
                )
            break
        if not matched:
            raise ValueError(
                f"{problem} inject {needle} is not a link endpoint on {scenario} "
                f"(topo_size={topo_size!r})"
            )

    # Release 0.1.0 predates scenario workloads and its rows are immutable.
    from nika.problems.compat.v010 import RELEASE_VERSION

    # A combination member's symptom may depend on another member, so its
    # target need not carry the scenario workload on its own.
    if (
        not combined
        and release != RELEASE_VERSION
        and not workload_exercises(problem_cls, net_env, inject)
    ):
        raise ValueError(
            f"{problem} needs {problem_cls.SYMPTOM_WORKLOAD} traffic, but the "
            f"{scenario} business workload does not exercise "
            f"{problem_cls.symptom_workload_target(inject)} "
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
    if combined:
        problem_cls.validate_combined_inject(ctx, inject)
    else:
        problem_cls.validate_benchmark_inject(ctx, inject)


def _coordinate_multi_inject_params(
    problems: list[str],
    params_by_problem: dict[str, dict[str, str]],
    ctx: MultiInjectContext,
) -> dict[str, dict[str, str]]:
    """Let the failure that declares the other co-injected ones adjust params."""
    names = set(problems)
    for problem in problems:
        problem_cls = _benchmark_problem_class(problem)
        coordinates = problem_cls.BENCHMARK_COORDINATES
        if coordinates and coordinates == names - {problem}:
            return problem_cls.coordinate_benchmark_inject(ctx, params_by_problem)
    return params_by_problem


def resolve_multi_inject_params(
    problems: list[str],
    scenario: str,
    topo_size: str = "",
    *,
    seed: int = DEFAULT_SEED,
    isp_options: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    """Return per-problem inject params for a coordinated multi-fault case."""
    if len(problems) < 2:
        raise ValueError("resolve_multi_inject_params requires at least two problems.")
    resolved: dict[str, dict[str, str]] = {}
    for problem in problems:
        resolved[problem] = resolve_inject_params(
            problem,
            scenario,
            topo_size,
            seed=seed,
            isp_options=isp_options,
        )
    net_env = _get_net_env_for_benchmark(scenario, topo_size, isp_options=isp_options)
    _load_inventory(net_env)
    rng = _case_rng(
        seed,
        scenario,
        "+".join(sorted(problems)),
        topo_size,
        _deploy_rng_key(isp_options),
    )
    ctx = MultiInjectContext(
        scenario=scenario,
        topo_size=topo_size,
        net_env=net_env,
        rng=rng,
        backend=_resolve_benchmark_backend(scenario, isp_options),
    )
    return _coordinate_multi_inject_params(problems, resolved, ctx)
