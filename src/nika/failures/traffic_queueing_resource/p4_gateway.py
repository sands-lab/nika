"""Queue and traffic-induced failures for the P4 gateway benchmark."""

from __future__ import annotations

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    Failure,
    FailureDomain,
    build_verify_result,
)
from nika.failures.forwarding_encapsulation_policy.p4_gateway import (
    read_runtime_config_value,
)
from nika.failures.rca import interface_resource
from nika.failures.support.oracle import OraclePlaybook, contains
from nika.failures.support.p4_oracle import bmv2_ports, table_read
from nika.net_env.capabilities import CAP_P4_GATEWAY, require_p4_gateway


class P4EcnThresholdMisconfigurationParams(BaseModel):
    host_name: str
    intf_name: str
    bmv2_port: int = Field(gt=0)
    threshold: int = Field(default=1024, gt=0)


class P4EcnThresholdMisconfiguration(Failure):
    failure_domain = FailureDomain.TRAFFIC_QUEUEING_RESOURCE
    symptom_probe = "custom"
    symptom_class = "gray"

    @staticmethod
    def custom_probes() -> CustomProbes:
        return CustomProbes(
            baseline=lambda f, p: (
                require_p4_gateway(f.net_env)
                .symptom_probes()
                .ecn_marking_baseline(f, p)
            ),
            symptom=lambda f, p: (
                require_p4_gateway(f.net_env).symptom_probes().ecn_marking(f, p)
            ),
        )

    root_cause_name = "p4_ecn_threshold_misconfiguration"
    description = "ECN marking threshold is misconfigured (marking too late)."
    symptom_desc = (
        "TCP incast builds a deeper queue because CE marking starts too late."
    )
    TAGS = ["p4_runtime", "ecn", "queue", "http"]
    required_scenario_capabilities = frozenset({CAP_P4_GATEWAY})
    Params = P4EcnThresholdMisconfigurationParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        gw = ctx.net_env.p4_gateway_capability()
        if gw is None:
            return {"host_name": ctx.host0}
        params = gw.port_target(ctx, gateways_only=False)
        params["threshold"] = "1024"
        return params

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        gw = ctx.net_env.p4_gateway_capability()
        return gw.port_options(ctx, base, gateways_only=False) if gw is not None else []

    def root_cause_resources(self, params: P4EcnThresholdMisconfigurationParams):
        return [interface_resource(params.host_name, params.intf_name)]

    def inject_fault(self, params: P4EcnThresholdMisconfigurationParams):
        self._original_threshold = read_runtime_config_value(
            self.runtime, params.host_name, "ecn_config", params.bmv2_port
        )
        if self._original_threshold is None:
            raise RuntimeError("Cannot read the ECN threshold before injection")
        require_p4_gateway(self.net_env).set_ecn_threshold(
            self.runtime, params.host_name, params.bmv2_port, params.threshold
        )

    def recover_fault(self, params: P4EcnThresholdMisconfigurationParams) -> dict:
        original = getattr(self, "_original_threshold", None)
        if original is not None:
            require_p4_gateway(self.net_env).set_ecn_threshold(
                self.runtime, params.host_name, params.bmv2_port, original
            )
        observed = read_runtime_config_value(
            self.runtime, params.host_name, "ecn_config", params.bmv2_port
        )
        return build_verify_result(
            self,
            original is not None and observed == original,
            {"original_threshold": original, "observed_threshold": observed},
        )

    def verify_fault(self, params: P4EcnThresholdMisconfigurationParams) -> dict:
        observed = read_runtime_config_value(
            self.runtime, params.host_name, "ecn_config", params.bmv2_port
        )
        return build_verify_result(
            self,
            observed == params.threshold,
            {
                "interface": params.intf_name,
                "threshold": params.threshold,
                "observed_threshold": observed,
            },
        )

    def oracle_playbook(
        self, params: P4EcnThresholdMisconfigurationParams
    ) -> OraclePlaybook:
        switch, intf, port = params.host_name, params.intf_name, params.bmv2_port

        def raised(rows: list[dict]) -> bool:
            thresholds = {
                int(row["match"]["egress_port"]): int(row["params"]["threshold"])
                for row in rows
            }
            others = [t for p, t in thresholds.items() if p != port]
            return (
                thresholds.get(port) == params.threshold
                and bool(others)
                and max(others) < params.threshold
            )

        return OraclePlaybook(
            finding=(
                f"The ECN marking threshold of {switch}:{intf} (BMv2 port {port}) is "
                f"{params.threshold} packets, far above the other ports, so the "
                "queue builds before any packet is CE-marked."
            ),
            steps=[
                bmv2_ports(
                    switch,
                    contains(rf"(^|\s){port}@{intf}\b", f"port {port} is {intf}"),
                ),
                table_read(
                    switch,
                    "ecn_config",
                    f"port {port} marks ECN only at depth {params.threshold}, "
                    "above every other port's threshold",
                    raised,
                    f"Read the per-port ECN marking thresholds on {switch}.",
                ),
            ],
        )
