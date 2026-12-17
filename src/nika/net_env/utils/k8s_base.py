"""Shared base class for Kubernetes (k3s) lab scenarios."""

from __future__ import annotations

from typing import ClassVar

from nika.config import runtime_dir
from nika.net_env.utils.k8s_traffic_pods import K8sTrafficPods


class K8sLabBase(K8sTrafficPods):
    """Lifecycle and image-caching base for k3s-backed scenarios."""

    # In-cluster images cached as tars and sideloaded into k3s.
    K8S_WORKLOAD_IMAGES: ClassVar[tuple[str, ...]] = ()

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
