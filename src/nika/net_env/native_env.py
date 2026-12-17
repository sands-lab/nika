"""Apply native router profiles to Kathara environments."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import ClassVar

from nika.net_env import native_routers
from nika.net_env.base import NetworkEnvBase
from nika.platforms.registry import require_platform


class NativeRouterEnv(NetworkEnvBase):
    """Mixin for environments whose routers may run native router profiles."""

    # profile -> roles whose routers that profile may replace
    NATIVE_PROFILE_ROLES: ClassVar[Mapping[str, frozenset[str]]] = MappingProxyType({})
    # profile -> supported topology sizes (all sizes when absent)
    NATIVE_PROFILE_SIZES: ClassVar[Mapping[str, tuple[str, ...]]] = MappingProxyType({})
    device_profile: str = "frr"
    native_routers: Mapping[str, str] = MappingProxyType({})
    native_netns_commands: Mapping[str, tuple[str, ...]] = MappingProxyType({})
    # router -> (FRR configuration, Linux startup) it was converted from
    native_sources: Mapping[str, tuple[str, str]] = MappingProxyType({})

    def router_roles(self) -> Mapping[str, Sequence[str]]:
        """Return router names by role for profile eligibility."""
        raise NotImplementedError

    def apply_device_profile(self, profile: str | None) -> None:
        """Convert the routers of the eligible roles to ``profile``."""
        if profile in (None, "frr"):
            return
        roles = self.NATIVE_PROFILE_ROLES.get(profile)
        if not roles:
            raise ValueError(
                f"{self.LAB_NAME} does not support device_profile={profile!r}"
            )
        sizes = self.NATIVE_PROFILE_SIZES.get(profile)
        size = getattr(self, "topo_size", None)
        if sizes and size not in sizes:
            raise ValueError(
                f"{self.LAB_NAME} with device_profile={profile} supports size "
                f"{', '.join(sizes)} only; size {size!r} has "
                f"{len(self._eligible(roles))} eligible routers."
            )
        # Solved parameters are already bound into the FRR sketch; the
        # platform translates them with the rest of each router's design.
        platform = native_routers.native_platform(profile)
        names = self._eligible(roles)
        # Keep each converted router's FRR design: completion, configuration
        # generators and comparisons read the same sketch as the FRR deployment.
        self.native_sources = MappingProxyType(
            {
                name: (
                    self.require_lab().machines[name].fs.readtext("etc/frr/frr.conf"),
                    self.require_lab().fs.readtext(f"{name}.startup"),
                )
                for name in names
            }
        )
        conversion = platform.convert(self, names)
        self.deployment_configs = conversion.configs
        self.native_netns_commands = MappingProxyType(conversion.netns_commands)
        self.device_profile = profile
        self.native_routers = MappingProxyType(dict.fromkeys(names, profile))
        # Native routers boot and apply configuration in minutes.
        verify_wait = require_platform(profile).verify_max_wait_sec or 0
        self.VERIFY_MAX_WAIT_SEC = max(
            getattr(self, "VERIFY_MAX_WAIT_SEC", 0), verify_wait
        )
        self.VERIFY_RETRY_DELAY_SEC = 10
        self.desc = (
            f"{self.desc} Routers in roles {', '.join(sorted(roles))} run "
            f"{profile}; other nodes run FRR/Linux."
        )

    def _eligible(self, roles) -> tuple[str, ...]:
        by_role = self.router_roles()
        return tuple(sorted({name for role in roles for name in by_role.get(role, ())}))

    def native_lab_memory(self) -> int | None:
        """Estimated bytes the lab needs; ``None`` without native routers."""
        if not self.native_routers:
            return None
        from nika.net_env.utils.native_admission import native_lab_memory

        routers = len(self.native_routers)
        return native_lab_memory(
            routers=routers,
            per_router=require_platform(self.device_profile).router_memory_bytes,
            hosts=len(self.require_lab().machines) - routers,
        )

    def deploy(self):
        if self.native_routers:
            native_routers.native_platform(self.device_profile).check_deployable(self)
        super().deploy()
        for node, commands in self.native_netns_commands.items():
            run_in_network_namespace(self, node, commands)


def run_in_network_namespace(env, node: str, commands: Sequence[str]) -> None:
    """Run Linux commands in a Kathara node's network namespace.

    A short-lived NIKA helper container joins the node's namespace, so images
    without these tools (for example ``tc`` in XRd) keep their link setup.
    """
    from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
    from nika.runtime.shared.containers import docker_client

    container = env.get_runtime().get_container(node)
    docker_client().containers.run(
        nika_image("base"),
        ["/bin/sh", "-ec", "\n".join(commands)],
        network_mode=f"container:{container.id}",
        cap_add=["NET_ADMIN"],
        remove=True,
    )
