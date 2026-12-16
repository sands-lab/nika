"""Registered network environment scenarios (metadata + lazy class load)."""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any

import nika.net_env as net_env
from nika.net_env.scenario import NetEnvSpec
from nika.utils.dependencies import raise_missing_extra, require_backend_extra
from nika.utils.logger import system_logger

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase, ProbePath


def _discover_scenarios() -> dict[str, NetEnvSpec]:
    """Load each scenario declaration once without importing its backend."""
    specs: dict[str, NetEnvSpec] = {}
    declarations = (
        path for root in net_env.__path__ for path in Path(root).glob("*/scenario.py")
    )
    for path in sorted(declarations):
        module = import_module(f"{__package__}.{path.parent.name}.scenario")
        for spec in module.SCENARIOS:
            if not isinstance(spec, NetEnvSpec):
                raise TypeError(
                    f"{module.__name__}.SCENARIOS must contain NetEnvSpec instances"
                )
            if spec.lab_name in specs:
                raise ValueError(
                    f"Duplicate scenario ID {spec.lab_name!r} in {module.__name__}"
                )
            specs[spec.lab_name] = spec
    return dict(sorted(specs.items(), key=lambda item: item[1].catalog_order))


_NET_ENV_SPECS = _discover_scenarios()
_CLASS_CACHE: dict[tuple[str, str, str | None], type[NetworkEnvBase]] = {}


def resolve_scenario_id(scenario_name: str) -> str:
    """Validate and return a registered canonical scenario ID."""
    if scenario_name in _NET_ENV_SPECS:
        return scenario_name
    raise ValueError(f"Network environment '{scenario_name}' not found in the pool.")


def _require_scenario(scenario_name: str) -> NetEnvSpec:
    canonical = resolve_scenario_id(scenario_name)
    return _NET_ENV_SPECS[canonical]


def load_net_env_class(
    scenario_name: str,
    *,
    backend: str | None = None,
    device_profile: str | None = None,
) -> type[NetworkEnvBase]:
    """Load a scenario implementation for offline queries without creating a lab.

    ``device_profile`` selects the native router implementation on Kathara.
    """
    canonical = resolve_scenario_id(scenario_name)
    if backend is None:
        backend = resolve_scenario_backend(canonical, default_when_ambiguous="kathara")
    spec = _require_scenario(canonical)
    binding = None
    if backend == "kathara":
        binding = (spec.device_profiles or {}).get(device_profile or "")
    if binding is None:
        binding, device_profile = spec.binding_for(backend), None
    cache_key = (canonical, backend, device_profile)
    if cache_key in _CLASS_CACHE:
        return _CLASS_CACHE[cache_key]
    require_backend_extra(backend)
    try:
        module = import_module(binding.module)
        cls = getattr(module, binding.class_name)
    except ImportError as exc:
        raise_missing_extra(backend, cause=exc)
    _CLASS_CACHE[cache_key] = cls
    return cls


def scenario_tags(scenario_name: str) -> list[str]:
    """Return metadata tags declared by the network environment."""
    return list(_require_scenario(scenario_name).tags)


def scenario_uses_k8s_image_cache(scenario_name: str) -> bool:
    """Return whether ``scenario_name`` host-caches and sideloads k3s workload images."""
    return _require_scenario(scenario_name).k8s_image_cache


def scenario_family(scenario_name: str) -> str:
    """Return the release split-coverage family of ``scenario_name``.

    Unregistered scenario IDs (e.g. rows of an older release) are their own family.
    """
    try:
        spec = _require_scenario(scenario_name)
    except (KeyError, ValueError):
        return scenario_name
    return spec.family or spec.lab_name


def parse_column(column: str) -> tuple[str, str | None]:
    """Return ``(scenario, config)`` for a coverage column id."""
    if "/" in column:
        scenario, _, config = column.partition("/")
        return scenario, config
    return column, None


def coverage_columns() -> list[str]:
    """Stable ordered list of coverage-matrix column ids."""
    columns: list[str] = []
    for name, spec in sorted(_NET_ENV_SPECS.items()):
        if spec.coverage_variants is None:
            columns.append(name)
        else:
            columns.extend(f"{name}/{variant}" for variant in spec.coverage_variants)
    return columns


def effective_tags(column: str) -> frozenset[str]:
    """Tags exposed by one deployed scenario config."""
    scenario, config = parse_column(column)
    spec = _require_scenario(scenario)
    if spec.coverage_variants and config is not None:
        if config not in spec.coverage_variants:
            raise ValueError(
                f"Unknown {spec.family or scenario} config {config!r} for {scenario!r}"
            )
        return frozenset(spec.coverage_variants[config])
    return frozenset(spec.tags)


def scenario_path_bdp_limit_bytes(
    scenario_name: str, device_profile: str | None = None
) -> float | None:
    """Nominal path BDP ceiling for profiles with a known forwarding limit.

    The shipped CHR image uses the free license (1 Mbps upload per interface):
    https://help.mikrotik.com/docs/spaces/ROS/pages/18350234/Cloud+Hosted+Router+CHR
    Unknown RTTs or unrestricted profiles have no declared ceiling. Runtime
    calibration must still check the actual flow before changing TCP buffers.
    """
    from nika.net_env.native_routers import platform_rate_limit_kbps

    rate_kbps = platform_rate_limit_kbps(device_profile)
    rtt_ms = _require_scenario(scenario_name).nominal_path_rtt_ms
    if rate_kbps is None or rtt_ms is None:
        return None
    return rate_kbps * 1000 * rtt_ms / 8000


def scenario_path_rate_limit_kbps(
    scenario_name: str, device_profile: str | None = None
) -> int | None:
    """Kbit/s the scenario's paths carry at most under ``device_profile``, or None.

    See ``NetworkEnvBase.path_rate_limit_kbps``.
    """
    cls = load_net_env_class(scenario_name, device_profile=device_profile)
    return cls.path_rate_limit_kbps(device_profile)


def scenario_baseline_traffic(
    scenario_name: str, device_profile: str | None = None
) -> dict:
    """Background traffic profile every generated case of the scenario runs.

    See ``NetworkEnvBase.BASELINE_TRAFFIC``.
    """
    return dict(
        load_net_env_class(
            scenario_name, device_profile=device_profile
        ).BASELINE_TRAFFIC
    )


def scenario_device_profiles(scenario_name: str) -> tuple[str, ...]:
    """Return native router profiles selectable for ``scenario_name`` on Kathara."""
    return tuple(sorted(_require_scenario(scenario_name).device_profiles or {}))


def scenario_containerlab_device_profiles(scenario_name: str) -> tuple[str, ...]:
    """Return router platforms selectable on the Containerlab backend."""
    return _require_scenario(scenario_name).containerlab_device_profiles


def scenario_device_profile_sizes(
    scenario_name: str, profile: str
) -> tuple[str, ...] | None:
    """Return the topology sizes ``profile`` supports, or ``None`` for all sizes."""
    cls = load_net_env_class(scenario_name, backend="kathara", device_profile=profile)
    sizes = getattr(cls, "NATIVE_PROFILE_SIZES", {}).get(profile)
    return None if sizes is None else tuple(sizes)


def deployment_needs_licensed_images(
    scenario_name: str, device_profile: str | None = None
) -> bool:
    """Whether a deployment needs a licensed vendor image download.

    Native router profiles (``device_profiles``) run vendor images, so a row
    with one needs them even when the scenario's default deployment does not.
    """
    spec = _require_scenario(scenario_name)
    return spec.licensed_images or device_profile in (spec.device_profiles or {})


def deployment_licensed_images(
    scenario_name: str, device_profile: str | None = None
) -> tuple[str, ...]:
    """Licensed vendor images a deployment needs (empty for open images).

    A native ``device_profile`` needs its vendor image; a licensed scenario
    (``iosxr_simple_bgp``, ``routeros_simple_bgp``) needs the image of the
    native profile its tags name.
    """
    from nika.net_env.native_routers import native_profiles

    spec = _require_scenario(scenario_name)
    profiles = set()
    if device_profile in (spec.device_profiles or {}):
        profiles.add(device_profile)
    if spec.licensed_images:
        profiles.update(set(spec.tags) & native_profiles())
    return tuple(
        sorted(
            import_module(f"nika.net_env.utils.{profile}.common").IMAGE
            for profile in profiles
        )
    )


def scenario_supported_backends(scenario_name: str) -> list[str]:
    """Return backends supported by ``scenario_name``."""
    return list(_require_scenario(scenario_name).supported_backends)


def resolve_scenario_backend(
    scenario_name: str,
    *,
    backend: str | None = None,
    default_when_ambiguous: str | None = None,
) -> str:
    """Resolve which lab backend to use for ``scenario_name``.

    - Explicit ``backend`` must be in the scenario's supported list.
    - Single-backend scenarios resolve without an explicit choice.
    - Multi-backend scenarios require ``backend``, or ``default_when_ambiguous``
      when that default is supported.
    """
    supported = scenario_supported_backends(scenario_name)
    if backend is not None:
        if backend not in supported:
            raise ValueError(
                f"Scenario '{scenario_name}' does not support backend '{backend}'. "
                f"Supported: {', '.join(supported)}"
            )
        return backend
    if len(supported) == 1:
        return supported[0]
    if default_when_ambiguous is not None and default_when_ambiguous in supported:
        return default_when_ambiguous
    raise ValueError(
        f"Scenario '{scenario_name}' supports multiple backends "
        f"({', '.join(supported)}); pass --backend (CLI) or set backend in case YAML / API."
    )


def get_net_env_instance(
    scenario_name: str,
    *,
    backend: str | None = None,
    **kwargs,
) -> NetworkEnvBase:
    """Get an instance of the specified network environment.

    Args:
        scenario_name: A registered canonical scenario ID.
        backend: Lab runtime backend (``kathara`` or ``containerlab``).
            When omitted, single-backend scenarios use their only supported
            backend; multi-backend scenarios default to ``kathara``.

    Returns:
        An instance of the specified network environment.

    Raises:
        ValueError: If the specified network environment is not found or backend unsupported.
    """
    canonical = resolve_scenario_id(scenario_name)
    resolved = resolve_scenario_backend(
        canonical,
        backend=backend,
        default_when_ambiguous="kathara",
    )
    spec = _require_scenario(canonical)
    # An explicit ``topo_size=None`` means "unspecified" and keeps the default.
    if kwargs.get("topo_size", ...) is None:
        kwargs.pop("topo_size")
    merged: dict[str, Any] = {**(spec.deploy_defaults or {}), **kwargs}
    cls = load_net_env_class(
        canonical, backend=resolved, device_profile=merged.get("device_profile")
    )
    lab_name = merged.pop("lab_name", None)
    topology_file = merged.pop("topology_file", None)
    runtime_workdir = merged.pop("runtime_workdir", None)
    routing_configs = merged.pop("routing_configs", None)
    # Many Kathara lab ``__init__`` signatures omit ``backend`` (and ``**kwargs``).
    # Pass it only when accepted; always assign afterward so ``instance.backend``
    # matches the resolved runtime backend.
    init_params = inspect.signature(cls.__init__).parameters
    if "routing_configs" in init_params:
        # A constructor that prepares Linux scripts needs the saved bundle
        # before it decides whether to invoke a generator.
        merged["routing_configs"] = routing_configs
        routing_configs = None
    accepts_backend = "backend" in init_params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in init_params.values()
    )
    instance = cls(backend=resolved, **merged) if accepts_backend else cls(**merged)
    instance.backend = resolved
    if routing_configs is not None:
        from nika.net_env.synthesis.configuration import apply_routing_configs

        apply_routing_configs(instance, routing_configs)
    if lab_name:
        instance.name = lab_name
        if instance.lab is not None:
            instance.lab.name = lab_name
    if topology_file is not None:
        instance.topology_file = Path(topology_file)
    if runtime_workdir is not None:
        instance.runtime_workdir = Path(runtime_workdir)
    return instance


def list_all_net_envs(*, backend: str | None = None) -> dict[str, NetEnvSpec]:
    """List available network environment specs, optionally filtered by backend."""
    if backend is None:
        return dict(_NET_ENV_SPECS)
    return {
        name: spec
        for name, spec in _NET_ENV_SPECS.items()
        if backend in spec.supported_backends
    }


def scenario_requires_topo_size(scenario_name: str) -> bool:
    """Return True if this scenario offers topology sizes (s/m/l)."""
    topo_size = _require_scenario(scenario_name).topo_size
    return isinstance(topo_size, list)


def scenario_default_topo_size(scenario_name: str) -> str | None:
    """Default deployment size when the caller omits it."""
    return (_require_scenario(scenario_name).deploy_defaults or {}).get("topo_size")


def resolve_scenario_topo_size(scenario_name: str, size: str | None) -> str | None:
    """Resolve an omitted deployment size and validate the scenario's size contract."""
    size = size or scenario_default_topo_size(scenario_name)
    if size is not None and size not in {"s", "m", "l"}:
        raise ValueError("Topology size must be s, m or l.")
    if scenario_requires_topo_size(scenario_name):
        if size is None:
            raise ValueError(
                f"Scenario '{scenario_name}' requires -s/--size (s, m, or l)."
            )
    elif size is not None:
        raise ValueError(
            f"Scenario '{scenario_name}' does not use topology sizes. "
            "Omit topo_size in tasks and -s/--size on the command line."
        )
    return size


def scenario_fixed_topo_size(scenario_name: str) -> str | None:
    """Return baked ``s``/``m``/``l`` metadata when the scenario is not size-scalable."""
    topo_size = _require_scenario(scenario_name).topo_size
    if isinstance(topo_size, str) and topo_size in {"s", "m", "l"}:
        return topo_size
    return None


def get_probe_path(
    scenario_name: str,
    *,
    topo_size: str | None = None,
    deploy_overrides: Mapping[str, Any] | None = None,
    net_env: NetworkEnvBase | None = None,
) -> ProbePath | None:
    """Default probe path declared by the scenario's lab class, if any.

    ``deploy_overrides`` are deploy arguments of the running case (e.g. the ISP
    ``bgp_mode``) layered over the scenario's deploy defaults.
    """
    try:
        spec = _require_scenario(scenario_name)
    except (KeyError, ValueError):
        return None
    try:
        backend = resolve_scenario_backend(
            scenario_name, default_when_ambiguous="kathara"
        )
        cls = (
            type(net_env)
            if net_env is not None
            else load_net_env_class(scenario_name, backend=backend)
        )
        deployment = dict(spec.deploy_defaults or {})
        if net_env is not None:
            topo_size = getattr(net_env, "topo_size", None) or topo_size
            for key in ("topo", "igp", "bgp_mode", "rpki", "device_profile"):
                value = getattr(net_env, key, None)
                if value is not None:
                    deployment[key] = value
        deployment.update(deploy_overrides or {})
        deployment["topo_size"] = topo_size or deployment.get("topo_size") or "s"
        return cls.default_probe_path(**deployment)
    except Exception as exc:  # noqa: BLE001
        system_logger.warning(f"No default probe path for {scenario_name!r}: {exc}")
        return None
