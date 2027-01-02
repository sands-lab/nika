"""Shared base class for Kubernetes (k3s) lab scenarios."""

from __future__ import annotations

from typing import ClassVar

from nika.config import runtime_dir
from nika.net_env.utils.k8s_traffic_pods import K8sTrafficPods
from nika.runtime.spec import NodeRole


class K8sLabBase(K8sTrafficPods):
    """Lifecycle and image-caching base for k3s-backed scenarios."""

    # In-cluster images cached as tars and sideloaded into k3s.
    K8S_WORKLOAD_IMAGES: ClassVar[tuple[str, ...]] = ()
    # Cluster nodes and hosts connect to Kathara bridge links without a learning switch.
    L2_CAPABILITIES = frozenset({"arp-broadcast"})

    @classmethod
    def prepare_k8s_image_cache(cls) -> None:
        """Stage extra host-side artifacts when the k8s image cache is filled."""

    def prepare_runtime_files(self) -> None:
        lab_name = self.name
        if not lab_name:
            raise ValueError("Lab name is required before deploy.")
        self.runtime_workdir = runtime_dir() / "kathara" / lab_name
        self.runtime_workdir.mkdir(parents=True, exist_ok=True)

    def deploy(self) -> None:
        if self.LAB_NAME:
            from nika.net_env.utils.k8s_workload_cache import cache_scenario

            cache_scenario(self.LAB_NAME)
        super().deploy()

    def seal_baseline(self) -> None:
        """Seal the baseline and clear the Warning events left by bootstrap.

        Image pulls, rollouts, and readiness probes during start-up log
        transient warnings that a long-running cluster would have aged out.
        Events recorded after this point, including the fault's, stay visible.
        """
        super().seal_baseline()
        runtime = self.get_runtime()
        for node in self.k3s_controllers():
            runtime.exec(
                node,
                "kubectl --request-timeout=30s delete events -A "
                "--field-selector type=Warning >/dev/null 2>&1 || true",
                timeout=45,
            )

    def k3s_controllers(self) -> list[str]:
        """Nodes declared as the k3s control plane."""
        return sorted(
            name
            for name, identity in self.machine_identities.items()
            if identity.role == NodeRole.CONTROLLER and "k3s" in identity.capabilities
        )

    def preload_workload_images(self) -> None:
        """Import cached in-cluster images into k3s nodes when a cache is present."""
        from nika.net_env.utils.k8s_workload_cache import preload_workload_images

        preload_workload_images(self)

    def on_deployed(self) -> None:
        from nika.utils.logger import log_error_event

        try:
            self.preload_workload_images()
        except Exception as exc:
            log_error_event(
                "env_preload_failed",
                f"Workload image preload failed for {self.LAB_NAME} ({self.name}): {exc}",
                scenario=self.LAB_NAME,
                lab_name=self.name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise
        try:
            self.sync_client_hosts()
        except Exception as exc:  # noqa: BLE001 - hosts sync retries during verify
            log_error_event(
                "env_sync_hosts_failed",
                f"Client hosts sync failed for {self.LAB_NAME} ({self.name}): {exc}",
                scenario=self.LAB_NAME,
                lab_name=self.name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
