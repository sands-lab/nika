import ipaddress
import json
import re

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.rca.inventory import linked_routers
from nika.failures.routing_control_plane import ospf_oracle
from nika.failures.support.frr import FRR_CONF, frr_config_command
from nika.failures.support.oracle import OraclePlaybook, srl_cli
from nika.failures.support.ospf import ospf_health, routing_restored, srl_restore_lines
from nika.failures.support.ospf_config import frr_binding_views, ospf_area_bindings
from nika.failures.support.recovery import FileSnapshot
from nika.failures.support.srlinux import srl_api
from nika.platforms.fault_ops import native_fault_ops
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.polling import wait_until


def _ospf_config_key(value):
    """Compare OSPF configuration with unordered YANG lists."""
    if isinstance(value, dict):
        return {key: _ospf_config_key(item) for key, item in value.items()}
    if isinstance(value, list):
        return sorted(
            (_ospf_config_key(item) for item in value),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
    return value


class OSPFAreaMisconfigParams(BaseModel):
    """Parameters for injecting an OSPF area misconfiguration fault."""

    host_name: str = Field(description="Target router host name.")


class OSPFAreaMisconfig(HostFailure):
    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.routing_control_plane import ospf_probes as probes

        return CustomProbes(
            baseline=probes.ospf_baseline, symptom=probes.ospf_some_lost
        )

    root_cause_name = "ospf_area_misconfiguration"
    CONFUSABLE_WITH = ("ospf_area_range_suppression", "ospf_stub_area_mismatch")
    description = "OSPF area is misconfigured between neighbors."
    effect_protocol = "ospf"
    supported_backends = ("kathara", "containerlab")

    TAGS = ["ospf"]
    native_router_operations = frozenset(
        {"ospf_interface_areas", "renumber_ospf_area", "save_config", "restore_config"}
    )

    Params = OSPFAreaMisconfigParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": ctx.router0}

    @classmethod
    def routing_validation_handler(cls):
        from ipaddress import IPv4Network

        from nika.failures.support.ospf_config import ospf_networks
        from nika.net_env.experiment_spec import RoutingFailureCheck
        from nika.net_env.routing.igp.frr import render_frr_conf
        from nika.net_env.routing_checks import FailureCheckHandler
        from nika.net_env.synthesis.changes import DesignChange

        def _build(design, case, ctx):
            target = case["inject"]["host_name"]
            name = "benchmark-area-" + target
            if name in ctx.states:
                return None
            env = design.env
            removed = {
                link.link_id
                for link in design.links
                if target in (link.endpoint_a, link.endpoint_b)
            }
            affected_paths = design.paths_without(removed)
            affected_contract = design.contract(removed)
            affected = design.intents_with_paths(affected_contract, affected_paths)
            by_id = {i.id: i for i in affected}
            failed = sorted(
                i.id
                for i in design.intents_with_paths(design.healthy, design.paths)
                if i.id not in by_id
                or by_id[i.id].property == "isolation"
                or i.route_next_hops != by_id[i.id].route_next_hops
            )
            if env.device_profile == "sonic":
                config = env.sonic_routers[target].frr_conf
            elif env.device_profile == "nokia_srlinux":
                node = design.nodes[target]
                config = render_frr_conf(
                    node, igp=env.plan.igp, interfaces=node.interfaces
                )
            else:
                config = design.nodes[target].frr_conf
            old = (
                "router ospf\n"
                + config.split("router ospf\n", 1)[1].split("\n!", 1)[0]
                + "\n"
            )
            statements = ospf_networks(old)
            correct_area = statements[0][1]
            wrong_area = "66" if correct_area != "66" else "99"
            new = old
            changes = []
            for prefix, area in statements:
                if area != correct_area:
                    continue
                new = new.replace(
                    f"network {prefix} area {area}\n",
                    f"network {prefix} area {wrong_area}\n",
                )
                changes.append(
                    DesignChange(
                        kind="interface_area",
                        node=target,
                        prefix=str(IPv4Network(prefix, strict=False)),
                        area=wrong_area,
                    )
                )
            ctx.states[name] = affected_paths
            return RoutingFailureCheck(
                name=name,
                failure=case["failure"],
                params=case["inject"],
                restore_nodes=(target,),
                requirements=affected_contract,
                expected_failed_ids=tuple(failed),
                static_edits={target: (old, new)},
                changes=tuple(changes),
            )

        return FailureCheckHandler(build=_build)

    def _inject_native(self, params: OSPFAreaMisconfigParams, ops) -> None:
        # Move the router's first area to a wrong area ID, the native form of
        # rewriting FRR ``network ... area`` statements.
        areas = ops.ospf_interface_areas()
        if not areas:
            raise RuntimeError(f"Could not find OSPF area on {params.host_name}")
        self._orig_areas = set(areas)
        self._ospf_native_config = ops.save_config()
        correct_area = areas[0]
        wrong_area = "0.0.0.66" if correct_area != "0.0.0.66" else "0.0.0.99"
        self._area_move = (correct_area, wrong_area)
        ops.renumber_ospf_area(correct_area, wrong_area)
        self.logger.info(
            f"Injected OSPF area misconfiguration on {params.host_name} from "
            f"area {correct_area} to {wrong_area}."
        )

    def oracle_playbook(self, params: OSPFAreaMisconfigParams) -> OraclePlaybook:
        host = params.host_name
        return ospf_oracle.area_playbook(
            self.net_env, host, linked_routers(self.net_env, host)
        )

    def inject_fault(self, params: OSPFAreaMisconfigParams):
        if srl_cli(self.net_env, params.host_name):
            host = params.host_name
            api = srl_api(self.runtime)
            instance = api.srl_protocol_instance(host, "ospf", state=False)
            self._srl_area_before = instance
            self._srl_area_health = ospf_health(self, host)
            area = instance["area"][0]["area-id"]
            used = {item["area-id"] for item in instance["area"]}
            candidate = 66
            while str(ipaddress.IPv4Address(candidate)) in used:
                candidate += 1
            wrong = str(ipaddress.IPv4Address(candidate))
            self._area_move = area, wrong
            base = f"/network-instance default protocols ospf instance {instance['name']} area"
            self._srl_area_restore = srl_restore_lines(api, host, f"{base} {area}")
            if not self._srl_area_restore:
                raise RuntimeCapabilityError(f"No OSPF area configuration on {host}")
            api.srl_configure(
                host,
                f"delete {base} {area}",
                *(
                    line.replace(f" area {area}", f" area {wrong}", 1)
                    for line in self._srl_area_restore
                ),
            )
            return
        ops = native_fault_ops(self, params.host_name, "renumber_ospf_area")
        if ops is not None:
            self._inject_native(params, ops)
            return
        running_cfg = self.runtime.exec(
            params.host_name, "vtysh -c 'show running-config'"
        )
        statements, interface_bindings = ospf_area_bindings(running_cfg)
        self._area_original_bindings = (statements, interface_bindings)
        self._ospf_file = FileSnapshot.capture(self.runtime, params.host_name, FRR_CONF)
        if not statements and not interface_bindings:
            raise RuntimeError(f"Could not find OSPF area on {params.host_name}")
        correct_area = (statements or interface_bindings)[0][-1]
        wrong_area = "66" if correct_area != "66" else "99"
        self._area_move = (correct_area, wrong_area)
        # Keep the original area set in memory; a .bak file would expose it.
        self._orig_areas = {binding[-1] for binding in statements + interface_bindings}
        # Move the bindings in the running daemon (no restart), then keep the
        # startup file consistent with it.
        self._move_frr_area(params.host_name, restore=False)
        if statements:
            self.runtime.exec(
                params.host_name,
                f"sed -i -E 's/(area ){correct_area}$/\\1{wrong_area}/g' {FRR_CONF}",
            )
        else:
            self.runtime.exec(
                params.host_name,
                "sed -i -E "
                f"'s/^([[:space:]]*ip ospf area ){re.escape(correct_area)}$/\\1{wrong_area}/' "
                f"{FRR_CONF}",
            )
        self.logger.info(
            f"Injected OSPF area misconfiguration on {params.host_name} from area {correct_area} to {wrong_area}."
        )

    def _move_frr_area(self, host: str, *, restore: bool) -> None:
        """Apply or reverse the move using only the original area's bindings."""
        networks, interfaces = self._area_original_bindings
        original, wrong = self._area_move
        source, target = (wrong, original) if restore else (original, wrong)
        commands = ["router ospf"] if networks else []
        for name, area in networks or interfaces:
            if area != original:
                continue
            if not networks:
                commands.append(f"interface {name}")
            setting = f"network {name}" if networks else "ip ospf"
            commands.append(f"no {setting} area {source}")
            commands.append(f"{setting} area {target}")
            if restore and not networks:
                commands.append("exit")
        self.runtime.exec(host, frr_config_command(*commands))

    def recover_fault(self, params: OSPFAreaMisconfigParams) -> dict:
        move = getattr(self, "_area_move", None)
        if move is None:
            return build_verify_result(self, False, {"error": "no_recovery_snapshot"})
        if srl_cli(self.net_env, params.host_name):
            host = params.host_name
            api = srl_api(self.runtime)
            instance = self._srl_area_before
            base = f"/network-instance default protocols ospf instance {instance['name']} area"
            api.srl_configure(host, f"delete {base} {move[1]}", *self._srl_area_restore)

            restored = wait_until(
                lambda: routing_restored(self, {host: self._srl_area_health}),
                120,
                interval_s=3,
            )
            return build_verify_result(
                self,
                restored
                and _ospf_config_key(
                    api.srl_protocol_instance(host, "ospf", state=False)
                )
                == _ospf_config_key(instance),
                {"host": host, "routing_restored": restored},
            )
        ops = native_fault_ops(self, params.host_name, "renumber_ospf_area")
        if ops is not None:
            ops.restore_config(self._ospf_native_config)
            restored = set(ops.ospf_interface_areas()) == self._orig_areas
        else:
            self._move_frr_area(params.host_name, restore=True)
            self._ospf_file.restore(self.runtime, params.host_name)
            current = self.runtime.exec(
                params.host_name, "vtysh -c 'show running-config'"
            )
            restored = ospf_area_bindings(current) == self._area_original_bindings
        return build_verify_result(
            self,
            bool(restored),
            {"host": params.host_name, "bindings_restored": bool(restored)},
        )

    def verify_fault(self, params: OSPFAreaMisconfigParams) -> dict:
        """Verify that the original OSPF area bindings moved to a different area."""
        if srl_cli(self.net_env, params.host_name):
            from copy import deepcopy

            before = getattr(self, "_srl_area_before", None)
            move = getattr(self, "_area_move", None)
            if before is None or move is None:
                return build_verify_result(
                    self, False, {"error": "no_recovery_snapshot"}
                )
            expected = deepcopy(before)
            original, wrong = move
            for area in expected["area"]:
                if area["area-id"] == original:
                    area["area-id"] = wrong
            current = srl_api(self.runtime).srl_protocol_instance(
                params.host_name, "ospf", state=False
            )
            return build_verify_result(
                self,
                _ospf_config_key(current) == _ospf_config_key(expected),
                {"host": params.host_name, "area_move": self._area_move},
            )
        ops = native_fault_ops(self, params.host_name, "ospf_interface_areas")
        if ops is not None:
            orig_areas = set(getattr(self, "_orig_areas", None) or ())
            running_areas = set(ops.ospf_interface_areas())
            details = {
                "host": params.host_name,
                "orig_areas": sorted(orig_areas),
                "running_areas": sorted(running_areas),
            }
            # A provider persists the change itself; verify the running daemon.
            return build_verify_result(
                self, bool(running_areas) and running_areas != orig_areas, details
            )
        startup, running = frr_binding_views(self.runtime, params.host_name)
        file_areas = {area for bindings in startup for _, area in bindings}
        running_areas = {area for bindings in running for _, area in bindings}
        orig_areas = set(getattr(self, "_orig_areas", None) or ())
        verified = bool(orig_areas and file_areas and running_areas) and (
            file_areas != orig_areas and running_areas != orig_areas
        )
        return build_verify_result(
            self,
            verified,
            {
                "host": params.host_name,
                "file_areas": list(file_areas),
                "orig_areas": list(orig_areas),
                "running_areas": list(running_areas),
            },
        )
