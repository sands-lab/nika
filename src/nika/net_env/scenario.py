"""Import-safe scenario declarations for the environment registry."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from nika.net_env.capabilities import CAP_K8S_IMAGE_CACHE
from nika.net_env.deploy_options import PROTOCOL_KEYS, UNSET, provided_options
from nika.platforms.registry import normalize_device_profile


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
    # Fixed multi-service cluster whose Dev/Test split isolation compares fault
    # components rather than distinct network variants.
    fixed_cluster: bool = False
    # Scenario-level capability tags declared for failure compatibility and setup.
    capabilities: frozenset[str] = frozenset()
    # Additional capability tags scoped to individual ``coverage_variants`` keys.
    variant_capabilities: Mapping[str, frozenset[str]] | None = None
    # Scenario-local Dockerfiles mapped by image reference to paths relative to the
    # ``nika`` package root (resolved with ``pkg_path(...)``, e.g.
    # ``"net_env/isp/rpki/Dockerfile.routinator"``).
    image_dockerfiles: Mapping[str, str] | None = None
    # Default Firecracker VM sizing for labs that outgrow the global
    # ``vm_memory`` / ``vm_cpus`` defaults (configured overrides take precedence).
    vm_memory: str | None = None
    vm_cpus: int | None = None
    # Persisted ``scenario_params`` keys that record benchmark metadata rather
    # than constructor kwargs when rebuilding a session's network environment.
    session_metadata_params: tuple[str, ...] = ()
    # Native router profiles selected with ``device_profile`` on Kathara. Each
    # binding names the class that deploys the same scenario on that platform;
    # the scenario default remains the class bound above.
    device_profiles: Mapping[str, BackendEnvBinding] | None = None
    # Router platforms a Containerlab scenario runs with ``device_profile``;
    # the first is the default.
    containerlab_device_profiles: tuple[str, ...] = ()
    # Designed unloaded RTT of the benchmark WAN flow, when specified.
    nominal_path_rtt_ms: float | None = None

    # Equal priorities preserve directory order and each module’s declaration order.
    catalog_order: int = 1000
    # Coverage columns and their deployed tags. An empty mapping omits the lab.
    coverage_variants: Mapping[str, tuple[str, ...]] | None = None

    # Tasks choose the IGP and BGP mode of a deployment, or the scenario fixes
    # them. Both are False where routing protocols are part of the lab design.
    selectable_protocols: ClassVar[bool] = False
    fixed_protocols: ClassVar[bool] = False

    @property
    def k8s_image_cache(self) -> bool:
        """Whether this scenario host-caches and sideloads k3s workload images."""
        return CAP_K8S_IMAGE_CACHE in self.capabilities

    def effective_capabilities(self, config: str | None = None) -> frozenset[str]:
        """Declared capability tags for the scenario or one coverage variant."""
        if not self.variant_capabilities:
            return self.capabilities
        if config is not None:
            return self.capabilities | self.variant_capabilities.get(
                config, frozenset()
            )
        combined = set(self.capabilities)
        for caps in self.variant_capabilities.values():
            combined.update(caps)
        return frozenset(combined)

    @property
    def topology(self) -> str | None:
        """Catalog topology named by the scenario ID, which also fixes its size."""
        return (self.deploy_defaults or {}).get("topo")

    @property
    def environment(self) -> str:
        """Capability surface: scenarios with selectable protocols share their family's."""
        if self.selectable_protocols:
            return self.family or self.lab_name
        return self.lab_name

    def resolve_task_options(
        self,
        options: dict[str, Any],
        *,
        topo_size: str,
        failure: str,
        failure_tags: set[str],
        required_protocols: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Validate a task's deploy options and fill in the scenario's defaults.

        By default a scenario selects only a router platform.
        """
        provided = provided_options(options)
        native = self._native_profile_option(provided)
        if native is not None:
            return native
        if any(value is not None for value in provided.values()):
            raise ValueError(
                f"Scenario {self.lab_name!r} does not accept topo/igp/bgp_mode/rpki/"
                f"backend/device_profile fields "
                f"(got {', '.join(f'{k}={v!r}' for k, v in provided.items())})."
            )
        return None

    def resolve_start_options(
        self,
        options: dict[str, Any],
        *,
        device_profile: str | None,
        backend: str | None,
    ) -> dict[str, Any]:
        """Validate ``nika env run`` options; return the lab's constructor kwargs."""
        scenario = self.lab_name
        profile = (
            None
            if device_profile in UNSET
            else normalize_device_profile(device_profile)
        )
        native = tuple(sorted(self.device_profiles or {}))
        containerlab = self.containerlab_device_profiles
        if any(value is not None for value in options.values()):
            raise ValueError(
                f"Scenario '{scenario}' does not accept --topo/--igp/"
                "--metric-strategy/--constant-metric/--bgp-mode/--rpki; those "
                "flags are only valid for ISP topology scenarios (e.g. isp_<topology>)."
            )
        if (
            containerlab
            and self.resolve_backend(backend=backend, default_when_ambiguous="kathara")
            == "containerlab"
        ):
            if profile not in (None, *containerlab):
                raise ValueError(
                    f"Scenario '{scenario}' does not support device_profile="
                    f"{profile!r}; supported: {', '.join(containerlab)}."
                )
            return {} if profile is None else {"device_profile": str(profile)}
        if profile not in (None, "frr", *native):
            raise ValueError(
                f"Scenario '{scenario}' does not support device_profile="
                f"{profile!r}; supported: {', '.join(('frr', *native))}."
            )
        # Native profiles deploy on Kathara; frr keeps the scenario default.
        if profile in native:
            self.resolve_backend(backend=backend or "kathara")
            if (backend or "kathara") != "kathara":
                raise ValueError(f"device_profile={profile!r} requires Kathara")
            return {"device_profile": str(profile)}
        return {}

    def _native_profile_option(self, provided: dict[str, Any]) -> dict[str, str] | None:
        """Return the options that select a declared router platform.

        Environments that declare ``device_profiles`` accept one of them (on
        Kathara), and Containerlab-only environments one of their
        ``containerlab_device_profiles``, as their only deployment option.
        Returns ``None`` otherwise.
        """
        profile = provided["device_profile"]
        if profile is None or provided["topo"] is not None:
            return None
        if any(provided[key] is not None for key in PROTOCOL_KEYS):
            return None
        profile = profile.strip().lower()
        if profile in self.containerlab_device_profiles:
            if provided["backend"] not in (None, "containerlab"):
                raise ValueError(
                    f"device_profile={profile!r} requires backend containerlab."
                )
            # Labs that also run on Kathara need the backend to select Containerlab.
            if "kathara" in self.supported_backends:
                return {"backend": "containerlab", "device_profile": profile}
            return {"device_profile": profile}
        if profile not in (self.device_profiles or {}):
            return None
        if provided["backend"] not in (None, "kathara"):
            raise ValueError(f"device_profile={profile!r} requires backend kathara.")
        return {"device_profile": profile}

    def resolve_backend(
        self, backend: str | None = None, default_when_ambiguous: str | None = None
    ) -> str:
        """Resolve the lab backend; see ``resolve_scenario_backend``."""
        supported = self.supported_backends
        if backend is not None:
            if backend not in supported:
                raise ValueError(
                    f"Scenario '{self.lab_name}' does not support backend '{backend}'. "
                    f"Supported: {', '.join(supported)}"
                )
            return str(backend)
        if len(supported) == 1:
            return str(supported[0])
        if default_when_ambiguous in supported:
            return str(default_when_ambiguous)
        raise ValueError(
            f"Scenario '{self.lab_name}' supports multiple backends "
            f"({', '.join(supported)}); pass --backend (CLI) or set backend in case YAML / API."
        )

    def containerlab_router_count(self) -> int | None:
        """Routers of a Containerlab deployment, where the choice of case depends on it."""
        return None

    def binding_for(self, backend: str) -> BackendEnvBinding:
        if backend not in self.supported_backends:
            raise ValueError(
                f"Scenario '{self.lab_name}' does not support backend '{backend}'. "
                f"Supported: {', '.join(self.supported_backends)}"
            )
        if self.backend_bindings and backend in self.backend_bindings:
            return self.backend_bindings[backend]
        return BackendEnvBinding(module=self.module, class_name=self.class_name)

    def benchmark_platforms(self) -> tuple[str, ...]:
        """Additional platforms a failure may support beyond the default."""
        return (*sorted(self.device_profiles or {}), *self.containerlab_device_profiles)

    def benchmark_variants(
        self, failure_cls: type | None, native_profiles: list[str]
    ) -> Iterator[dict[str, Any] | None]:
        """Eligible deployment options for one size, or healthy options without a failure."""
        variants = [None] + [{"device_profile": profile} for profile in native_profiles]
        platforms = self.containerlab_device_profiles
        if "kathara" in self.supported_backends:
            # Default devices on a second backend still need explicit rows.
            variants.extend(
                {"backend": "containerlab", "device_profile": profile}
                for profile in platforms
            )
        else:
            variants.extend({"device_profile": profile} for profile in platforms[1:])
        for options in variants:
            if failure_cls is None or failure_cls.is_compatible(
                self.lab_name,
                (options or {}).get("device_profile"),
                backend=(options or {}).get("backend"),
            ):
                yield options
