"""Registered network environment scenarios (metadata + lazy class load)."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
import inspect
from pathlib import Path
from typing import Any, Mapping

from nika.net_env.base import NetworkEnvBase, ProbePath
from nika.net_env.enterprise_branch.topology import UNDERLAY_ONE_WAY_DELAY_MS
from nika.topology.catalog import (
    SNDLIB_TOPOLOGY_NAMES,
    ZOO_TOPOLOGY_NAMES,
    isp_topology_size,
)
from nika.utils.dependencies import raise_missing_extra, require_backend_extra
from nika.utils.logger import system_logger


@dataclass(frozen=True)
class BackendEnvBinding:
    """Module/class binding for one lab backend of a scenario."""

    module: str
    class_name: str


@dataclass(frozen=True)
class NetEnvSpec:
    """Import-safe scenario metadata (no lab-backend packages required)."""

    lab_name: str
    module: str
    class_name: str
    tags: tuple[str, ...]
    supported_backends: tuple[str, ...]
    topo_size: Any = None
    # Optional per-backend overrides; when absent, ``module``/``class_name`` apply
    # to every supported backend (single-binding scenarios).
    backend_bindings: Mapping[str, BackendEnvBinding] | None = None
    # Merged into ``get_net_env_instance`` kwargs (caller values win).
    deploy_defaults: Mapping[str, Any] | None = None
    # Release split-coverage family; ``None`` means the scenario is its own family.
    family: str | None = None
    # Host-shared heavy lab: benchmark admission runs it alone (``k8s`` class).
    heavy_lab: bool = False
    # Kept out of the generated benchmark candidate pool (E2E/unit tests only).
    benchmark_excluded: bool = False
    # Reported as a major scenario in pool audits and coverage reports.
    coverage_major: bool = False
    # Images need a licensed vendor download (``install.sh --with-vendor-images``).
    licensed_images: bool = False
    # Kubernetes lab whose workload images are host-cached and sideloaded into k3s.
    k8s_image_cache: bool = False
    # Native router profiles selected with ``device_profile`` on Kathara. Each
    # binding names the class that deploys the same scenario on that platform;
    # the scenario default remains the class bound above.
    device_profiles: Mapping[str, BackendEnvBinding] | None = None
    # Router platforms a Containerlab scenario runs with ``device_profile``;
    # the first is the default.
    containerlab_device_profiles: tuple[str, ...] = ()
    # Designed unloaded RTT of the benchmark WAN flow, when specified.
    nominal_path_rtt_ms: float | None = None

    @property
    def LAB_NAME(self) -> str:
        return self.lab_name

    @property
    def TAGS(self) -> list[str]:
        return list(self.tags)

    @property
    def SUPPORTED_BACKENDS(self) -> list[str]:
        return list(self.supported_backends)

    @property
    def TOPO_SIZE(self) -> Any:
        return self.topo_size

    def binding_for(self, backend: str) -> BackendEnvBinding:
        if backend not in self.supported_backends:
            raise ValueError(
                f"Scenario '{self.lab_name}' does not support backend '{backend}'. "
                f"Supported: {', '.join(self.supported_backends)}"
            )
        if self.backend_bindings and backend in self.backend_bindings:
            return self.backend_bindings[backend]
        return BackendEnvBinding(module=self.module, class_name=self.class_name)


_ISP_BASE_TAGS: tuple[str, ...] = (
    "isp",
    "sndlib",
    "frr",
    "isis",
    "ospf",
    "bgp",
    "igp",
    "link",
    "icmp",
    "srl",
    "containerlab",
)

_ISP_NATIVE_BINDING = BackendEnvBinding(
    module="nika.net_env.isp.kathara.vendor", class_name="IspVendor"
)
_ISP_DEVICE_PROFILES: dict[str, BackendEnvBinding] = {
    "iosxr": _ISP_NATIVE_BINDING,
    "routeros": _ISP_NATIVE_BINDING,
}

_ISP_BACKEND_BINDINGS: dict[str, BackendEnvBinding] = {
    "kathara": BackendEnvBinding(
        module="nika.net_env.isp.kathara.lab",
        class_name="Isp",
    ),
    "containerlab": BackendEnvBinding(
        module="nika.net_env.isp.containerlab.lab",
        class_name="Isp",
    ),
}


ENTERPRISE_BRANCH_SCENARIO = "enterprise_branch"

_NET_ENV_SPECS: dict[str, NetEnvSpec] = {
    "dc_clos": NetEnvSpec(
        lab_name="dc_clos",
        module="nika.net_env.dc_clos.lab",
        class_name="DCClos",
        coverage_major=True,
        device_profiles={
            profile: BackendEnvBinding(
                module="nika.net_env.dc_clos.lab", class_name="DCClos"
            )
            for profile in ("iosxr", "routeros")
        },
        tags=(
            "arp",
            "link",
            "mac",
            "bgp",
            "icmp",
            "frr",
            "pc",
            "dns",
            "http",
            "dc_clos",
            "forwarding_device",
        ),
        supported_backends=("kathara", "containerlab"),
        backend_bindings={
            "containerlab": BackendEnvBinding(
                module="nika.net_env.dc_clos.containerlab",
                class_name="ContainerlabDCClos",
            ),
        },
        containerlab_device_profiles=("nokia_srlinux", "sonic"),
        topo_size=["s", "m", "l"],
    ),
    "campus_lan": NetEnvSpec(
        lab_name="campus_lan",
        module="nika.net_env.campus_lan.lab",
        class_name="CampusLan",
        family="campus",
        coverage_major=True,
        device_profiles={
            profile: BackendEnvBinding(
                module="nika.net_env.campus_lan.lab", class_name="CampusLan"
            )
            for profile in ("iosxr", "routeros")
        },
        tags=(
            "arp",
            "link",
            "web",
            "icmp",
            "frr",
            "dns",
            "ospf",
            "dhcp",
            "pc",
            "mac",
            "http",
            "load_balancer",
            "forwarding_device",
        ),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
    "enterprise_branch": NetEnvSpec(
        nominal_path_rtt_ms=4 * UNDERLAY_ONE_WAY_DELAY_MS,
        lab_name="enterprise_branch",
        module="nika.net_env.enterprise_branch.lab",
        class_name="EnterpriseBranch",
        coverage_major=True,
        device_profiles={
            profile: BackendEnvBinding(
                module="nika.net_env.enterprise_branch.lab",
                class_name="EnterpriseBranch",
            )
            for profile in ("iosxr", "routeros")
        },
        tags=(
            "arp",
            "link",
            "mac",
            "icmp",
            "frr",
            "bgp",
            "pc",
            "http",
            "vpn",
            "nat",
            "forwarding_device",
        ),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
    "sdn_l3_clos": NetEnvSpec(
        lab_name="sdn_l3_clos",
        module="nika.net_env.sdn_l3_clos.l3_clos_topo",
        class_name="SDNL3Clos",
        family="sdn",
        coverage_major=True,
        tags=("link", "sdn", "pc", "mac", "arp", "icmp", "http", "forwarding_device"),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
    "p4_dc_fabric": NetEnvSpec(
        lab_name="p4_dc_fabric",
        module="nika.net_env.p4_dc_fabric.lab",
        class_name="P4DcFabric",
        family="p4",
        coverage_major=True,
        tags=("link", "pc", "p4", "p4_runtime", "mac", "arp", "icmp", "http"),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
    "p4_dc_gateway": NetEnvSpec(
        lab_name="p4_dc_gateway",
        module="nika.net_env.p4_dc_gateway.lab",
        class_name="P4DcGateway",
        family="p4",
        coverage_major=True,
        tags=(
            "link",
            "pc",
            "p4",
            "p4_runtime",
            "mac",
            "arp",
            "icmp",
            "http",
            "int",
            "telemetry",
            "flow_tracking",
            "ecn",
            "queue",
            "l4_load_balancer",
        ),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
    "iosxr_simple_bgp": NetEnvSpec(
        lab_name="iosxr_simple_bgp",
        module="nika.net_env.iosxr_simple_bgp.lab",
        class_name="IosXrSimpleBGP",
        heavy_lab=True,
        benchmark_excluded=True,
        licensed_images=True,
        tags=("arp", "link", "bgp", "icmp", "iosxr", "pc"),
        supported_backends=("kathara",),
    ),
    "routeros_simple_bgp": NetEnvSpec(
        lab_name="routeros_simple_bgp",
        module="nika.net_env.routeros_simple_bgp.lab",
        class_name="RouterOsSimpleBGP",
        licensed_images=True,
        tags=("arp", "link", "bgp", "icmp", "routeros", "pc"),
        supported_backends=("kathara",),
    ),
    "isp_abilene_ebgp_rtbh": NetEnvSpec(
        lab_name="isp_abilene_ebgp_rtbh",
        module="nika.net_env.isp.specials.rtbh",
        class_name="IspAbileneEbgpRtbh",
        family="isp",
        coverage_major=True,
        tags=(
            "isp",
            "sndlib",
            "frr",
            "ospf",
            "bgp",
            "ebgp",
            "rtbh",
            "igp",
            "link",
            "icmp",
        ),
        supported_backends=("kathara",),
        topo_size="s",
        deploy_defaults={"topo": "abilene", "scenario_id": "isp_abilene_ebgp_rtbh"},
    ),
    "isp_dfn-bwin_ebgp_rtbh": NetEnvSpec(
        lab_name="isp_dfn-bwin_ebgp_rtbh",
        module="nika.net_env.isp.specials.rtbh",
        class_name="IspDfnBwinEbgpRtbh",
        family="isp",
        tags=(
            "isp",
            "sndlib",
            "frr",
            "ospf",
            "bgp",
            "ebgp",
            "rtbh",
            "igp",
            "link",
            "icmp",
        ),
        supported_backends=("kathara",),
        topo_size="s",
        deploy_defaults={
            "topo": "dfn-bwin",
            "scenario_id": "isp_dfn-bwin_ebgp_rtbh",
        },
    ),
    "isp_abilene_ebgp_rpki": NetEnvSpec(
        lab_name="isp_abilene_ebgp_rpki",
        module="nika.net_env.isp.specials.rpki",
        class_name="IspAbileneEbgpRpki",
        family="isp",
        coverage_major=True,
        tags=(
            "isp",
            "sndlib",
            "frr",
            "ospf",
            "bgp",
            "ebgp",
            "rpki",
            "igp",
            "link",
            "icmp",
        ),
        supported_backends=("kathara",),
        topo_size="s",
        deploy_defaults={"topo": "abilene", "scenario_id": "isp_abilene_ebgp_rpki"},
    ),
    "isp_geant_ebgp_rpki": NetEnvSpec(
        lab_name="isp_geant_ebgp_rpki",
        module="nika.net_env.isp.specials.rpki",
        class_name="IspGeantEbgpRpki",
        family="isp",
        tags=(
            "isp",
            "sndlib",
            "frr",
            "ospf",
            "bgp",
            "ebgp",
            "rpki",
            "igp",
            "link",
            "icmp",
        ),
        supported_backends=("kathara",),
        topo_size="m",
        deploy_defaults={"topo": "geant", "scenario_id": "isp_geant_ebgp_rpki"},
    ),
    "min3clos": NetEnvSpec(
        lab_name="min3clos",
        module="nika.net_env.min3clos.lab",
        class_name="ContainerlabMin3Clos",
        family="srl_clos",
        coverage_major=True,
        tags=(
            "clos",
            "srl",
            "bgp",
            "link",
            "containerlab",
            "fabric",
            "forwarding_device",
            "arp",
        ),
        supported_backends=("containerlab",),
        containerlab_device_profiles=("nokia_srlinux", "sonic"),
        topo_size=5,
    ),
    "k8s_lab": NetEnvSpec(
        lab_name="k8s_lab",
        module="nika.net_env.k8s_lab.lab",
        class_name="K8sFatTreeBGP",
        family="kubernetes",
        heavy_lab=True,
        coverage_major=True,
        k8s_image_cache=True,
        tags=(
            "kubernetes",
            "k3s",
            "k8s_control_plane",
            "k8s_workload",
            "ingress",
            "metallb",
            "coredns",
            "kube_proxy",
            "k8s_storage",
            "network_policy",
            "fat-tree",
            "bgp",
            "frr",
            "link",
            "pc",
            "icmp",
            "arp",
            "mac",
        ),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
        deploy_defaults={"topo_size": "m"},
    ),
    "llmd_lab": NetEnvSpec(
        lab_name="llmd_lab",
        module="nika.net_env.llmd_lab.lab",
        class_name="LLMDInferenceCluster",
        family="llm_serving",
        heavy_lab=True,
        coverage_major=True,
        k8s_image_cache=True,
        tags=(
            "kubernetes",
            "k3s",
            "k8s_control_plane",
            "metallb",
            "coredns",
            "kube_proxy",
            "network_policy",
            "llm",
            "inference",
            "link",
            "pc",
            "http",
            "icmp",
            "arp",
            "mac",
        ),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
        deploy_defaults={"topo_size": "m"},
    ),
}

# Representative base topologies used for protocol-variant coverage columns.
# Other SNDlib ``isp_<topo>`` IDs are omitted from the matrix (same capability
# surface); named specials still appear as their own columns. The
# representative topologies are also the major ISP scenarios.
_ISP_COVERAGE_SCENARIOS: tuple[str, ...] = (
    "isp_abilene",
    "isp_france",
    "isp_pioro40",
)

# Flattened SNDlib ISP topologies: one scenario ID per graph (shared Isp class).
for _topo_name in SNDLIB_TOPOLOGY_NAMES:
    _scenario_id = f"isp_{_topo_name}"
    _NET_ENV_SPECS[_scenario_id] = NetEnvSpec(
        lab_name=_scenario_id,
        module="nika.net_env.isp.kathara.lab",
        class_name="Isp",
        tags=_ISP_BASE_TAGS,
        supported_backends=("kathara", "containerlab"),
        topo_size=isp_topology_size(_topo_name),
        backend_bindings=_ISP_BACKEND_BINDINGS,
        device_profiles=_ISP_DEVICE_PROFILES,
        deploy_defaults={"topo": _topo_name, "scenario_id": _scenario_id},
        family="isp",
        coverage_major=_scenario_id in _ISP_COVERAGE_SCENARIOS,
    )

# Topology Zoo ISP topologies share the Isp class but run on Kathara/FRR only
# and stay out of benchmark generation (no demand matrix).
_ISP_ZOO_TAGS: tuple[str, ...] = (
    "isp",
    "topology_zoo",
    "frr",
    "isis",
    "ospf",
    "bgp",
    "igp",
    "link",
    "icmp",
)
for _topo_name in ZOO_TOPOLOGY_NAMES:
    _scenario_id = f"isp_{_topo_name}"
    _NET_ENV_SPECS[_scenario_id] = NetEnvSpec(
        lab_name=_scenario_id,
        module="nika.net_env.isp.kathara.lab",
        class_name="Isp",
        tags=_ISP_ZOO_TAGS,
        supported_backends=("kathara",),
        topo_size=isp_topology_size(_topo_name),
        device_profiles=_ISP_DEVICE_PROFILES,
        deploy_defaults={"topo": _topo_name, "scenario_id": _scenario_id},
        family="isp",
        benchmark_excluded=True,
    )
del _topo_name, _scenario_id

_CLASS_CACHE: dict[tuple[str, str], type[NetworkEnvBase]] = {}


_LEGACY_010_SPECS: dict[str, NetEnvSpec] | None = None


def legacy_010_specs() -> dict[str, NetEnvSpec]:
    """Original 0.1.0 labs; resolvable by ID but never listed."""
    global _LEGACY_010_SPECS
    if _LEGACY_010_SPECS is None:
        from nika.net_env.compat.v010 import scenario_specs

        _LEGACY_010_SPECS = scenario_specs()
    return _LEGACY_010_SPECS


def resolve_scenario_id(scenario_name: str) -> str:
    """Validate and return a registered canonical scenario ID."""
    if scenario_name in _NET_ENV_SPECS or scenario_name in legacy_010_specs():
        return scenario_name
    raise ValueError(f"Network environment '{scenario_name}' not found in the pool.")


def is_enterprise_branch_scenario(scenario_name: str) -> bool:
    return resolve_scenario_id(scenario_name) == ENTERPRISE_BRANCH_SCENARIO


def _require_scenario(scenario_name: str) -> NetEnvSpec:
    canonical = resolve_scenario_id(scenario_name)
    return _NET_ENV_SPECS.get(canonical) or legacy_010_specs()[canonical]


def _load_net_env_class(scenario_name: str, *, backend: str) -> type[NetworkEnvBase]:
    canonical = resolve_scenario_id(scenario_name)
    cache_key = (canonical, backend)
    if cache_key in _CLASS_CACHE:
        return _CLASS_CACHE[cache_key]
    spec = _require_scenario(canonical)
    binding = spec.binding_for(backend)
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


def scenario_family(scenario_name: str) -> str:
    """Return the release split-coverage family of ``scenario_name``.

    Unregistered scenario IDs (e.g. rows of an older release) are their own family.
    """
    try:
        spec = _require_scenario(scenario_name)
    except (KeyError, ValueError):
        return scenario_name
    return spec.family or spec.lab_name


# Deploy variants shown as coverage-matrix columns for representative ISP configs.
ISP_COVERAGE_CONFIGS: tuple[str, ...] = (
    "isis",
    "ospf",
    "ibgp_rr",
    "ebgp",
)

_ISP_COVERAGE_BASE_TAGS: frozenset[str] = frozenset(
    {"isp", "sndlib", "frr", "igp", "link", "icmp"}
)


def parse_column(column: str) -> tuple[str, str | None]:
    """Return ``(scenario, config)`` for a coverage column id."""
    if "/" in column:
        scenario, _, config = column.partition("/")
        return scenario, config
    return column, None


def coverage_columns() -> list[str]:
    """Stable ordered list of coverage-matrix column ids."""
    from nika.net_env.isp.identity import is_isp_base_topology

    columns: list[str] = []
    for name in sorted(list_all_net_envs()):
        if name in _ISP_COVERAGE_SCENARIOS:
            columns.extend(f"{name}/{cfg}" for cfg in ISP_COVERAGE_CONFIGS)
        elif is_isp_base_topology(name):
            continue
        else:
            columns.append(name)
    return columns


def effective_tags(column: str) -> frozenset[str]:
    """Tags exposed by one deployed scenario config (not class-level unions)."""
    scenario, config = parse_column(column)
    if scenario in _ISP_COVERAGE_SCENARIOS and config is not None:
        if config == "isis":
            return _ISP_COVERAGE_BASE_TAGS | frozenset({"isis"})
        if config == "ospf":
            return _ISP_COVERAGE_BASE_TAGS | frozenset({"ospf"})
        if config == "ibgp_rr":
            return _ISP_COVERAGE_BASE_TAGS | frozenset({"isis", "bgp"})
        if config == "ebgp":
            return _ISP_COVERAGE_BASE_TAGS | frozenset({"ospf", "bgp", "ebgp"})
        raise ValueError(f"Unknown isp config {config!r} for {scenario!r}")
    return frozenset(scenario_tags(scenario))


def isp_deployment_has_profiles(
    scenario: str,
    *,
    bgp_mode: str | None,
    backend: str | None = None,
    device_profile: str | None = None,
) -> bool:
    """Whether one ISP deployment carries the eBGP security profiles.

    Kathara FRR eBGP deployments of base ISP graphs carry RPKI/ROV.
    """
    from nika.net_env.isp.identity import is_isp_base_topology

    return (
        is_isp_base_topology(scenario)
        and bgp_mode == "ebgp"
        and (backend or "kathara") == "kathara"
        and device_profile in (None, "", "frr")
    )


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
    spec = _require_scenario(scenario_name)
    binding = (spec.device_profiles or {}).get(device_profile or "")
    if binding is None:
        binding = spec.binding_for(spec.supported_backends[0])
    cls = getattr(import_module(binding.module), binding.class_name)
    return cls.path_rate_limit_kbps(device_profile)


def scenario_baseline_traffic(
    scenario_name: str, device_profile: str | None = None
) -> dict:
    """Background traffic profile every generated case of the scenario runs.

    See ``NetworkEnvBase.BASELINE_TRAFFIC``.
    """
    spec = _require_scenario(scenario_name)
    binding = (spec.device_profiles or {}).get(device_profile or "")
    if binding is None:
        binding = spec.binding_for(spec.supported_backends[0])
    return dict(
        getattr(import_module(binding.module), binding.class_name).BASELINE_TRAFFIC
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
    binding = (_require_scenario(scenario_name).device_profiles or {})[profile]
    cls = getattr(import_module(binding.module), binding.class_name)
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
    environment_release: str | None = None,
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
    cls = _load_net_env_class(canonical, backend=resolved)
    spec = _require_scenario(canonical)
    # An explicit ``topo_size=None`` means "unspecified" and keeps the default.
    if kwargs.get("topo_size", ...) is None:
        kwargs.pop("topo_size")
    merged: dict[str, Any] = {**(spec.deploy_defaults or {}), **kwargs}
    native = (spec.device_profiles or {}).get(merged.get("device_profile"))
    if resolved == "kathara" and native is not None:
        cls = getattr(import_module(native.module), native.class_name)
    from nika.net_env.compat import release_environment_class

    cls = release_environment_class(canonical, environment_release, cls)
    lab_name = merged.pop("lab_name", None)
    topology_file = merged.pop("topology_file", None)
    runtime_workdir = merged.pop("runtime_workdir", None)
    routing_configs = merged.pop("routing_configs", None)
    # Many Kathara lab ``__init__`` signatures omit ``backend`` (and ``**kwargs``).
    # Pass it only when accepted; always assign afterward so ``instance.backend``
    # matches the resolved runtime backend.
    init_params = inspect.signature(cls.__init__).parameters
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
        raise ValueError("Topology size must be one of: s, m, l.")
    if scenario_requires_topo_size(scenario_name):
        if size is None:
            raise ValueError(
                f"Scenario '{scenario_name}' requires -s/--size (s, m, or l)."
            )
    elif size is not None:
        raise ValueError(
            f"Scenario '{scenario_name}' does not use topology sizes; omit -s/--size."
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
            else _load_net_env_class(scenario_name, backend=backend)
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
