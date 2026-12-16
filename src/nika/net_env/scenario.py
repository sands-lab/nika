"""Import-safe scenario declarations for the environment registry."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any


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
    # Fixed multi-service cluster whose Dev/Test split isolation compares fault
    # components rather than distinct network variants.
    fixed_cluster: bool = False
    # Coverage columns where Linux IP forwarding can emit ICMP Fragmentation
    # Needed. ``True`` enables the scenario's own column; a tuple names eligible
    # ``coverage_variants`` keys.
    linux_pmtu: bool | tuple[str, ...] = False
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
