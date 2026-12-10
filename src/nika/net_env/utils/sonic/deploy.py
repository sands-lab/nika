"""Containerlab deploy flow shared by labs that can run SONiC routers."""

from __future__ import annotations

from nika.net_env.utils.sonic.common import activate_sonic_routers, ensure_sonic_image
from nika.utils.dependencies import require_gnmic


class SonicDeployMixin:
    """Deploys a Containerlab lab and starts its SONiC or gNMI-managed routers.

    List it before ``ContainerlabNetworkEnv`` in a lab's bases.
    """

    def deploy(self) -> None:
        if self.sonic:
            ensure_sonic_image()
        else:
            require_gnmic()
        self._ensure_docker_images()
        already_existed = self.lab_exists()
        super().deploy()
        if already_existed:
            return
        if self.sonic:
            activate_sonic_routers(
                self._build_runtime(),
                {name: r.daemons for name, r in self.sonic_routers.items()},
            )
        else:
            self._wait_for_gnmi()
        self._run_setup()
