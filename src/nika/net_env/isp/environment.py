"""Shared ISP routing plans, traffic and probes across deployment backends."""

from pathlib import Path
from typing import ClassVar

from nika.net_env.base import NetworkEnvBase
from nika.net_env.isp.bgp import compile_bgp_plan
from nika.net_env.isp.brief import (
    ebgp_scope_note,
    format_isp_network_info,
    stub_probe_intent,
)
from nika.net_env.isp.identity import isp_scenario_id
from nika.net_env.isp.inject_targets import IspTargets
from nika.net_env.isp.rendered import IspRendered
from nika.net_env.isp.traffic_stubs import IspTrafficAttachment
from nika.net_env.probe_intent import ProbeIntent
from nika.net_env.routing.bgp import BgpPlan, scope_igp_to_bgp_as
from nika.net_env.routing.bgp.config import BgpMode
from nika.net_env.routing.igp import IgpConfig, RoutingPlan, compile_routing_plan
from nika.net_env.routing.igp.config import IgpProtocol, MetricStrategy


class IspRouting:
    """Build protocol plans from topology and routing parameters alone."""

    ROUTING_PARAMETER_KINDS = frozenset({"ospf_costs", "isis_metrics", "bgp_imports"})
    igp: IgpProtocol
    metric_strategy: MetricStrategy
    constant_metric: int
    bgp_mode: BgpMode
    rpki: bool
    bgp_plan: BgpPlan | None

    def _select_topology(
        self, topo: str | Path | None, scenario_id: str | None, topo_size: str | None
    ) -> None:
        if topo_size is not None:
            raise ValueError(
                "ISP topology identity is the scenario name "
                "(e.g. isp_abilene); do not pass topo_size."
            )
        if topo is None:
            raise ValueError(
                "ISP requires an explicit topo (supplied by scenario deploy_defaults)."
            )
        self.topo = topo
        if scenario_id is not None:
            self.scenario_id = scenario_id
        elif isinstance(topo, str) and not topo.endswith(".xml"):
            self.scenario_id = isp_scenario_id(topo)
        else:
            raise ValueError(
                "ISP requires scenario_id when topo is a path/XML file "
                "(e.g. scenario_id='isp_abilene')."
            )

    def _compile_plan(
        self,
        routing_parameters: dict | None,
        *,
        first_interface_index: int = 0,
        customer_site: bool = True,
        rtbh: bool = False,
    ) -> RoutingPlan:
        config = IgpConfig(
            topology=self.topo,
            igp=self.igp,
            metric_strategy=self.metric_strategy,
            constant_metric=self.constant_metric,
            first_interface_index=first_interface_index,
        )
        plan = compile_routing_plan(config)
        self.bgp_plan = compile_bgp_plan(
            plan, self.bgp_mode, rpki=self.rpki, rtbh=rtbh, customer_site=customer_site
        )
        plan = scope_igp_to_bgp_as(plan, self.bgp_plan)
        if routing_parameters is not None:
            from nika.net_env.synthesis.parameters import (
                bind_plan_imports,
                bind_plan_metrics,
            )

            plan = bind_plan_metrics(
                config,
                plan,
                self.bgp_plan,
                routing_parameters,
                parameter_kinds=self.ROUTING_PARAMETER_KINDS,
            )
            self.bgp_plan = bind_plan_imports(self.bgp_plan, routing_parameters)
        return plan


class IspEnvironment(IspTargets, IspRendered, IspRouting, NetworkEnvBase):
    # Synthetic WAN traffic follows a gravity model (Roughan, CCR 2005).
    BASELINE_TRAFFIC = {"pattern": "gravity", "load_mbps": 1.0}
    LAB_NAME: ClassVar[str] = "isp"
    traffic: IspTrafficAttachment
    TOPO_LEVEL = "medium"

    def _bgp_description(self) -> str:
        if self.bgp_plan is None:
            return "Infrastructure loopbacks only; BGP disabled."
        return f"BGP={self.bgp_mode}." + ebgp_scope_note(self.bgp_plan)

    def probe_intent(self) -> ProbeIntent | None:
        return stub_probe_intent(self.bgp_plan, self.traffic)

    def traffic_demands(self):
        from nika.net_env.isp.workload import stub_demands

        return stub_demands(self.plan, self.traffic, self.topo)

    def isp_bgp_capability(self):
        from nika.net_env.isp.bgp.targets import IspBgpAdapter

        return IspBgpAdapter(self)

    def get_info(self) -> str:
        return format_isp_network_info(
            super().get_info(),
            inventory=self.inventory,
            bgp_mode=self.bgp_mode,
            device_profile=self.device_profile,
        )
