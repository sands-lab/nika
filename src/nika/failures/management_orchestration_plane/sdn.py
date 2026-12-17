"""SDN controller / southbound failure implementations (ONOS)."""

import json
import re
import shlex
import time

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.management_orchestration_plane.sdn_helpers import (
    _DEVICES_UNAVAILABLE,
    _DISCONNECT_WAIT_SEC,
    ONOS_OF_PORT_DEFAULT,
    ONOS_OF_PORT_MISMATCH,
    _active_onos_apps,
    _benchmark_controller,
    _datapath_id,
    _disconnected,
    _flow_policy,
    _group_policy,
    _listeners,
    _probe_switch,
    _restore_onos_apps,
    _southbound_drop_present,
    _southbound_drop_rule,
    _switch_channel,
    _tcp_listening,
)
from nika.failures.support.benchmark_targets import choice, require_model
from nika.failures.support.nft_recovery import NftDropRecovery
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    all_of,
    contains,
    lacks,
    nft_rule,
    onos,
    shell,
)
from nika.failures.support.recovery import checked_exec
from nika.net_env.capabilities import SdnFabricCapability, require_sdn_fabric
from nika.net_env.clos.design import ClosFabricModel
from nika.utils.logger import system_logger
from nika.utils.polling import wait_until

logger = system_logger

__all__ = [
    "ONOS_OF_PORT_DEFAULT",
    "ONOS_OF_PORT_MISMATCH",
    "SDNControllerCrash",
    "SDNControllerCrashParams",
    "SouthboundPortBlock",
    "SouthboundPortBlockParams",
    "SouthboundPortMismatch",
    "SouthboundPortMismatchParams",
    "SwitchDatapathIdConflict",
    "SwitchDatapathIdConflictParams",
]


def _saved_rest_policy(
    runtime, sdn: SdnFabricCapability
) -> tuple[list[dict], list[dict]]:
    # ONOS rebuilds discovery rules; retain the authored REST policy.
    flows = [
        _flow_policy(flow)
        for flow in sdn.onos_flow_snapshot(runtime).get("flows", [])
        if flow.get("appId") == "org.onosproject.rest"
    ]
    groups = [
        {"deviceId": group["deviceId"], **_group_policy(group)}
        for group in sdn.onos_group_snapshot(runtime).get("groups", [])
        if group.get("appId") == "org.onosproject.rest"
    ]
    return flows, groups


def _rest_policy_present(runtime, sdn: SdnFabricCapability, saved) -> bool:
    current = _saved_rest_policy(runtime, sdn)
    return all(
        {json.dumps(item, sort_keys=True) for item in wanted}.issubset(
            json.dumps(item, sort_keys=True) for item in actual
        )
        for wanted, actual in zip(saved, current, strict=True)
    )


def _restore_rest_policy(runtime, sdn: SdnFabricCapability, saved) -> bool:
    flows, groups = saved
    current_flows, current_groups = _saved_rest_policy(runtime, sdn)
    for kind, wanted, current in (
        ("groups", groups, current_groups),
        ("flows", flows, current_flows),
    ):
        present = {json.dumps(item, sort_keys=True) for item in current}
        operations = []
        for item in wanted:
            if json.dumps(item, sort_keys=True) in present:
                continue
            body = (
                {key: value for key, value in item.items() if key != "deviceId"}
                if kind == "groups"
                else item
            )
            operations.append(("POST", f"/onos/v1/{kind}/{item['deviceId']}", body))
        if operations:
            sdn.onos_batch_resilient(runtime, operations, operation=f"recover {kind}")

    return wait_until(
        lambda: _rest_policy_present(runtime, sdn, saved), 60, interval_s=2
    )


class SDNControllerCrashParams(BaseModel):
    """Parameters for injecting an SDN controller crash fault."""

    host_name: str = Field(description="Target SDN controller host name.")


class SDNControllerCrash(HostFailure):
    failure_domain = FailureDomain.MANAGEMENT_ORCHESTRATION_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        return CustomProbes(
            baseline=lambda f, p: (
                require_sdn_fabric(f.net_env).symptom_probes().controller_serving(f, p)
            ),
            symptom=lambda f, p: (
                require_sdn_fabric(f.net_env).symptom_probes().controller_lost(f, p)
            ),
        )

    root_cause_name = "sdn_controller_crash"
    description = "SDN controller is down."
    TAGS = ["sdn"]

    Params = SDNControllerCrashParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return _benchmark_controller(ctx)

    def inject_fault(self, params: SDNControllerCrashParams):
        sdn = require_sdn_fabric(self.net_env)
        self._controller_switch_state = sdn.switch_controller_state(self.runtime)
        self._controller_was_running = not self.verify_fault(params)["verified"]
        self._controller_policy = (
            _saved_rest_policy(self.runtime, sdn)
            if self._controller_was_running
            else ([], [])
        )
        self._controller_apps = (
            _active_onos_apps(self.runtime, sdn)
            if self._controller_was_running
            else set()
        )
        self._controller_ports = (
            sdn.get_openflow_listen_ports(self.runtime)
            if self._controller_was_running
            else None
        )
        # ONOS: JVM plus the karaf wrapper (/bin/sh .../bin/karaf server).
        # PID 1 is a keeper (sleep infinity); SIGKILL leaves exec for verify.
        # Bracket patterns avoid pkill matching the Kathara/docker exec shell
        # argv (which embeds this command string and would suicide before kill).
        self.runtime.exec(
            params.host_name,
            "pkill -9 -f '[o]rg.apache.karaf' 2>/dev/null || true; "
            "pkill -9 -f '[o]nos-service' 2>/dev/null || true; "
            "pkill -9 -f '[j]ava.*karaf' 2>/dev/null || true; "
            "pkill -9 -f '[a]pache-karaf' 2>/dev/null || true; "
            "pkill -9 -f '[/]bin/karaf' 2>/dev/null || true; "
            "pkill -9 -f '[k]araf server' 2>/dev/null || true; "
            "sleep 3",
        )

    def oracle_playbook(self, params: SDNControllerCrashParams) -> OraclePlaybook:
        host = params.host_name
        switch = _probe_switch(self.net_env)
        return OraclePlaybook(
            finding=(
                f"The ONOS controller process on {host} is gone, so its "
                "OpenFlow and REST endpoints are closed and no switch has a "
                "controller session."
            ),
            steps=[
                _switch_channel(
                    switch,
                    f"Check the controller session of {switch}.",
                    _disconnected(ONOS_OF_PORT_DEFAULT),
                ),
                # No REST query: with the controller gone it can only fail, and
                # the listener step below shows that REST port 8181 is closed.
                shell(
                    host,
                    "if out=$(ps -eo pid,stat,args 2>&1); then "
                    "echo \"$out\" | awk '$2 !~ /^Z/' "
                    "| grep -E '[k]araf|[j]ava' || echo NO_CONTROLLER_PROCESS; "
                    'else echo "ps failed: $out"; fi',
                    f"Look for the ONOS (Karaf/Java) process on {host}.",
                    contains(r"^NO_CONTROLLER_PROCESS$", "no live ONOS process"),
                    evidence=True,
                ),
                _listeners(
                    host,
                    f"{ONOS_OF_PORT_DEFAULT}|{ONOS_OF_PORT_MISMATCH}|8181",
                    f"Check the OpenFlow and REST listeners on {host}.",
                    contains(r"^NO_LISTENER$", "nothing listens on 6653, 6633 or 8181"),
                    evidence=True,
                ),
            ],
        )

    def recover_fault(self, params: SDNControllerCrashParams) -> dict:
        host = params.host_name
        was_running = getattr(self, "_controller_was_running", None)
        if was_running is None:
            return build_verify_result(self, False, {"error": "no_recovery_snapshot"})
        if not was_running:
            return build_verify_result(
                self,
                self.verify_fault(params)["verified"],
                {"host": host, "original_service_running": False},
            )
        sdn = require_sdn_fabric(self.net_env)
        checked_exec(
            self.runtime,
            host,
            "cd /root/onos && if ! pgrep -f '[o]rg.apache.karaf.main.Main' >/dev/null 2>&1; then setsid /root/onos/bin/onos-service server >/tmp/onos-service.log 2>&1 < /dev/null & fi",
        )

        if not sdn.wait_for_onos(self.runtime, timeout_sec=180, stable_checks=2):
            return build_verify_result(
                self, False, {"host": host, "error": "controller_rest_unavailable"}
            )
        if not _restore_onos_apps(self.runtime, sdn, self._controller_apps):
            return build_verify_result(
                self, False, {"host": host, "error": "controller_apps_not_restored"}
            )
        policy_restored = not any(self._controller_policy) or _rest_policy_present(
            self.runtime, sdn, self._controller_policy
        )
        policy_error = None
        if not policy_restored:
            # Rediscover devices before replaying their policy, then restore the listener mismatch.
            target_ports = {
                int(info["target"].rpartition(":")[2])
                for info in self._controller_switch_state.values()
                if info["target"].rpartition(":")[2].isdigit()
            }
            try:
                if self._controller_ports is not None:
                    sdn.set_openflow_listen_ports(
                        self.runtime, sorted(target_ports | set(self._controller_ports))
                    )
                if sdn.wait_for_of_sessions(
                    self.runtime,
                    require_model(self.net_env, ClosFabricModel),
                    timeout_sec=120,
                ):
                    policy_restored = _restore_rest_policy(
                        self.runtime, sdn, self._controller_policy
                    )
                else:
                    policy_error = "controller_devices_not_discovered"
            except Exception as exc:  # noqa: BLE001
                policy_error = str(exc)
        if self._controller_ports is not None:
            # Restore temporary listeners before any failed readback can return.
            sdn.set_openflow_listen_ports(self.runtime, self._controller_ports)
            refused_ports = {
                int(previous["target"].rpartition(":")[2])
                for previous in self._controller_switch_state.values()
                if previous["is_connected"] == "false"
                and previous["target"].rpartition(":")[2].isdigit()
                and int(previous["target"].rpartition(":")[2])
                not in self._controller_ports
            }
            if not wait_until(
                lambda: (
                    sdn.get_openflow_listen_ports(self.runtime)
                    == self._controller_ports
                    and all(
                        not _tcp_listening(self.runtime, host, port)
                        for port in refused_ports
                    )
                ),
                60,
                interval_s=2,
            ):
                return build_verify_result(
                    self,
                    False,
                    {"host": host, "error": "controller_listeners_not_restored"},
                )
        # A restarted ONOS can briefly accept a previously mismatched switch.
        # Reset those sessions after restoring the original listeners.
        current = sdn.switch_controller_state(self.runtime)
        for switch, previous in self._controller_switch_state.items():
            if (
                previous["is_connected"] == "false"
                and current.get(switch, {}).get("is_connected") == "true"
            ):
                target = shlex.quote(previous["target"])
                checked_exec(
                    self.runtime,
                    switch,
                    f"for br in $(ovs-vsctl list-br); do ovs-vsctl set-controller $br tcp:127.0.0.1:1 && ovs-vsctl set-controller $br {target} || exit; done",
                )

        def connected():
            state = sdn.switch_controller_state(self.runtime)
            return (
                _tcp_listening(self.runtime, host, 8181)
                and all(
                    _tcp_listening(self.runtime, host, port)
                    for port in (self._controller_ports or [])
                )
                and all(
                    state.get(name, {}).get("is_connected") == previous["is_connected"]
                    for name, previous in self._controller_switch_state.items()
                )
            )

        channels_restored = wait_until(connected, 180, interval_s=2)
        return build_verify_result(
            self,
            channels_restored and policy_restored,
            {
                "host": host,
                "controller_channels_restored": channels_restored,
                "controller_policy_restored": policy_restored,
                "policy_error": policy_error,
            },
        )

    def verify_fault(self, params: SDNControllerCrashParams) -> dict:
        try:
            output = self.runtime.exec(
                params.host_name,
                "pgrep -af '[o]nos-service|[k]araf|[j]ava.*onos' 2>&1; "
                "rc=$?; echo pgrep_status=$rc",
            ).strip()
        except Exception as exc:  # noqa: BLE001
            return build_verify_result(
                self, False, {"host": params.host_name, "error": str(exc)}
            )
        # pgrep returns 1 for no match. An empty response or command failure
        # cannot confirm the controller stopped.
        lines = output.splitlines()
        stopped = lines == ["pgrep_status=1"] or (
            len(lines) > 1
            and lines[-1] == "pgrep_status=0"
            and all("<defunct>" in line for line in lines[:-1])
        )
        return build_verify_result(
            self, stopped, {"host": params.host_name, "pgrep_output": output}
        )


class SouthboundPortBlockParams(BaseModel):
    """Parameters for injecting a southbound port block fault."""

    host_name: str = Field(description="Target SDN controller host name.")
    southbound_port: int = Field(
        default=ONOS_OF_PORT_DEFAULT, description="Port to block."
    )


class SouthboundPortBlock(HostFailure):
    """A firewall on the controller drops its OpenFlow port.

    ONOS keeps listening on the port; switch connection attempts time out.
    """

    failure_domain = FailureDomain.MANAGEMENT_ORCHESTRATION_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        return CustomProbes(
            baseline=lambda f, p: (
                require_sdn_fabric(f.net_env).symptom_probes().controller_serving(f, p)
            ),
            symptom=lambda f, p: (
                require_sdn_fabric(f.net_env).symptom_probes().controller_lost(f, p)
            ),
        )

    root_cause_name = "southbound_port_block"
    description = "Controller southbound channel port is blocked."
    TAGS = ["sdn"]

    Params = SouthboundPortBlockParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        params = _benchmark_controller(ctx)
        params["southbound_port"] = "6653"
        return params

    def inject_fault(self, params: SouthboundPortBlockParams):
        sdn = require_sdn_fabric(self.net_env)
        self._southbound_switch_state = sdn.switch_controller_state(self.runtime)
        self._southbound_recovery = NftDropRecovery()
        self._southbound_recovery.add(
            self.runtime,
            params.host_name,
            _southbound_drop_rule(params.southbound_port),
        )

    def oracle_playbook(self, params: SouthboundPortBlockParams) -> OraclePlaybook:
        host, port = params.host_name, int(params.southbound_port)
        switch = _probe_switch(self.net_env)
        return OraclePlaybook(
            finding=(
                f"A firewall rule on {host} drops TCP port {port}, so switches "
                "cannot reach the running ONOS OpenFlow listener."
            ),
            steps=[
                _switch_channel(
                    switch,
                    f"Check the controller session of {switch}.",
                    _disconnected(port),
                ),
                OracleStep(
                    "List the switches ONOS knows and their availability.",
                    "sdn_onos_rest",
                    {"path": "/onos/v1/devices"},
                    _DEVICES_UNAVAILABLE,
                    evidence=True,
                    attempts=6,
                    interval_sec=10,
                ),
                _listeners(
                    host,
                    str(port),
                    f"Confirm ONOS still listens on TCP {port}.",
                    contains(rf"LISTEN.*:{port}\b", f"ONOS listens on {port}"),
                    evidence=True,
                ),
                nft_rule(
                    host,
                    rf"tcp dport {port} (drop|reject)",
                    f"Inspect the packet filter on {host}.",
                ),
            ],
        )

    def recover_fault(self, params: SouthboundPortBlockParams) -> dict:
        recovery = getattr(self, "_southbound_recovery", None)
        if recovery is None:
            return build_verify_result(self, False, {"error": "no_recovery_snapshot"})
        rules_removed = recovery.restore(self.runtime)
        restored = rules_removed
        originally_connected = {
            name
            for name, info in self._southbound_switch_state.items()
            if info["is_connected"] == "true"
        }
        if restored and originally_connected:

            def channels_restored():
                state = require_sdn_fabric(self.net_env).switch_controller_state(
                    self.runtime
                )
                return all(
                    state.get(name, {}).get("is_connected") == "true"
                    for name in originally_connected
                )

            restored = wait_until(channels_restored, 90, interval_s=2)
        return build_verify_result(
            self,
            restored,
            {
                "host": params.host_name,
                "owned_rules_removed": rules_removed,
                "controller_channels_restored": restored,
            },
        )

    def verify_fault(self, params: SouthboundPortBlockParams) -> dict:
        blocked = _southbound_drop_present(
            self.runtime, params.host_name, params.southbound_port
        )
        listening = _tcp_listening(
            self.runtime, params.host_name, params.southbound_port
        )
        return build_verify_result(
            self,
            blocked and listening,
            {
                "host": params.host_name,
                "port": params.southbound_port,
                "drop_rule_present": blocked,
                "controller_listening": listening,
            },
        )


class SouthboundPortMismatchParams(BaseModel):
    """Parameters for injecting a southbound port mismatch fault."""

    host_name: str = Field(description="Target SDN controller host name.")
    mismatched_port: int = Field(
        default=ONOS_OF_PORT_MISMATCH,
        description="Only OpenFlow port the controller listens on after the change.",
    )
    original_port: int = Field(
        default=ONOS_OF_PORT_DEFAULT,
        description="OpenFlow port the switches keep targeting.",
    )


class SouthboundPortMismatch(HostFailure):
    """The controller's OpenFlow listener no longer matches the switch config.

    ONOS ``openflowPorts`` is changed to ``mismatched_port`` only. Switches
    still target ``original_port`` and are refused. No firewall rule is added.
    """

    failure_domain = FailureDomain.MANAGEMENT_ORCHESTRATION_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        return CustomProbes(
            baseline=lambda f, p: (
                require_sdn_fabric(f.net_env).symptom_probes().controller_serving(f, p)
            ),
            symptom=lambda f, p: (
                require_sdn_fabric(f.net_env).symptom_probes().controller_lost(f, p)
            ),
        )

    root_cause_name = "southbound_port_mismatch"
    description = "Controller southbound listen port mismatches switch config."
    TAGS = ["sdn"]

    Params = SouthboundPortMismatchParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        params = _benchmark_controller(ctx)
        params["mismatched_port"] = "6633"
        params["original_port"] = "6653"
        return params

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._original_listen_ports: list[int] | None = None

    def _switch_targets_original(
        self, params: SouthboundPortMismatchParams
    ) -> tuple[dict[str, dict[str, str]], bool, bool]:
        state = require_sdn_fabric(self.net_env).switch_controller_state(self.runtime)
        suffix = f":{params.original_port}"
        targeting = [s for s in state.values() if s["target"].endswith(suffix)]
        all_target_original = bool(state) and len(targeting) == len(state)
        none_connected = all(s["is_connected"] != "true" for s in targeting)
        return state, all_target_original, none_connected

    def _wait_disconnected(self, params: SouthboundPortMismatchParams) -> bool:
        deadline = time.monotonic() + _DISCONNECT_WAIT_SEC
        while time.monotonic() < deadline:
            _, _, none_connected = self._switch_targets_original(params)
            if none_connected and not _tcp_listening(
                self.runtime, params.host_name, params.original_port
            ):
                return True
            time.sleep(2.0)
        return False

    def _reset_stale_switch_sessions(self, params: SouthboundPortMismatchParams):
        """Drop sessions a switch opened while ONOS was restarting listeners.

        ONOS briefly re-binds ``original_port`` while applying the new
        ``openflowPorts``; switches that reconnect in that window keep an
        accepted channel after the listener is gone. Point each bridge at a
        refused placeholder and back to its unchanged target so the next
        connect attempt hits the refused port, as a steady-state mismatch
        would. OVS flushes all flows when a bridge is left with no controller,
        so the controller set never becomes empty.
        """
        state = require_sdn_fabric(self.net_env).switch_controller_state(self.runtime)
        suffix = f":{params.original_port}"
        for switch, info in state.items():
            if info["is_connected"] != "true" or not info["target"].endswith(suffix):
                continue
            target = info["target"]
            self.runtime.exec(
                switch,
                f"for br in $(ovs-vsctl list-br); do "
                f"ovs-vsctl set-controller $br tcp:127.0.0.1:{params.original_port} "
                f"&& ovs-vsctl set-controller $br {target}; "
                f"done",
            )

    def inject_fault(self, params: SouthboundPortMismatchParams):
        if params.mismatched_port == params.original_port:
            raise ValueError("mismatched_port must differ from original_port")
        sdn = require_sdn_fabric(self.net_env)
        self._original_switch_state = sdn.switch_controller_state(self.runtime)
        self._original_listen_ports = sdn.get_openflow_listen_ports(self.runtime)
        sdn.set_openflow_listen_ports(self.runtime, [params.mismatched_port])
        # ONOS restarts its listeners; wait until switches drop their sessions.
        if not self._wait_disconnected(params):
            self._reset_stale_switch_sessions(params)
            self._wait_disconnected(params)
        logger.info(
            "Set ONOS openflowPorts on %s from %s to %s",
            params.host_name,
            self._original_listen_ports,
            params.mismatched_port,
        )

    def oracle_playbook(self, params: SouthboundPortMismatchParams) -> OraclePlaybook:
        host = params.host_name
        configured, listening = int(params.original_port), int(params.mismatched_port)
        switch = _probe_switch(self.net_env)
        return OraclePlaybook(
            finding=(
                f"ONOS on {host} listens for OpenFlow only on {listening} while "
                f"the switches still connect to {configured}, so every switch "
                "is refused."
            ),
            steps=[
                _switch_channel(
                    switch,
                    f"Check which controller port {switch} targets and its session.",
                    _disconnected(configured),
                    evidence=True,
                ),
                _listeners(
                    host,
                    f"{configured}|{listening}",
                    f"Compare the OpenFlow listeners on {host}.",
                    all_of(
                        contains(
                            rf"LISTEN.*:{listening}\b", f"ONOS listens on {listening}"
                        ),
                        lacks(rf":{configured}\b", f"nothing listens on {configured}"),
                    ),
                    evidence=True,
                ),
                onos(
                    "/onos/v1/configuration/"
                    "org.onosproject.openflow.controller.impl.OpenFlowControllerImpl",
                    "Read the ONOS OpenFlow controller configuration.",
                    contains(
                        rf'"openflowPorts":\s*"{listening}"',
                        f"openflowPorts is set to {listening} only",
                    ),
                    evidence=True,
                ),
                shell(
                    host,
                    "if rules=$(nft list ruleset 2>&1); then "
                    "echo \"$rules\" | grep -E 'dport' || echo NO_PORT_RULES; "
                    'else echo "nft failed: $rules"; fi',
                    f"Rule out a port filter on {host}.",
                    all_of(
                        contains(r"dport|^NO_PORT_RULES$", "the ruleset was read"),
                        lacks(r"nft failed", "nft ran"),
                        lacks(
                            rf"dport {configured}\b.*(drop|reject)",
                            f"no filter drops port {configured}",
                        ),
                    ),
                    evidence=True,
                ),
            ],
        )

    def recover_fault(self, params: SouthboundPortMismatchParams) -> dict:
        sdn = require_sdn_fabric(self.net_env)
        ports = getattr(self, "_original_listen_ports", None)
        if ports is None:
            return build_verify_result(self, False, {"error": "no_recovery_snapshot"})
        sdn.set_openflow_listen_ports(self.runtime, ports)

        def connected():
            state = sdn.switch_controller_state(self.runtime)
            return (
                sdn.get_openflow_listen_ports(self.runtime) == ports
                and all(
                    _tcp_listening(self.runtime, params.host_name, port)
                    for port in ports
                )
                and bool(state)
                and all(
                    state.get(name, {}).get("is_connected") == "true"
                    for name, original in self._original_switch_state.items()
                    if original["is_connected"] == "true"
                )
            )

        restored = wait_until(connected, 90, interval_s=2)
        return build_verify_result(
            self,
            restored,
            {
                "host": params.host_name,
                "openflow_ports": ports,
                "controller_channels_restored": restored,
            },
        )

    def verify_fault(self, params: SouthboundPortMismatchParams) -> dict:
        ports = require_sdn_fabric(self.net_env).get_openflow_listen_ports(self.runtime)
        config_mismatched = ports is not None and params.original_port not in ports
        original_listening = _tcp_listening(
            self.runtime, params.host_name, params.original_port
        )
        mismatched_listening = _tcp_listening(
            self.runtime, params.host_name, params.mismatched_port
        )
        # The artifact is the listener config and the switch targets it no
        # longer matches. Whether switches are connected is the symptom.
        state, all_target_original, _ = self._switch_targets_original(params)
        verified = (
            config_mismatched
            and not original_listening
            and mismatched_listening
            and all_target_original
        )
        return build_verify_result(
            self,
            verified,
            {
                "host": params.host_name,
                "openflow_ports": ports,
                "original_port_listening": original_listening,
                "mismatched_port_listening": mismatched_listening,
                "switch_targets": {
                    switch: item["target"] for switch, item in state.items()
                },
            },
        )


class SwitchDatapathIdConflictParams(BaseModel):
    """Parameters for giving an OpenFlow switch another switch's datapath ID."""

    host_name: str = Field(description="OpenFlow switch whose datapath ID is changed.")


class SwitchDatapathIdConflict(HostFailure):
    """The switch takes the OpenFlow datapath ID of another switch.

    The controller keeps the channel of the switch that connected first under
    that ID and closes every new one as a duplicate, so the target switch
    reconnects and is dropped again while flows already in its table keep
    forwarding. A cloned switch image or a copied bridge configuration leaves
    the same state. See the ``other-config:datapath-id`` column in Open
    vSwitch's ovs-vswitchd.conf.db(5):
    https://www.openvswitch.org/support/dist-docs/ovs-vswitchd.conf.db.5.html
    """

    failure_domain = FailureDomain.MANAGEMENT_ORCHESTRATION_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        return CustomProbes(
            baseline=lambda f, p: (
                require_sdn_fabric(f.net_env).symptom_probes().controller_serving(f, p)
            ),
            symptom=lambda f, p: (
                require_sdn_fabric(f.net_env)
                .symptom_probes()
                .switch_controller_conflict(f, p)
            ),
        )

    root_cause_name = "switch_datapath_id_conflict"
    description = "An OpenFlow switch uses the datapath ID of another switch."
    TAGS = ["sdn"]
    Params = SwitchDatapathIdConflictParams
    RECORDED_ATTRS = ("duplicate_datapath_id",)

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": choice(ctx.rng, ctx.switches, ctx.host0)}

    def oracle_playbook(self, params: SwitchDatapathIdConflictParams) -> OraclePlaybook:
        switch = params.host_name
        twin = self._twin(switch)

        def compare_args(outputs):
            match = re.search(
                r'^"?([0-9a-fA-F]{16})"?$', outputs["switch_dpid"].strip(), re.M
            )
            if match is None:
                raise ValueError(
                    "The switch's operational datapath ID was not observed."
                )
            return {
                "host_name": twin,
                "command": f"echo target_dpid={match[1]}; ovs-vsctl get bridge {twin} datapath_id",
                "timeout": 15,
            }

        def duplicated(output):
            target = re.search(r"^target_dpid=([0-9a-fA-F]{16})$", output, re.M)
            peer = re.search(r'^"?([0-9a-fA-F]{16})"?$', output, re.M)
            return bool(target and peer and target[1].lower() == peer[1].lower())

        return OraclePlaybook(
            finding=f"{switch} and {twin} expose the same operational OpenFlow datapath ID, so ONOS cannot maintain independent identities for both switches.",
            steps=[
                shell(
                    switch,
                    f"ovs-vsctl get bridge {switch} datapath_id; "
                    f"ovs-vsctl get bridge {switch} other-config:datapath-id",
                    f"Wait for {switch}'s operational datapath ID to match its configured ID.",
                    save_as="switch_dpid",
                    attempts=6,
                    expect=Check(
                        "The operational and configured datapath IDs agree.",
                        lambda o: (
                            len(ids := re.findall(r'^"?([0-9a-fA-F]{16})"?$', o, re.M))
                            == 2
                            and ids[0].lower() == ids[1].lower()
                        ),
                    ),
                ),
                OracleStep(
                    f"Compare the operational datapath ID on the distinct switch {twin}.",
                    "exec_shell",
                    compare_args,
                    Check(
                        "Two distinct bridges have the same operational datapath ID, distinguishing identity collision from a controller outage or southbound filter.",
                        duplicated,
                    ),
                    evidence=True,
                    attempts=6,
                ),
                onos(
                    "/onos/v1/devices",
                    "Inspect the controller's device identities and availability.",
                ),
                _switch_channel(
                    switch,
                    "Inspect the affected switch's controller connection.",
                    None,
                ),
            ],
        )

    def _twin(self, switch: str) -> str:
        """The first other switch of the fabric, so the choice is reproducible."""
        model = require_model(self.net_env, ClosFabricModel)
        switches = [*model.leaves, *model.spines]
        if switch not in switches:
            raise ValueError(f"{switch!r} is not an OpenFlow switch of the fabric")
        other = next((other for other in switches if other != switch), None)
        if other is None:
            raise ValueError("A datapath ID conflict requires at least two switches")
        return other

    def inject_fault(self, params: SwitchDatapathIdConflictParams):
        self._original_datapath_id = _datapath_id(self.runtime, params.host_name)
        self.duplicate_datapath_id = _datapath_id(
            self.runtime, self._twin(params.host_name)
        )
        self.runtime.exec(
            params.host_name,
            f"ovs-vsctl set bridge {params.host_name} "
            f"other-config:datapath-id={self.duplicate_datapath_id}",
        )
        logger.info(
            f"Set datapath ID {self.duplicate_datapath_id} on {params.host_name}."
        )

    def verify_fault(self, params: SwitchDatapathIdConflictParams) -> dict:
        expected = getattr(self, "duplicate_datapath_id", None)
        running = _datapath_id(self.runtime, params.host_name)
        return build_verify_result(
            self,
            bool(expected) and running == expected,
            {
                "host": params.host_name,
                "datapath_id": running,
                "duplicate_datapath_id": expected,
            },
        )

    def recover_fault(self, params: SwitchDatapathIdConflictParams) -> dict:
        original = getattr(self, "_original_datapath_id", None)
        if original:
            self.runtime.exec(
                params.host_name,
                f"ovs-vsctl set bridge {params.host_name} "
                f"other-config:datapath-id={original}",
            )
        deadline = time.monotonic() + _DISCONNECT_WAIT_SEC
        while True:
            running = _datapath_id(self.runtime, params.host_name)
            state = require_sdn_fabric(self.net_env).switch_controller_state(
                self.runtime
            )
            restored = (
                bool(original)
                and running == original
                and bool(state)
                and all(item["is_connected"] == "true" for item in state.values())
            )
            if restored or time.monotonic() >= deadline:
                return {
                    "verified": restored,
                    "details": {
                        "host": params.host_name,
                        "datapath_id": running,
                        "switch_connections": state,
                    },
                }
            time.sleep(2.0)
