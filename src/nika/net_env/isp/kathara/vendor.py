"""Native ISP deployments sharing the topology, synthesis, and behavior model."""

from __future__ import annotations

from pathlib import Path

from Kathara.model.Lab import Lab

from nika.net_env.isp.brief import design_notes
from nika.net_env.isp.contract import build_isp_validation_contract
from nika.net_env.isp.environment import IspEnvironment
from nika.net_env.isp.kathara.validation import KatharaIspValidation
from nika.net_env.isp.traffic_stubs import attach_router_stubs
from nika.net_env.routing.bgp import normalize_bgp_mode
from nika.net_env.routing.igp.config import IgpProtocol, MetricStrategy
from nika.net_env.utils.kathara.docker_files.docker_images import (
    image_exists,
    nika_image,
)
from nika.platforms.registry import (
    normalize_device_profile,
    validate_backend_profile,
)
from nika.runtime.spec import NodeRole


class IspVendor(KatharaIspValidation, IspEnvironment):
    """Compile any catalog ISP graph to a supported native OSPF/BGP platform."""

    VERIFY_MAX_WAIT_SEC = 900
    VERIFY_RETRY_DELAY_SEC = 10

    def __init__(
        self,
        *,
        topo: str | Path,
        scenario_id: str,
        device_profile: str,
        igp: IgpProtocol = "ospf",
        metric_strategy: MetricStrategy = "constant",
        constant_metric: int = 10,
        bgp_mode: str = "none",
        rpki: bool = False,
        rtbh: bool = False,
        topo_size: str | None = None,
        routing_parameters: dict | None = None,
        routing_model: str | None = None,
        rendered: bool = True,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.device_profile: str = normalize_device_profile(device_profile)
        validate_backend_profile(self.backend, self.device_profile)
        if self.device_profile not in {"iosxr", "routeros"}:
            raise ValueError("Native ISP requires iosxr or routeros")
        # The vendor renderer checks its IGP; overlays need native policies.
        if rpki or rtbh or topo_size is not None:
            raise ValueError(
                "Native ISP supports optional BGP without security overlays or topo_size"
            )
        model = f"{self.device_profile}-isp"
        if routing_model is not None and routing_model != model:
            raise ValueError(f"Expected routing_model={model!r}")
        self.ROUTING_MODELS = frozenset({model})
        self.topo, self.scenario_id = topo, scenario_id
        self.igp, self.metric_strategy, self.constant_metric = (
            igp,
            metric_strategy,
            constant_metric,
        )
        self.bgp_mode = normalize_bgp_mode(bgp_mode)
        self.rpki = self.rtbh = False
        plan = self._compile_plan(
            routing_parameters,
            first_interface_index=1 if self.device_profile == "routeros" else 0,
        )
        self.traffic = attach_router_stubs(plan, render_frr=False)
        self.plan = self.traffic.plan
        self.inventory = dict(self.plan.inventory)
        if self.bgp_plan is not None:
            self.inventory["bgp"] = self.bgp_plan.inventory
        self.validation_contract = build_isp_validation_contract(
            self.plan,
            traffic=self.traffic,
            bgp_plan=self.bgp_plan,
            scenario=scenario_id,
        )
        if self.device_profile == "iosxr":
            from nika.net_env.isp.iosxr import render_iosxr_isp
            from nika.net_env.utils.iosxr.common import (
                CONFIG_FILE_PATH,
                IMAGE,
                iosxr_interface,
            )

            native_interface = iosxr_interface
            self.deployment_configs = render_iosxr_isp(self.plan, self.bgp_plan)
        else:
            from nika.net_env.isp.routeros import render_routeros_isp
            from nika.net_env.utils.routeros.common import (
                CONFIG_FILE_PATH,
                IMAGE,
                routeros_interface,
            )

            native_interface = routeros_interface
            self.deployment_configs = render_routeros_isp(self.plan, self.bgp_plan)
        if rendered and routing_parameters is None:
            from nika.net_env.synthesis.rendered import current_configs

            # Native routers read their configuration at boot, before startup.
            self.deployment_configs = current_configs(self) or self.deployment_configs
        self.BGP_CONFIG_PATH = CONFIG_FILE_PATH
        self.BGP_ROUTERS = {node.device_name: node for node in self.plan.nodes}
        self.BGP_INTERFACE_MAP = {
            iface.name: native_interface(iface.name)
            for node in self.plan.nodes
            for iface in node.interfaces
        }
        self.BGP_INTERFACE_MAP["lo"] = native_interface("lo")
        self._image = IMAGE
        self.lab = Lab(scenario_id)
        self.name = scenario_id
        self.desc = (
            f"ISP {self.plan.topology_name}: {self.device_profile}, "
            f"{self.plan.igp.upper()}, {self._bgp_description()}"
        )
        self.desc += design_notes(
            self.plan, self.bgp_plan, workload=self.business_workload()
        )
        for node in self.plan.nodes:
            customer_iface = (
                self.bgp_plan.customer_interface(node) if self.bgp_plan else None
            )
            interfaces = [iface.name for iface in node.interfaces]
            if customer_iface:
                interfaces.append(customer_iface)
            if self.device_profile == "routeros":
                from nika.net_env.utils.routeros.common import add_routeros_router

                machine = add_routeros_router(
                    self.lab,
                    node.device_name,
                    config=self.deployment_configs[node.device_name],
                    data_interfaces=len(interfaces),
                )
            else:
                machine = self.lab.new_machine(
                    node.device_name, image=IMAGE, cpus=1.0, mem="3g"
                )
                machine.add_meta("privileged", True)
                machine.create_file_from_string(
                    self.deployment_configs[node.device_name], CONFIG_FILE_PATH
                )
            capabilities = ("linux", self.device_profile, self.plan.igp)
            if self.bgp_plan is not None:
                capabilities += ("bgp",)
            self.declare_machine(
                node.device_name, role=NodeRole.ROUTER, capabilities=capabilities
            )
            if self.device_profile == "iosxr":
                from nika.net_env.utils.iosxr.common import configure_xrd_router

                configure_xrd_router(
                    self.lab,
                    machine,
                    self.deployment_configs[node.device_name],
                    interfaces,
                )
        for link in self.plan.links:
            self.lab.connect_machine_to_link(
                link.endpoint_a,
                link.collision_domain,
                machine_iface_number=int(link.iface_a[3:]),
            )
            self.lab.connect_machine_to_link(
                link.endpoint_b,
                link.collision_domain,
                machine_iface_number=int(link.iface_b[3:]),
            )
        for host in self.traffic.hosts:
            self.lab.new_machine(
                host.host_name,
                image=nika_image("base"),
                shell="/bin/sh",
                mem="256m",
                cpus=0.5,
            )
            self.declare_machine(
                host.host_name,
                role=NodeRole.HOST,
                capabilities=("linux",),
                reachability_target=True,
            )
            self.lab.create_file_from_list(
                list(host.startup_commands), f"{host.host_name}.startup"
            )
        for edge in self.traffic.edge_links:
            self.lab.connect_machine_to_link(
                edge.router_device,
                edge.collision_domain,
                machine_iface_number=int(edge.router_iface[3:]),
            )
            self.lab.connect_machine_to_link(
                edge.host_name, edge.collision_domain, machine_iface_number=0
            )
        from nika.net_env.isp.kathara.customer import attach_customer_site

        attach_customer_site(
            self,
            {
                "image": nika_image("base"),
                "shell": "/bin/sh",
                "mem": "256m",
                "cpus": 0.5,
            },
        )
        self.load_machines()

    def business_workload(self):
        from nika.net_env.isp.workload import build_isp_workload

        return build_isp_workload(
            self.plan,
            self.traffic,
            self.bgp_plan,
            self.topo,
            router_services=False,
            rate_limit_kbps=self.router_rate_limit_kbps(),
        )

    def _memory_inputs(self) -> dict[str, int]:
        from nika.platforms.registry import require_platform

        return {
            "routers": len(self.plan.nodes),
            "per_router": require_platform(self.device_profile).router_memory_bytes,
            "hosts": len(self.traffic.hosts)
            + int(
                self.bgp_plan is not None and self.bgp_plan.customer_site is not None
            ),
        }

    def native_lab_memory(self) -> int:
        """Estimated bytes the lab needs (see ``native_lab_memory``)."""
        from nika.net_env.utils.native_admission import native_lab_memory

        return native_lab_memory(**self._memory_inputs())

    def deploy(self):
        if not image_exists(self._image):
            raise RuntimeError(
                f"Native ISP image {self._image!r} must be installed locally"
            )
        from nika.net_env.utils.native_admission import require_native_lab_memory

        require_native_lab_memory(
            f"Native ISP {self.device_profile}", **self._memory_inputs()
        )
        super().deploy()

    def startup_verify_lab(self):
        # Readiness covers adjacencies, edge-host ICMP and BGP propagation to
        # the designed prefixes (as FRR readiness does). The full verification
        # adds the remaining required predicates, such as prefix isolation.
        return self._verify_contract(
            lambda i: (
                i.adjacency is not None
                or (
                    i.property == "reachability"
                    and i.traffic.protocol == "icmp"
                    and i.source.kind in {"endpoint", "node"}
                    and i.destination.kind in {"endpoint", "prefix"}
                )
            )
        )

    def verify_lab(self):
        return self._verify_contract(
            lambda i: i.adjacency is not None or i.level == "required", full=True
        )

    def _verify_contract(self, selected, *, full: bool = False):
        from nika.net_env.vendor_validation import (
            verify_iosxr_contract,
            verify_routeros_contract,
        )
        from nika.net_env.verify import build_lab_verify_result

        if self.validation_contract is None:
            raise ValueError("Missing ISP validation contract")
        contract = self.validation_contract.model_copy(
            update={
                "intents": tuple(
                    i for i in self.validation_contract.intents if selected(i)
                )
            }
        )
        verifier = (
            verify_iosxr_contract
            if self.device_profile == "iosxr"
            else verify_routeros_contract
        )
        runtime = self.get_runtime()
        report = verifier(runtime, contract=contract, plan=self.plan)
        checks = {row.intent: row.status == "passed" for row in report.results}
        details = report.model_dump(mode="json")
        if self.device_profile == "routeros":
            # Startup-import errors, IS-IS adjacencies and BGP policy natively.
            from nika.net_env.isp.routeros import routeros_isp_readiness

            checks.update(
                routeros_isp_readiness(runtime, self.plan, self.bgp_plan, full=full)
            )
        elif self.plan.igp == "isis":
            # ISP contracts declare OSPF adjacencies only; check IS-IS natively.
            from nika.net_env.isp.iosxr import iosxr_isis_adjacency_checks
            from nika.net_env.utils.iosxr.isis import ISIS_ADJACENCY_COMMAND
            from nika.probes.collection import (
                VerifyCommand,
                collect_verify_commands,
            )

            observed = collect_verify_commands(
                runtime,
                [
                    VerifyCommand(node.device_name, ISIS_ADJACENCY_COMMAND, 30)
                    for node in self.plan.nodes
                ],
            )
            checks.update(iosxr_isis_adjacency_checks(observed, self.plan))
        return build_lab_verify_result(
            scenario_name=self.scenario_id,
            verified=bool(checks) and all(checks.values()),
            checks=checks,
            details=details,
        )
