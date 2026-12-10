"""FRR router writing and startup verification shared by the Clos lab classes."""

from __future__ import annotations

from nika.config import pkg_path


class ClosFrrLabMixin:
    """Methods shared by ``dc_clos`` and the published ``compat`` Clos lab.

    Subclasses set ``FRR_TEMPLATE`` to their own ``frr.conf`` template.
    """

    FRR_TEMPLATE: str

    def _write_frr_router(self, router_meta, *, network: str) -> None:
        router_meta.machine.create_file_from_path(
            str(pkg_path("net_env/utils/kathara/bgp/daemons")), "/etc/frr/daemons"
        )
        router_meta.machine.create_file_from_path(
            str(pkg_path("net_env/utils/kathara/bgp/vtysh.conf")),
            "/etc/frr/vtysh.conf",
        )
        router_meta.design.router_id = router_meta.router_id
        router_meta.frr_config = self.FRR_TEMPLATE.format(
            hostname=router_meta.name,
            AS_number=router_meta.AS_number,
            router_id=router_meta.router_id,
            network=network,
            neighbor_add_configs=" ".join(router_meta.frr_neighbor_configs),
        )
        router_meta.machine.create_file_from_string(
            router_meta.frr_config, "/etc/frr/frr.conf"
        )
        router_meta.cmd_list.append("service frr start")
        self.lab.create_file_from_list(
            router_meta.cmd_list,
            f"{router_meta.machine.name}.startup",
        )

    def startup_verify_lab(self) -> dict:
        if self.native_routers:
            # Native routers may defer route selection after sessions
            # establish, so readiness also requires the services.
            return self.verify_lab()
        from nika.net_env.dc_clos.verify import verify_dc_clos_lab_startup

        return verify_dc_clos_lab_startup(
            self._build_runtime(),
            scenario_name=self.LAB_NAME,
            nodes=tuple(self.lab.machines),
            bgp_neighbors=self.bgp_neighbors,
            client_addresses=self.client_addresses,
        )
