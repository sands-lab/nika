import json

from pydantic import BaseModel, Field

from nika.failures.base import CustomProbes, Failure, FailureDomain, build_verify_result
from nika.failures.routing_control_plane import ospf_oracle
from nika.failures.support.frr import frr_config_command, frr_save_config
from nika.failures.support.oracle import OraclePlaybook
from nika.failures.support.ospf import ospf_health, routing_restored
from nika.failures.support.ospf_config import normalize_ospf_network_type
from nika.failures.support.ospf_topology import (
    ospf_cut_edge_interfaces,
    ospf_endpoint_resources,
    ospf_link_peer,
)
from nika.failures.support.polling import wait_until
from nika.failures.support.router_ops import native_fault_ops
from nika.runtime.base import RuntimeCapabilityError


def mismatch_ospf_network_type(current: str) -> str:
    """The other of broadcast-style and point-to-point."""
    if normalize_ospf_network_type(current) == "point-to-point":
        return "broadcast"
    return "point-to-point"


class OSPFNetworkTypeMismatchParams(BaseModel):
    """Parameters for injecting an OSPF network-type disagreement."""

    host_name: str = Field(description="Target router host name.")
    intf_name: str = Field(description="OSPF interface toward the neighbor.")


class OSPFNetworkTypeMismatch(Failure):
    """One OSPF interface uses a different network type than its neighbor.

    Broadcast (or NBMA) and point-to-point hellos can still bring the
    adjacency to Full when hello and dead timers match, but one router-LSA
    describes a transit network and the other a point-to-point link. SPF's
    two-way check then rejects the link, so routes across it disappear.
    See Cisco, "Troubleshoot Open Shortest Path First Route Database Issues":
    https://www.cisco.com/c/en/us/support/docs/ip/open-shortest-path-first-ospf/7112-26.html
    SR Linux 24.10 is excluded: changing interface-type drops the adjacency,
    so the required Full-but-unrouted symptom is absent. Nokia configuration:
    https://documentation.nokia.com/srlinux/24-10/books/routing-protocols/ospf.html
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.validation.symptom import routing_probes as probes

        return CustomProbes(
            baseline=probes.ospf_full_unrouted_baseline,
            symptom=probes.ospf_full_unrouted,
        )

    root_cause_name = "ospf_network_type_mismatch"
    root_cause_owner = "interface"
    root_cause_resource_match = "any"

    CONFUSABLE_WITH = ("ospf_hello_interval_mismatch",)
    description = "OSPF interface network type does not match the neighbor."
    effect_protocol = "ospf"
    TAGS = ["ospf"]
    supported_backends = None
    native_router_operations = frozenset(
        {
            "ospf_network_type",
            "set_ospf_network_type",
            "ospf_interface_neighbor_full",
            "ospf_neighbors",
            "ospf_routes",
        }
    )
    Params = OSPFNetworkTypeMismatchParams

    @classmethod
    def runs_on_device_profile(cls, device_profile: str) -> bool:
        # XRd drops the adjacency when network type disagrees, so the
        # Full-but-unrouted symptom does not appear.
        if device_profile == "iosxr":
            return False
        return super().runs_on_device_profile(device_profile)

    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        targets = ospf_cut_edge_interfaces(ctx.net_env)
        host, intf = ctx.rng.choice(targets or [(ctx.router0, "eth0")])
        return {"host_name": host, "intf_name": intf}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        host = inject.get("host_name")
        intf = inject.get("intf_name")
        if (host, intf) not in set(ospf_cut_edge_interfaces(ctx.net_env)):
            raise ValueError(
                f"{cls.root_cause_name} needs a cut-edge OSPF interface, "
                f"not {host!r} {intf!r}"
            )

    def root_cause_resources(self, params: OSPFNetworkTypeMismatchParams):
        return ospf_endpoint_resources(self.net_env, params.host_name, params.intf_name)

    def oracle_playbook(self, params: OSPFNetworkTypeMismatchParams) -> OraclePlaybook:
        host, intf = params.host_name, params.intf_name
        _, local, remote = ospf_oracle.interface_pair(self.net_env, host, intf)

        def read(output):
            network_type, timers = (
                ospf_oracle.network_type(output),
                ospf_oracle.timers(output),
            )
            return (network_type, timers) if network_type and timers else None

        return OraclePlaybook(
            finding=f"{host}:{intf} and its peer use different OSPF network types with matching timers.",
            steps=ospf_oracle.pair(
                local,
                remote,
                read,
                lambda a, b: a[0] != b[0] and a[1] == b[1],
                "OSPF network types differ across the link while hello/dead timers match, distinguishing network type disagreement from timer mismatch",
            ),
        )

    def _network_type(self, host: str, intf: str, ops) -> str | None:
        if ops is not None:
            return normalize_ospf_network_type(ops.ospf_network_type(intf))
        raw = self.runtime.exec(
            host, "vtysh -c 'show ip ospf interface json' 2>/dev/null"
        )
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return None
        entry = (data.get("interfaces") or {}).get(intf) or {}
        token = entry.get("networkType")
        return normalize_ospf_network_type(str(token)) if token else None

    def _set_network_type(self, host: str, intf: str, network_type: str, ops) -> None:
        if ops is not None:
            ops.set_ospf_network_type(intf, network_type)
            return
        self.runtime.exec(
            host,
            frr_config_command(f"interface {intf}", f"ip ospf network {network_type}"),
        )
        frr_save_config(self.runtime, host)

    def inject_fault(self, params: OSPFNetworkTypeMismatchParams):
        host, intf = params.host_name, params.intf_name
        peer = ospf_link_peer(self.net_env, host, intf)
        if peer is None:
            raise RuntimeCapabilityError(f"No OSPF router peer for {host!r} {intf!r}")
        self._healthy_routing = {
            node: ospf_health(self, node) for node in (host, peer[0])
        }
        ops = native_fault_ops(self, host, "set_ospf_network_type")
        current = self._network_type(host, intf, ops)
        if not current:
            raise RuntimeCapabilityError(
                f"{type(self).__name__}: OSPF is not enabled on {host!r} {intf!r}."
            )
        injected = mismatch_ospf_network_type(current)
        self._orig_network_type = current
        self.injected_network_type = injected
        self._set_network_type(host, intf, injected, ops)
        self.logger.info(
            f"Set OSPF network type {injected} on {host} {intf} (was {current})."
        )

    def verify_fault(self, params: OSPFNetworkTypeMismatchParams) -> dict:
        host, intf = params.host_name, params.intf_name
        expected = getattr(self, "injected_network_type", None)
        ops = native_fault_ops(self, host, "ospf_network_type")
        running = self._network_type(host, intf, ops)
        return build_verify_result(
            self,
            expected is not None and running == expected,
            {
                "host": host,
                "intf": intf,
                "running_network_type": running,
                "injected_network_type": expected,
            },
        )

    def recover_fault(self, params: OSPFNetworkTypeMismatchParams) -> dict:
        host, intf = params.host_name, params.intf_name
        orig = getattr(self, "_orig_network_type", None)
        baseline = getattr(self, "_healthy_routing", None)
        if not orig or not baseline:
            return {"verified": False, "details": {"error": "no_healthy_baseline"}}
        ops = native_fault_ops(self, host, "set_ospf_network_type")
        self._set_network_type(host, intf, orig, ops)

        restored = wait_until(
            lambda: routing_restored(self, baseline), 120, interval_s=3
        )
        running = self._network_type(host, intf, ops)
        return {
            "verified": restored and running == orig,
            "details": {"host": host, "intf": intf, "running_network_type": running},
        }
