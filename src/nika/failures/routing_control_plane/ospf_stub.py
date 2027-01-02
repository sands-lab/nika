import ipaddress
import re

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.routing_control_plane import ospf_oracle
from nika.failures.support.benchmark_targets import NoValidTargetError
from nika.failures.support.frr import frr_config_command, frr_save_config
from nika.failures.support.oracle import OraclePlaybook, router_cli, vtysh
from nika.failures.support.ospf import link_settings, ospf_link_health, wait_for_link
from nika.failures.support.ospf_config import (
    ospf_block,
    ospf_interface_areas,
    ospf_networks,
)
from nika.failures.support.ospf_topology import (
    ospf_area_branches,
    ospf_host_cut_edges,
    ospf_link_peer,
    validate_cut_edge,
)
from nika.platforms.fault_ops import native_fault_ops, native_router_profile
from nika.runtime.base import RuntimeCapabilityError


def _ospf_area_modes(output: str, profile: str | None) -> dict[str, str]:
    """Read area types from FRR/XR OSPF configuration or RouterOS area rows."""
    from nika.platforms.routeros.parse import routeros_terse_rows

    if profile == "routeros":
        return {
            row["area-id"]: row.get("type", "default").replace("default", "normal")
            for row in routeros_terse_rows(output)
            if "area-id" in row
        }
    modes = {}
    if profile == "iosxr":
        current = None
        for line in output.splitlines():
            if match := re.fullmatch(r" area (\S+)", line):
                token = match[1]
                current = str(
                    ipaddress.IPv4Address(int(token) if token.isdigit() else token)
                )
                modes[current] = "normal"
            elif current and (match := re.match(r"^  (stub|nssa)\b", line)):
                modes[current] = match[1]
        return modes
    for _, area in ospf_networks(output) + ospf_interface_areas(output):
        modes[str(ipaddress.IPv4Address(int(area) if area.isdigit() else area))] = (
            "normal"
        )
    for area, mode in re.findall(
        r"^ area (\S+) (stub|nssa)\b", ospf_block(output), re.M
    ):
        modes[str(ipaddress.IPv4Address(int(area) if area.isdigit() else area))] = mode
    return modes


class OspfStubAreaMismatchParams(BaseModel):
    host_name: str = Field(description="Target router host name.")
    intf_name: str = Field(description="OSPF interface in area 1 toward the neighbor.")


class OspfStubAreaMismatch(HostFailure):
    """One router declares area 1 stub while its peer keeps a normal area.

    Standards: RFC 2328 sections 10.5 and A.2 require Hello E-bit agreement:
    https://www.rfc-editor.org/rfc/rfc2328#section-10.5
    https://www.rfc-editor.org/rfc/rfc2328#appendix-A.2
    RFC 1583 section 4.5 describes area-wide ExternalRoutingCapability:
    https://freesoft.org/CIE/RFC/1583/24.htm
    Vendor troubleshooting document: Cisco Community, "OSPF routers do not
    form neighbor relationship due to a mismatch in hello parameters", lists
    the stub-area flag among the parameters that prevent adjacency formation:
    https://community.cisco.com/t5/networking-knowledge-base/ospf-routers-do-not-form-neighbor-relationship-due-to-a-mismatch/ta-p/3131411
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    root_cause_name = "ospf_stub_area_mismatch"
    CONFUSABLE_WITH = ("ospf_area_misconfiguration",)
    description = "OSPF neighbors disagree on whether their area is stub."
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.routing_control_plane import ospf_probes as probes

        return CustomProbes(
            baseline=probes.ospf_cut_edge_baseline,
            symptom=probes.ospf_cut_edge_lost,
        )

    effect_protocol = "ospf"
    TAGS = ["ospf"]
    required_scenario_capabilities = frozenset({"ospf_multi_area"})
    supported_backends = ("kathara",)
    native_router_operations = frozenset(
        {
            "ospf_interface_area_type",
            "set_ospf_interface_area_type",
            "ospf_interface_neighbor_full",
            "ospf_routes",
        }
    )
    Params = OspfStubAreaMismatchParams
    BENCHMARK_TARGETS = "canonical"

    @staticmethod
    def _targets(net_env):
        branches = [
            set(branch["members"])
            for (_, area), branch in ospf_area_branches(net_env).items()
            if area == "0.0.0.1"
        ]
        return ospf_host_cut_edges(net_env, branches=branches)

    @classmethod
    def benchmark_inject_params(cls, ctx):
        targets = cls._targets(ctx.net_env)
        if not targets:
            raise NoValidTargetError("No area-1 OSPF cut edge serving hosts")
        native = [
            target
            for target in targets
            if native_router_profile(ctx.net_env, target[0]) is not None
        ]
        host, intf = ctx.rng.choice(native or targets)
        return {"host_name": host, "intf_name": intf}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        validate_cut_edge(
            cls,
            ctx,
            inject,
            "OSPF stub mismatch needs an area-1 cut edge serving hosts",
        )

    def _area_type(self, host, intf):
        ops = native_fault_ops(self, host, "ospf_interface_area_type")
        if ops is not None:
            return ops.ospf_interface_area_type(intf)
        raw = self.runtime.exec(host, vtysh(f"show ip ospf interface {intf}"))
        match = re.search(r"\bArea (\d+\.\d+\.\d+\.\d+)(?: \[(Stub|NSSA)\])?", raw)
        if not match:
            raise RuntimeCapabilityError(f"No OSPF area on {host}:{intf}")
        return match[1], (match[2] or "normal").lower()

    def _set_area_type(self, host, intf, mode):
        ops = native_fault_ops(self, host, "set_ospf_interface_area_type")
        if ops is not None:
            ops.set_ospf_interface_area_type(intf, mode)
        else:
            self.runtime.exec(
                host,
                frr_config_command(
                    "router ospf", "area 1 stub" if mode == "stub" else "no area 1 stub"
                ),
            )
            frr_save_config(self.runtime, host)

    def link_health(self, params: OspfStubAreaMismatchParams) -> dict:
        return ospf_link_health(self, params)

    def inject_fault(self, params: OspfStubAreaMismatchParams):
        host, intf = params.host_name, params.intf_name
        if (host, intf) not in self._targets(self.net_env):
            raise RuntimeCapabilityError(
                "OSPF stub mismatch needs an area-1 cut edge serving hosts"
            )
        peer = ospf_link_peer(self.net_env, host, intf)
        if peer is None:
            raise RuntimeCapabilityError(f"No OSPF router peer for {host!r} {intf!r}")
        if self._area_type(host, intf) != ("0.0.0.1", "normal") or self._area_type(
            *peer
        ) != ("0.0.0.1", "normal"):
            raise RuntimeCapabilityError(
                "OSPF stub mismatch needs matching normal area 1"
            )
        baseline = self.link_health(params)
        if not all(
            row["full"] and row["interface_up"] and row["routes"]
            for row in baseline.values()
        ):
            raise RuntimeCapabilityError(
                "OSPF stub mismatch needs Full neighbors and learned routes"
            )
        self._healthy_link = baseline
        self._set_area_type(host, intf, "stub")

    def verify_fault(self, params: OspfStubAreaMismatchParams) -> dict:
        host, intf = params.host_name, params.intf_name
        local, remote = link_settings(self.net_env, params, self._area_type)
        return build_verify_result(
            self,
            local == ("0.0.0.1", "stub") and remote == ("0.0.0.1", "normal"),
            {
                "host": host,
                "intf": intf,
                "local_area": local,
                "peer_area": remote,
            },
        )

    def recover_fault(self, params: OspfStubAreaMismatchParams) -> dict:
        baseline = getattr(self, "_healthy_link", None)
        if not baseline:
            return {"verified": False, "details": {"error": "no_healthy_baseline"}}
        self._set_area_type(params.host_name, params.intf_name, "normal")
        restored, health = wait_for_link(self, params, baseline)
        return {
            "verified": restored
            and self._area_type(params.host_name, params.intf_name)
            == ("0.0.0.1", "normal"),
            "details": {"link": health},
        }

    def oracle_playbook(self, params: OspfStubAreaMismatchParams) -> OraclePlaybook:
        host, intf = params.host_name, params.intf_name
        peer, local, remote = ospf_oracle.interface_pair(self.net_env, host, intf)

        def area_step(node):
            return router_cli(
                self.net_env,
                node,
                f"Read the configured OSPF area types on {node}.",
                frr=vtysh("show running-config"),
                iosxr_command="show running-config router ospf",
                routeros_command="/routing/ospf/area/print terse",
            )

        def read_interface(output):
            area = re.search(r"\bArea (\S+)|\barea=(\S+)", output)
            timers, network = (
                ospf_oracle.timers(output),
                ospf_oracle.network_type(output),
            )
            if not area or not timers or not network:
                return None
            token = next(g for g in area.groups() if g).rstrip(",")
            if re.fullmatch(r"\d+|\d+(?:\.\d+){3}", token):
                token = str(
                    ipaddress.IPv4Address(int(token) if token.isdigit() else token)
                )
            return token, timers, network

        return OraclePlaybook(
            finding=f"{host} declares area 1 stub while {peer} keeps it normal, rejecting Hellos with a different E-bit.",
            steps=ospf_oracle.pair(
                local,
                remote,
                read_interface,
                lambda a, b: a == b,
                "both interfaces run OSPF with matching area, hello/dead timers, and network type",
            )
            + ospf_oracle.pair(
                area_step(host),
                area_step(peer),
                lambda o: _ospf_area_modes(
                    o, native_router_profile(self.net_env, host)
                ).get("0.0.0.1"),
                lambda a, b: a == "stub" and b == "normal",
                "area 1 is stub locally and normal on the peer, distinguishing the E-bit disagreement from an area ID or timer mismatch",
                read_peer=lambda o: _ospf_area_modes(
                    o, native_router_profile(self.net_env, peer)
                ).get("0.0.0.1"),
            ),
        )
