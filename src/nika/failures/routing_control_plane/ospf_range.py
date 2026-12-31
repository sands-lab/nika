import ipaddress
import re

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.support import oracle
from nika.failures.support.benchmark_targets import NoValidTargetError
from nika.failures.support.frr import frr_config_command, frr_save_config
from nika.failures.support.ospf_config import ospf_block
from nika.failures.support.ospf_topology import ospf_area_branches
from nika.platforms.fault_ops import native_fault_ops, native_router_profile
from nika.runtime.base import RuntimeCapabilityError


class OspfAreaRangeSuppressionParams(BaseModel):
    host_name: str = Field(description="Target area border router.")
    area: str = Field(description="Non-backbone OSPF area ID.")


class OspfAreaRangeSuppression(HostFailure):
    """An ABR suppresses the exact subnets of a non-backbone area component.

    RFC 2328 section 12.4.3 and Appendix C.2 define DoNotAdvertise area
    ranges: the ABR originates no Type-3 LSAs for their component networks.
    https://www.rfc-editor.org/rfc/rfc2328#section-12.4.3
    FRR: https://docs.frrouting.org/en/latest/ospfd.html#ospf-area
    IOS XR: https://www.cisco.com/c/en/us/td/docs/routers/asr9000/software/routing/command/reference/b-routing-cr-asr9000/ospf-commands.html
    RouterOS: https://help.mikrotik.com/docs/spaces/ROS/pages/331612216/routing+ospf
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    root_cause_name = "ospf_area_range_suppression"
    CONFUSABLE_WITH = ("ospf_area_misconfiguration",)
    description = "An OSPF area border router has suppressing area address ranges."
    symptom_desc = "Hosts in one distribution branch cannot reach other areas."
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.routing_control_plane import ospf_range_probes as probes

        return CustomProbes(
            baseline=probes.area_range_baseline, symptom=probes.area_range_suppressed
        )

    effect_protocol = "ospf"
    TAGS = ["ospf"]
    required_scenario_capabilities = frozenset({"ospf_multi_area"})
    supported_backends = ("kathara",)
    BENCHMARK_TARGETS = "canonical"
    Params = OspfAreaRangeSuppressionParams
    native_router_operations = frozenset(
        {
            "ospf_area_ranges",
            "set_ospf_area_ranges",
            "ospf_summary_lsa_ids",
            "ospf_routes",
            "connected_routes",
            "ospf_interface_neighbor_full",
        }
    )

    @classmethod
    def benchmark_inject_params(cls, ctx):
        targets = sorted(ospf_area_branches(ctx.net_env))
        if not targets:
            raise NoValidTargetError(
                "OSPF range suppression needs a non-backbone branch with a single ABR"
            )
        host, area = ctx.rng.choice(targets)
        return {"host_name": host, "area": area}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        area = str(inject.get("area", ""))
        area = str(ipaddress.IPv4Address(int(area) if area.isdigit() else area))
        if (inject.get("host_name"), area) not in ospf_area_branches(ctx.net_env):
            raise ValueError(
                "OSPF range suppression needs a non-backbone branch with a single ABR"
            )

    def oracle_playbook(
        self, params: OspfAreaRangeSuppressionParams
    ) -> oracle.OraclePlaybook:
        from nika.platforms.routeros.parse import routeros_terse_rows

        host = params.host_name
        branch = self.branch(params)
        area = branch["area"]
        profile = native_router_profile(self.net_env, host)
        area_names = set()

        def names(output):
            area_names.update(
                row["name"]
                for row in routeros_terse_rows(output)
                if row.get("area-id") == area and "name" in row
            )
            return bool(area_names)

        def suppresses(output):
            ranges = []
            if profile == "routeros":
                ranges = [
                    row["prefix"]
                    for row in routeros_terse_rows(output)
                    if row.get("area") in area_names
                    and row.get("advertise") == "no"
                    and row.get("disabled", "no") != "yes"
                    and "prefix" in row
                ]
            elif profile == "iosxr":
                current = None
                for line in output.splitlines():
                    if match := re.match(r"^ area (\S+)", line):
                        current = str(
                            ipaddress.IPv4Address(
                                int(match[1]) if match[1].isdigit() else match[1]
                            )
                        )
                    elif current == area and (
                        match := re.match(r"^  range (\S+)(.*)", line)
                    ):
                        options = match[2].split()
                        if "not-advertise" in options:
                            ranges.append(
                                match[1]
                                if "/" in match[1]
                                else f"{match[1]}/{options[0]}"
                            )
            else:
                ranges = [
                    prefix
                    for token, prefix, options in re.findall(
                        r"^ area (\S+) range (\S+)([^\n]*)", ospf_block(output), re.M
                    )
                    if str(
                        ipaddress.IPv4Address(int(token) if token.isdigit() else token)
                    )
                    == area
                    and "not-advertise" in options.split()
                ]
            return bool(ranges) and all(
                any(
                    ipaddress.IPv4Network(prefix).subnet_of(ipaddress.IPv4Network(r))
                    for r in ranges
                )
                for prefix in branch["prefixes"]
            )

        steps = []
        if profile == "routeros":
            steps.append(
                oracle.router_cli(
                    self.net_env,
                    host,
                    f"Read the live name for OSPF area {area}.",
                    oracle.Check("the configured area ID maps to an area name", names),
                    frr=oracle.vtysh("show running-config"),
                    routeros_command="/routing/ospf/area/print terse",
                )
            )
        steps.extend(
            [
                oracle.router_cli(
                    self.net_env,
                    host,
                    f"Inspect the advertisement policy for OSPF area {area} on {host}.",
                    oracle.Check(
                        "active not-advertise ranges cover this branch in the selected area, distinguishing summary suppression from adjacency loss or route filtering",
                        suppresses,
                    ),
                    frr=oracle.vtysh("show running-config"),
                    iosxr_command="show running-config router ospf",
                    routeros_command="/routing/ospf/area/range/print terse",
                    evidence=True,
                ),
                oracle.router_cli(
                    self.net_env,
                    host,
                    f"Inspect OSPF adjacencies on the ABR {host}.",
                    frr=oracle.vtysh("show ip ospf neighbor"),
                    iosxr_command="show ospf neighbor",
                    routeros_command="/routing/ospf/neighbor/print terse",
                ),
                oracle.router_cli(
                    self.net_env,
                    branch["backbone_observer"],
                    "Inspect summary LSAs outside the suppressed area.",
                    frr=oracle.vtysh("show ip ospf database summary"),
                    iosxr_command="show ospf database summary",
                    routeros_command="/routing/ospf/lsa/print terse",
                ),
            ]
        )
        return oracle.OraclePlaybook(
            f"{host} suppresses the branch prefixes with OSPF area {area} address ranges.",
            steps,
        )

    def branch(self, params):
        area = params.area
        area = str(ipaddress.IPv4Address(int(area) if area.isdigit() else area))
        branch = ospf_area_branches(self.net_env).get((params.host_name, area))
        if not branch or not branch["backbone_observer"]:
            raise RuntimeCapabilityError(
                "No independently advertised OSPF branch for this ABR and area"
            )
        return branch

    def _ranges(self, host, area):
        ops = native_fault_ops(self, host, "ospf_area_ranges")
        if ops is not None:
            return ops.ospf_area_ranges(area)
        config = self.runtime.exec(host, "vtysh -c 'show running-config'")
        return {
            prefix: "not-advertise" in options.split()
            for a, prefix, options in re.findall(
                r"^ area (\S+) range (\S+)([^\n]*)", ospf_block(config), re.M
            )
            if str(ipaddress.IPv4Address(int(a) if a.isdigit() else a)) == area
        }

    def _set_ranges(self, host, area, ranges, suppress):
        ops = native_fault_ops(self, host, "set_ospf_area_ranges")
        if ops is not None:
            ops.set_ospf_area_ranges(area, ranges, suppress)
        else:
            lines = [
                f"area {area} range {prefix} not-advertise"
                if suppress
                else f"no area {area} range {prefix}"
                for prefix in ranges
            ]
            self.runtime.exec(host, frr_config_command("router ospf", *lines))
            frr_save_config(self.runtime, host)

    def inject_fault(self, params):
        from nika.failures.routing_control_plane.ospf_range_probes import (
            area_range_baseline,
        )

        branch = self.branch(params)
        if self._ranges(params.host_name, branch["area"]):
            raise RuntimeCapabilityError(
                "Target OSPF area already has configured ranges"
            )
        # Normal injection also rejects a target with no healthy inter-area routes.
        baseline = getattr(self, "_audit_ospf_range", None)
        if not baseline or baseline["host"] != params.host_name:
            ok, details = area_range_baseline(self, params)
            if not ok:
                raise RuntimeCapabilityError(
                    f"OSPF branch has no healthy suppression baseline: {details}"
                )
        self.suppressed_ranges = branch["ranges"]
        self._set_ranges(params.host_name, branch["area"], self.suppressed_ranges, True)

    def verify_fault(self, params):
        branch = self.branch(params)
        running = self._ranges(params.host_name, branch["area"])
        return build_verify_result(
            self,
            all(running.get(p) is True for p in branch["ranges"]),
            {
                "host": params.host_name,
                "area": branch["area"],
                "ranges": running,
            },
        )

    def recover_fault(self, params):
        from nika.failures.routing_control_plane.ospf_range_probes import (
            area_range_restored,
        )

        branch = self.branch(params)
        self._set_ranges(
            params.host_name,
            branch["area"],
            getattr(self, "suppressed_ranges", []),
            False,
        )
        ok, details = area_range_restored(self, params)
        running = self._ranges(params.host_name, branch["area"])
        removed = not any(p in running for p in branch["ranges"])
        return {"verified": ok and removed, "details": details}
