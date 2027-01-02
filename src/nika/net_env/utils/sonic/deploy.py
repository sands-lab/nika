"""Containerlab deploy flow shared by labs that can run SONiC routers."""

from __future__ import annotations

from nika.net_env.base import NetworkEnvBase
from nika.net_env.utils.sonic.common import activate_sonic_routers, ensure_sonic_image
from nika.net_env.utils.sonic.render import SonicRouter
from nika.utils.dependencies import require_gnmic


class SonicDeployMixin(NetworkEnvBase):
    """Deploys a Containerlab lab and starts its SONiC or gNMI-managed routers.

    List it before ``ContainerlabNetworkEnv`` in a lab's bases.
    """

    device_profile: str
    sonic: bool

    @property
    def sonic_routers(self) -> dict[str, SonicRouter]:
        raise NotImplementedError

    def _run_setup(self) -> None:
        raise NotImplementedError

    def _wait_for_gnmi(self) -> None:
        raise NotImplementedError

    def batfish_snapshot(self, contract, root, *, runtime=None, expectations=None):
        if (
            runtime is not None
            or self.device_profile != "sonic"
            or not hasattr(self, "sonic_routers")
        ):
            return None
        from nika.validation.batfish.sonic import build_sonic_snapshot

        return build_sonic_snapshot(self, contract, root)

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
                self.get_runtime(),
                {name: r.daemons for name, r in self.sonic_routers.items()},
            )
        else:
            self._wait_for_gnmi()
        self._run_setup()
