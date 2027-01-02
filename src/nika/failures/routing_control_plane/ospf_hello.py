import re

from pydantic import BaseModel, Field

from nika.failures.base import CustomProbes, Failure, FailureDomain, build_verify_result
from nika.failures.routing_control_plane import ospf_oracle
from nika.failures.support.benchmark_targets import NoValidTargetError
from nika.failures.support.frr import frr_config_command, frr_save_config
from nika.failures.support.oracle import OraclePlaybook
from nika.failures.support.ospf import (
    link_settings,
    ospf_link_health,
    srl_ospf_interface,
    wait_for_link,
)
from nika.failures.support.ospf_topology import (
    ospf_endpoint_resources,
    ospf_host_cut_edges,
    ospf_link_peer,
    validate_cut_edge,
)
from nika.failures.support.srlinux import srl_api
from nika.platforms.fault_ops import native_fault_ops, native_router_profile
from nika.runtime.base import RuntimeCapabilityError


class OSPFHelloIntervalMismatchParams(BaseModel):
    """Parameters for an OSPF interface timer disagreement."""

    host_name: str = Field(description="Target router host name.")
    intf_name: str = Field(description="OSPF interface toward the neighbor.")


class OSPFHelloIntervalMismatch(Failure):
    """One interface advertises hello and dead intervals its neighbor rejects.

    RFC 2328 section 10.5 requires both HelloInterval and RouterDeadInterval
    to match before a received Hello can refresh the neighbor. Changing one
    side therefore expires the adjacency while the interface stays up.
    https://www.rfc-editor.org/rfc/rfc2328#section-10.5
    SR Linux OSPF instance and interface configuration:
    https://documentation.nokia.com/srlinux/24-10/books/routing-protocols/ospf.html
    SR Linux interface timer leaves:
    https://documentation.nokia.com/srlinux/24-10/books/data-model-reference/srl_nokia-network-instance_0.html#d4839
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    root_cause_name = "ospf_hello_interval_mismatch"
    root_cause_owner = "interface"
    root_cause_resource_match = "any"
    CONFUSABLE_WITH = ("ospf_acl_block", "ospf_network_type_mismatch")
    description = "OSPF interface hello and dead intervals differ from the neighbor."
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.routing_control_plane import ospf_probes as probes

        return CustomProbes(
            baseline=probes.ospf_cut_edge_baseline, symptom=probes.ospf_timer_mismatch
        )

    effect_protocol = "ospf"
    TAGS = ["ospf"]
    supported_backends = ("kathara", "containerlab")
    native_router_operations = frozenset(
        {
            "ospf_interface_timers",
            "set_ospf_interface_timers",
            "ospf_interface_neighbor_full",
            "ospf_routes",
        }
    )
    Params = OSPFHelloIntervalMismatchParams
    BENCHMARK_TARGETS = "canonical"

    @staticmethod
    def _targets(net_env):
        return ospf_host_cut_edges(net_env)

    @classmethod
    def benchmark_inject_params(cls, ctx):
        targets = cls._targets(ctx.net_env)
        if not targets:
            raise NoValidTargetError(
                f"{cls.root_cause_name} needs an OSPF cut edge serving hosts"
            )
        host, intf = ctx.rng.choice(targets)
        return {"host_name": host, "intf_name": intf}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        validate_cut_edge(
            cls,
            ctx,
            inject,
            f"{cls.root_cause_name} needs an OSPF cut edge serving hosts",
        )

    def root_cause_resources(self, params: OSPFHelloIntervalMismatchParams):
        return ospf_endpoint_resources(self.net_env, params.host_name, params.intf_name)

    def oracle_playbook(
        self, params: OSPFHelloIntervalMismatchParams
    ) -> OraclePlaybook:
        host, intf = params.host_name, params.intf_name
        _, local, remote = ospf_oracle.interface_pair(self.net_env, host, intf)
        return OraclePlaybook(
            finding=f"{host}:{intf} advertises OSPF hello/dead timers that differ from its peer.",
            steps=ospf_oracle.pair(
                local,
                remote,
                ospf_oracle.timers,
                lambda a, b: a[0] != b[0] and a[1] != b[1],
                "both endpoints run OSPF but their hello and dead intervals disagree, distinguishing timer mismatch from a missing OSPF binding",
            ),
        )

    def _timers(self, host: str, intf: str) -> tuple[int, int]:
        ops = native_fault_ops(self, host, "ospf_interface_timers")
        if ops is not None:
            return ops.ospf_interface_timers(intf)
        if getattr(self.net_env, "backend", None) == "containerlab":
            timers = srl_ospf_interface(self, host, intf)[1]
            return timers["hello-interval"], timers["dead-interval"]
        output = self.runtime.exec(host, f"vtysh -c 'show ip ospf interface {intf}'")
        match = re.search(
            r"Timer intervals configured, Hello (\d+)s?, Dead (\d+)s?", output
        )
        if not match:
            raise RuntimeCapabilityError(f"No OSPF timers on {host!r} {intf!r}")
        return int(match[1]), int(match[2])

    def _set_timers(self, host: str, intf: str, timers: tuple[int, int]) -> None:
        hello, dead = timers
        ops = native_fault_ops(self, host, "set_ospf_interface_timers")
        if ops is not None:
            ops.set_ospf_interface_timers(intf, hello, dead)
        elif (
            getattr(self.net_env, "backend", None) == "containerlab"
        ) and native_router_profile(self.net_env, host) is None:
            path, _ = srl_ospf_interface(self, host, intf)
            srl_api(self.runtime).srl_configure(
                host, f"{path} hello-interval {hello}", f"{path} dead-interval {dead}"
            )
            return
        else:
            self.runtime.exec(
                host,
                frr_config_command(
                    f"interface {intf}",
                    f"ip ospf hello-interval {hello}",
                    f"ip ospf dead-interval {dead}",
                ),
            )
            frr_save_config(self.runtime, host)

    def link_health(self, params: OSPFHelloIntervalMismatchParams) -> dict:
        return ospf_link_health(self, params)

    def inject_fault(self, params: OSPFHelloIntervalMismatchParams):
        host, intf = params.host_name, params.intf_name
        if (host, intf) not in self._targets(self.net_env):
            raise RuntimeCapabilityError(
                "OSPF timer mismatch needs a cut edge serving hosts"
            )
        peer = ospf_link_peer(self.net_env, host, intf)
        if peer is None:
            raise RuntimeCapabilityError(f"No OSPF router peer for {host!r} {intf!r}")
        original = self._timers(host, intf)
        if original != self._timers(*peer):
            raise RuntimeCapabilityError("OSPF interface timers already disagree")
        self._healthy_link = self.link_health(params)
        if not all(
            row["full"] and row["interface_up"] for row in self._healthy_link.values()
        ):
            raise RuntimeCapabilityError(
                "OSPF timer mismatch needs a healthy Full adjacency"
            )
        if not any(row["routes"] for row in self._healthy_link.values()):
            raise RuntimeCapabilityError("OSPF link has no learned routes")
        self._original_timers = original
        self.injected_timers = next(
            timers
            for timers in ((5, 20), (10, 40), (15, 60))
            if timers[0] != original[0] and timers[1] != original[1]
        )
        self._set_timers(host, intf, self.injected_timers)

    def verify_fault(self, params: OSPFHelloIntervalMismatchParams) -> dict:
        running, neighbor = link_settings(self.net_env, params, self._timers)
        expected = getattr(self, "injected_timers", None)
        return build_verify_result(
            self,
            expected is not None and running == expected and running != neighbor,
            {
                "host": params.host_name,
                "intf": params.intf_name,
                "running_timers": running,
                "neighbor_timers": neighbor,
            },
        )

    def recover_fault(self, params: OSPFHelloIntervalMismatchParams) -> dict:
        original = getattr(self, "_original_timers", None)
        baseline = getattr(self, "_healthy_link", None)
        if original is None or not baseline:
            return {"verified": False, "details": {"error": "no_healthy_baseline"}}
        self._set_timers(params.host_name, params.intf_name, original)
        restored, health = wait_for_link(self, params, baseline)
        running = self._timers(params.host_name, params.intf_name)
        return {
            "verified": restored and running == original,
            "details": {"running_timers": running, "link": health},
        }
