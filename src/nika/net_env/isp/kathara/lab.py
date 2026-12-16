"""Kathara ISP scenario compiled from SNDlib and Topology Zoo topologies."""

from __future__ import annotations

from pathlib import Path

from Kathara.model.Lab import Lab

from nika.config import pkg_path
from nika.net_env.isp.bgp import (
    DEFAULT_BGP_MODE,
    BgpNodePlan,
    BgpPlan,
    IspBgpMode,
    merge_frr_conf,
    normalize_bgp_mode,
    render_bgp_frr_fragment,
)
from nika.net_env.isp.brief import design_notes
from nika.net_env.isp.contract import (
    IspValidationPolicy,
    build_isp_validation_contract,
)
from nika.net_env.isp.environment import IspEnvironment, IspRouting
from nika.net_env.isp.igp import (
    DEFAULT_CONSTANT_METRIC,
    DEFAULT_IGP,
    DEFAULT_METRIC_STRATEGY,
    IspPlan,
)
from nika.net_env.isp.igp.config import IgpProtocol, MetricStrategy
from nika.net_env.isp.kathara.validation import KatharaIspValidation
from nika.net_env.isp.traffic.stubs import IspTrafficAttachment, attach_router_stubs
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.net_env.utils.kathara.frr_origin import (
    BGP_ORIGIN_IFACE,
    ENSURE_BGP_ORIGIN_IFACE_CMD,
)
from nika.runtime.spec import NodeRole
from nika.topology.catalog import is_zoo_topology

_FRR_IMAGE = nika_image("frr")
_BASE_IMAGE = nika_image("base")
_ROUTINATOR_IMAGE = nika_image("routinator")


class FrrRoutingDesign(IspRouting):
    """Resolve FRR routing and edge hosts before constructing a Kathara lab."""

    backend = "kathara"

    def __init__(
        self,
        topo: str | Path | None = None,
        igp: IgpProtocol = DEFAULT_IGP,
        metric_strategy: MetricStrategy = DEFAULT_METRIC_STRATEGY,
        constant_metric: int = DEFAULT_CONSTANT_METRIC,
        bgp_mode: IspBgpMode | str = DEFAULT_BGP_MODE,
        rpki: bool = False,
        rtbh: bool = False,
        device_profile: str | None = None,
        topo_size: str | None = None,
        scenario_id: str | None = None,
        routing_parameters: dict | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._select_topology(topo, scenario_id, topo_size)
        self.igp = igp
        self.metric_strategy = metric_strategy
        self.constant_metric = constant_metric
        self.rpki = bool(rpki)
        self.rtbh = bool(rtbh)
        self.bgp_mode: IspBgpMode = normalize_bgp_mode(bgp_mode)
        if self.rpki and self.bgp_mode != "ebgp":
            raise ValueError(
                f"RPKI capability requires bgp_mode 'ebgp' (got {self.bgp_mode!r})."
            )
        if self.rtbh and self.bgp_mode != "ebgp":
            raise ValueError(
                f"RTBH capability requires bgp_mode 'ebgp' (got {self.bgp_mode!r})."
            )
        if self.rpki and self.rtbh:
            raise ValueError("RPKI and RTBH capabilities are mutually exclusive.")
        from nika.net_env.isp.profiles import (
            default_device_profile,
            normalize_device_profile,
            validate_backend_profile,
        )

        profile_raw = device_profile or default_device_profile("kathara")
        self.device_profile = normalize_device_profile(profile_raw)
        validate_backend_profile("kathara", self.device_profile)
        if self.device_profile != "frr":
            raise ValueError(
                "The FRR ISP implementation requires device_profile='frr'; "
                "use get_net_env_instance for native vendor profiles."
            )

        base_plan = self._compile_plan(routing_parameters, rtbh=self.rtbh)
        self.traffic: IspTrafficAttachment = attach_router_stubs(base_plan)
        self.plan: IspPlan = self.traffic.plan


class Isp(KatharaIspValidation, FrrRoutingDesign, IspEnvironment):
    DEFAULT_HOST_IMAGES = (_FRR_IMAGE, _BASE_IMAGE)
    RPKI_HOST_IMAGES = (*DEFAULT_HOST_IMAGES, _ROUTINATOR_IMAGE)

    def __init__(
        self,
        topo: str | Path | None = None,
        igp: IgpProtocol = DEFAULT_IGP,
        metric_strategy: MetricStrategy = DEFAULT_METRIC_STRATEGY,
        constant_metric: int = DEFAULT_CONSTANT_METRIC,
        bgp_mode: IspBgpMode | str = DEFAULT_BGP_MODE,
        rpki: bool = False,
        rtbh: bool = False,
        device_profile: str | None = None,
        topo_size: str | None = None,
        scenario_id: str | None = None,
        routing_parameters: dict | None = None,
        rendered: bool = True,
        **kwargs,
    ):
        super().__init__(
            topo=topo,
            igp=igp,
            metric_strategy=metric_strategy,
            constant_metric=constant_metric,
            bgp_mode=bgp_mode,
            rpki=rpki,
            rtbh=rtbh,
            device_profile=device_profile,
            topo_size=topo_size,
            scenario_id=scenario_id,
            routing_parameters=routing_parameters,
            **kwargs,
        )
        self._frr_healed: set[str] = set()
        self.validation_policy = IspValidationPolicy()
        self.validation_contract = build_isp_validation_contract(
            self.plan,
            traffic=self.traffic,
            bgp_plan=self.bgp_plan,
            policy=self.validation_policy,
            scenario=self.scenario_id,
        )
        self.inventory = dict(self.plan.inventory)
        if self.bgp_plan is not None:
            self.inventory["bgp"] = self.bgp_plan.inventory

        self.VERIFY_MAX_WAIT_SEC = self._verification_timeout()
        self.VERIFY_RETRY_DELAY_SEC = 5.0

        self.lab = Lab(self.scenario_id)
        self.name = self.scenario_id
        source = "Topology Zoo" if is_zoo_topology(self.topo) else "SNDlib"
        self.desc = (
            f"ISP from {source} topology '{self.plan.topology_name}' "
            f"({len(self.plan.nodes)} routers, {len(self.plan.links)} links, "
            f"{len(self.traffic.hosts)} edge stubs, IGP={self.plan.igp}, "
            f"metric={self.plan.metric_strategy}). {self._bgp_description()}"
        )
        self.design_note = design_notes(
            self.plan, self.bgp_plan, workload=self.business_workload()
        )
        self.desc += self.design_note

        customer_iface = self._build_topology()
        self._configure_routers(customer_iface)
        self.load_machines()
        if rendered and routing_parameters is None:
            from nika.net_env.synthesis.rendered import use_rendered_configs

            use_rendered_configs(self, required=False)

    def _verification_timeout(self) -> int:
        node_n = len(self.plan.nodes)
        link_n = len(self.plan.links)
        host_n = len(self.traffic.hosts)
        per_node = 15 if self.plan.igp == "ospf" else 10
        cap = 2400 if self.plan.igp == "ospf" else 1200
        wait = max(180, min(cap, 60 + node_n * per_node + link_n + host_n * 5))
        if self.bgp_plan is not None:
            # eBGP prefix fan-out needs a longer settle on shared CI runners.
            wait = max(wait, min(2400, 300 + node_n * 20 + link_n * 2))
            if self.bgp_plan.inventory.get("rpki"):
                wait = max(wait, 900)
        return wait

    def _build_topology(self) -> str | None:
        lab = self.require_lab()
        large = len(self.plan.nodes) >= 40 or self.bgp_plan is not None
        machine_opts = {
            "image": _FRR_IMAGE,
            "shell": "/bin/sh",
            "cpus": 1.0 if large else 0.5,
            "mem": "512m" if large else "256m",
        }
        for node in self.plan.nodes:
            machine = lab.new_machine(node.device_name, **machine_opts)
            if self.plan.igp == "ospf":
                # ospfd can join AllSPFRouters and AllDRouters per active port.
                # Set the namespace limit before Docker starts the router.
                memberships = 2 * sum(not iface.passive for iface in node.interfaces)
                if memberships > 20:
                    machine.add_meta(
                        "sysctl", f"net.ipv4.igmp_max_memberships={memberships}"
                    )
            capabilities = ["linux", "frr", self.plan.igp]
            if self.bgp_plan is not None:
                capabilities.append("bgp")
            if (
                self.bgp_plan is not None
                and self.bgp_plan.inventory.get("rpki")
                and node.device_name == self.bgp_plan.inventory.get("rov_observer")
            ):
                capabilities.append("rov")
            self.declare_machine(
                node.device_name,
                role=NodeRole.ROUTER,
                capabilities=tuple(capabilities),
            )

        for link in self.plan.links:
            lab.connect_machine_to_link(link.endpoint_a, link.collision_domain)
            lab.connect_machine_to_link(link.endpoint_b, link.collision_domain)

        host_opts = {
            "shell": "/bin/sh",
            "image": _BASE_IMAGE,
            "cpus": 0.5,
            "mem": "256m",
        }
        for host in self.traffic.hosts:
            lab.new_machine(host.host_name, **host_opts)
            self.declare_machine(
                host.host_name,
                role=NodeRole.HOST,
                capabilities=("linux",),
                reachability_target=True,
            )
            lab.create_file_from_list(
                list(host.startup_commands),
                f"{host.host_name}.startup",
            )
        for edge in self.traffic.edge_links:
            lab.connect_machine_to_link(edge.router_device, edge.collision_domain)
            lab.connect_machine_to_link(edge.host_name, edge.collision_domain)
        customer_iface = self._attach_customer_site(host_opts)

        self._rpki_attachment: dict | None = None
        if self.bgp_plan is not None and self.bgp_plan.inventory.get("rpki"):
            self._rpki_attachment = self._attach_routinator()

        return customer_iface

    def _configure_routers(self, customer_iface: str | None) -> None:
        lab = self.require_lab()
        self.deployment_configs: dict[str, str] = {}
        protocol = self.plan.igp
        if self.bgp_plan is None:
            folder = f"net_env/utils/kathara/{protocol}"
            daemons_pkg = f"{folder}/daemons"
        else:
            folder = "net_env/utils/kathara/isp"
            suffix = "_rpki" if self.bgp_plan.inventory.get("rpki") else ""
            daemons_pkg = f"{folder}/daemons_{protocol}_bgp{suffix}"
        vtysh_pkg = f"{folder}/vtysh.conf"

        bgp_by_device = {}
        if self.bgp_plan is not None:
            bgp_by_device = {n.device_name: n for n in self.bgp_plan.nodes}

        for node in self.plan.nodes:
            machine = lab.machines[node.device_name]
            machine.create_file_from_path(
                str(pkg_path(daemons_pkg)), "/etc/frr/daemons"
            )
            machine.create_file_from_path(
                str(pkg_path(vtysh_pkg)), "/etc/frr/vtysh.conf"
            )
            frr_conf = node.frr_conf
            startup = list(node.startup_commands)
            bgp_node = bgp_by_device.get(node.device_name)
            if bgp_node is not None and self.bgp_plan is not None:
                fragment = render_bgp_frr_fragment(bgp_node, self.bgp_plan)
                frr_conf = merge_frr_conf(frr_conf, fragment)
                self._configure_bgp_startup(
                    startup, self.bgp_plan, bgp_node, customer_iface
                )
            machine.create_file_from_string(frr_conf, "/etc/frr/frr.conf")
            self.deployment_configs[node.device_name] = frr_conf
            lab.create_file_from_list(
                startup,
                f"{node.device_name}.startup",
            )

    def _configure_bgp_startup(
        self,
        startup: list[str],
        plan: BgpPlan,
        bgp_node: BgpNodePlan,
        customer_iface: str | None,
    ) -> None:
        extras = []
        if bgp_node.originated:
            extras.append(ENSURE_BGP_ORIGIN_IFACE_CMD)
        for pref in bgp_node.originated:
            plen = pref.prefix.rsplit("/", 1)[1]
            extras.append(
                f"ip addr add {pref.ping_address}/{plen} dev {BGP_ORIGIN_IFACE}"
            )
        site = plan.customer_site
        if site is not None and bgp_node.device_name == site.provider:
            plen = site.prefix.rsplit("/", 1)[1]
            extras.append(f"ip addr add {site.gateway}/{plen} dev {customer_iface}")
        if (
            self._rpki_attachment is not None
            and bgp_node.device_name == self._rpki_attachment["router"]
        ):
            iface = self._rpki_attachment["router_iface"]
            address = self._rpki_attachment["router_address"]
            prefixlen = self._rpki_attachment["prefixlen"]
            # The RTR link comes up after Kathara has created every
            # node. Retry until the address is configured.
            extras.append(
                'i=0; while [ "$i" -lt 20 ]; do '
                f"ip link set {iface} up && "
                f"ip addr replace {address}/{prefixlen} dev {iface} "
                "&& break; i=$((i+1)); sleep 1; done"
            )
        idx = (
            startup.index("service frr start")
            if "service frr start" in startup
            else len(startup)
        )
        startup[idx:idx] = extras
        if bgp_node.rpki_cache is not None:
            # On large topologies bgpd and Routinator can start in either order.
            startup.append(
                'i=0; while [ "$i" -lt 30 ]; do '
                "vtysh -c 'rpki start' >/dev/null 2>&1 || true; "
                "vtysh -c 'show rpki cache-connection' 2>/dev/null "
                "| tr '[:upper:]' '[:lower:]' | grep -v 'not connected' "
                "| grep -Eq 'connected|established' && break; "
                "i=$((i+1)); sleep 2; done"
            )

    def _attach_customer_site(self, host_opts: dict) -> str | None:
        from nika.net_env.isp.kathara.customer import attach_customer_site

        return attach_customer_site(self, host_opts)

    def _attach_routinator(self) -> dict:
        """Attach an offline Routinator RTR next to the ROV observer."""
        import json

        from nika.net_env.isp.bgp.rpki_profile import (
            ROUTINATOR_MACHINE,
            RPKI_COLLISION_DOMAIN,
            RPKI_PREFIXLEN,
            RPKI_ROUTER_ADDRESS,
            RPKI_ROUTINATOR_ADDRESS,
            RPKI_RTR_PORT,
            slurm_document,
        )

        assert self.bgp_plan is not None
        rtr = self.bgp_plan.inventory.get("rpki_rtr") or {}
        router = str(rtr.get("router") or "")
        if not router:
            raise RuntimeError("RPKI inventory missing rpki_rtr.router")
        node = next(n for n in self.plan.nodes if n.device_name == router)
        router_iface = f"eth{len(node.interfaces)}"
        collision = str(rtr.get("collision_domain") or RPKI_COLLISION_DOMAIN)
        router_address = str(rtr.get("router_address") or RPKI_ROUTER_ADDRESS)
        routinator_address = str(rtr.get("address") or RPKI_ROUTINATOR_ADDRESS)
        prefixlen = int(rtr.get("prefixlen") or RPKI_PREFIXLEN)
        port = int(rtr.get("port") or RPKI_RTR_PORT)
        machine_name = str(rtr.get("machine") or ROUTINATOR_MACHINE)
        # Root-USER Routinator wrapper for Kathara startup; built at deploy by
        # the lab image ensure.
        routinator = self.require_lab().new_machine(
            machine_name,
            **{
                "image": _ROUTINATOR_IMAGE,
                "shell": "/bin/sh",
                "entrypoint": "/bin/sh",
                "args": ["-c", "while true; do sleep 3600; done"],
                "cpus": 0.5,
                "mem": "256m",
            },
        )
        self.declare_machine(
            machine_name,
            role=NodeRole.INFRASTRUCTURE,
            capabilities=("linux", "rpki", "rtr"),
        )
        self.require_lab().connect_machine_to_link(router, collision)
        self.require_lab().connect_machine_to_link(machine_name, collision)

        slurm_body = json.dumps(slurm_document(), indent=2) + "\n"
        routinator.create_file_from_string(slurm_body, "/tmp/slurm.json")
        startup = [
            "mkdir -p /tmp/rpki-cache",
            f"ip addr add {routinator_address}/{prefixlen} dev eth0",
            "ip link set eth0 up",
            "routinator --repository-dir /tmp/rpki-cache "
            "--no-rir-tals --disable-rsync --disable-rrdp "
            "--exceptions /tmp/slurm.json "
            f"server --rtr 0.0.0.0:{port} --http 127.0.0.1:8323",
        ]
        self.require_lab().create_file_from_list(startup, f"{machine_name}.startup")
        return {
            "router": router,
            "router_iface": router_iface,
            "router_address": router_address,
            "prefixlen": prefixlen,
            "routinator": machine_name,
            "routinator_address": routinator_address,
            "port": port,
        }

    def business_workload(self):
        from nika.net_env.isp.workload import build_isp_workload

        if not hasattr(self, "_business_workload"):
            self._business_workload = build_isp_workload(
                self.plan,
                self.traffic,
                self.bgp_plan,
                self.topo,
                router_services=True,
                routine_changes=self.device_profile == "frr",
            )
        return self._business_workload

    def bgp_hijack_targets(self):
        """Business-prefix hijacks that divert a service client's sessions."""
        from nika.net_env.isp.bgp.hijack import lab_hijack_targets

        if self.bgp_plan is None:
            return []
        if not hasattr(self, "_bgp_hijack_targets"):
            self._bgp_hijack_targets = lab_hijack_targets(
                self.plan, self.bgp_plan, self.traffic, self.business_workload()
            )
        return list(self._bgp_hijack_targets)

    def startup_verify_lab(self) -> dict:
        return self._verify(full=False)

    def verify_lab(self) -> dict:
        return self._verify(full=True)

    def _verify(self, *, full: bool) -> dict:
        from nika.net_env.isp.kathara.verify import verify_isp_lab

        return verify_isp_lab(
            self.get_runtime(),
            full=full,
            plan=self.plan,
            bgp_plan=self.bgp_plan,
            traffic=self.traffic,
            contract=self.validation_contract if full else None,
            scenario_name=self.LAB_NAME,
            frr_healed=self._frr_healed,
        )
