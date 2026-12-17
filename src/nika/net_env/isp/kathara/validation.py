"""Static and fault-state observations of a Kathara ISP deployment."""

from __future__ import annotations

from nika.net_env.isp.identity import is_isp_scenario
from nika.net_env.isp.traffic_stubs import IspTrafficAttachment
from nika.net_env.routing.igp import RoutingPlan


class KatharaIspValidation:
    deployment_configs: dict[str, str]
    device_profile: str
    plan: RoutingPlan
    traffic: IspTrafficAttachment

    def batfish_snapshot(self, contract, root, *, runtime=None, expectations=None):
        if not is_isp_scenario(contract.scenario):
            return None
        from nika.validation.batfish.snapshot import (
            build_plan_snapshot,
            normalize_frr_for_batfish,
        )

        configs = self.deployment_configs
        if runtime is None:
            if self.device_profile != "frr":
                return None
            configs = {
                name: normalize_frr_for_batfish(text) for name, text in configs.items()
            }
        else:
            configs = dict(configs)
            for node in self.plan.nodes:
                content = runtime.exec(node.device_name, "cat /etc/frr/frr.conf")
                if not content or str(content).startswith("[TIMEOUT]"):
                    return None
                # FRR's ``write memory`` format differs from the rendered file.
                configs[node.device_name] = normalize_frr_for_batfish(str(content))
        return build_plan_snapshot(
            root=root,
            contract=contract,
            plan=self.plan,
            traffic=self.traffic,
            rpki_env=self,
            deployment_configs=configs,
            **(expectations or {}),
        )

    def fault_contract_report(self, runtime, contract):
        if not is_isp_scenario(contract.scenario):
            return None
        from nika.net_env.frr_validation import verify_frr_contract

        return verify_frr_contract(runtime, contract=contract, plan=self.plan)
