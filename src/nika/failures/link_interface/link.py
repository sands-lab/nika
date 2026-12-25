import re
import shlex
import time

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    Failure,
    FailureDomain,
    build_verify_result,
)
from nika.failures.link_interface.link_helpers import (
    _ON_OFF_LOSS,
    _ROUTEROS_FLAP_UP_SEC,
    _burst_loss_ping,
    _link_peer,
    _link_row,
    _loaded_link_target,
    _probe_ends,
    capacity_bottleneck_oracle_playbook,
    fabric_echo_command,
    fabric_echo_patterns,
    fabric_flap_paths,
    interface_admin_up,
    interface_master,
    link_detach_oracle_playbook,
    rollback_detached_holder,
    routeros_flap_peer,
)
from nika.failures.link_interface.route_helpers import (
    parse_ip_route_json,
    restore_l3_state,
    save_l3_state,
    static_route_replace_command,
)
from nika.failures.rca.inventory import (
    interface_on,
    iter_link_termination_points,
    link_containing_endpoint,
    resolve_default_intf,
)
from nika.failures.support.benchmark_targets import (
    CARRIER_FLAP_UP_SEC,
    backbone_link_target,
    endpoint_target,
    resolve_link_flap_params,
    unique,
)
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    addr_step,
    all_of,
    carrier_read,
    contains,
    interface_read,
    iosxr,
    shell,
    srl_cli,
    toward,
)
from nika.failures.support.recovery import checked_exec
from nika.failures.support.tbf import tbf_shape
from nika.net_env.utils.endpoint_network import restore_endpoint_network
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.platforms.fault_ops import native_fault_ops, native_router_profile
from nika.runtime.base import RuntimeCapabilityError
from nika.runtime.shared.containers import isolated_container_pid, run_labelled_helper
from nika.runtime.shared.host_tc import HostTcController
from nika.traffic.workload import BULK_TRANSIT
from nika.utils.logger import system_logger
from nika.utils.network_change_log import log_network_change
from nika.utils.polling import wait_until

__all__ = [
    "LinkCapacityBottleneck",
    "LinkCapacityBottleneckParams",
    "LinkDetach",
    "LinkDetachParams",
    "LinkFailure",
    "LinkFailureParams",
    "LinkFlap",
    "LinkFlapParams",
    "_PointToPointLinkFault",
    "_link_peer",
    "_probe_ends",
    "parse_ip_route_json",
    "static_route_replace_command",
]


# ==================================================================
# Failure: Link failure through controller-owned link endpoints
# ==================================================================


class LinkFailureParams(BaseModel):
    """Parameters for injecting a link-down fault."""

    host_name: str = Field(description="Target host name.")
    intf_name: str = Field(default="eth0", description="Target interface name.")
    probe_dst_ip: str | None = Field(
        default=None,
        description="ICMP-reachable destination for link-down symptom probes.",
    )
    observer_device: str | None = Field(
        default=None,
        description="Optional probe source host for path symptom checks.",
    )
    symptom_host: str | None = Field(
        default=None,
        description="Optional probe source override (ISP stub hosts).",
    )
    peer_host: str | None = Field(
        default=None,
        description="Optional peer host for cross-subnet probe resolution.",
    )


class _CableFault(Failure):
    """Faults that change the link outside the router, regardless of vendor."""

    root_cause_owner = "link"
    TAGS = ["link"]
    supported_backends = ("kathara", "containerlab")
    native_router_operations = frozenset()
    BENCHMARK_TARGETS = "link"
    symptom_probe = "custom"

    def root_cause_resources(self, params):
        return [
            link_containing_endpoint(self.net_env, params.host_name, params.intf_name)
        ]

    def _attachment(self, params, operation: str) -> tuple[str, str]:
        backend = self.lab_backend
        if not self.supported_backends or backend not in self.supported_backends:
            raise RuntimeCapabilityError(
                f"{type(self).__name__} cannot {operation}: unsupported backend {backend!r}."
            )
        host = params.host_name
        return host, resolve_default_intf(params.intf_name, self.net_env, host)


class _PointToPointLinkFault(_CableFault):
    """Faults applied to the host port that transmits toward a single peer."""

    BENCHMARK_POINT_TO_POINT = True


class LinkFailure(_CableFault):
    failure_domain = FailureDomain.LINK_INTERFACE
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.link_interface import path_probes as probes

        return CustomProbes(
            baseline=probes.link_path_baseline, symptom=probes.link_path_lost
        )

    root_cause_name = "link_down"
    description = "Carrier or operational link is down on the selected attachment."
    RECORDED_ATTRS = ("faulty_intf",)

    Params = LinkFailureParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return endpoint_target(ctx, link=True)

    symptom_desc = "Users report connectivity issues to other hosts."

    faulty_intf = "eth0"

    def _shared_lan(self, host: str, intf: str) -> bool:
        """Only the selected attachment should lose carrier on a shared LAN."""
        return self.lab_backend == "kathara" and any(
            len(ends) > 2 and f"{host}:{intf}" in ends
            for _, ends in iter_link_termination_points(self.net_env)
        )

    def _iosxr_endpoints(
        self, host: str, intf: str, *, shared: bool
    ) -> list[tuple[str, str]]:
        endpoints = [(host, intf)]
        if not shared and (peer := _link_peer(self.net_env, host, intf)) is not None:
            endpoints.append(peer)
        return [
            endpoint
            for endpoint in endpoints
            if native_router_profile(self.net_env, endpoint[0]) == "iosxr"
        ]

    def _set_iosxr_state(self, host: str, intf: str, state: str) -> None:
        from nika.platforms.iosxr.common import build_xr_config_command, iosxr_interface

        action = "shutdown" if state == "down" else "no shutdown"
        command = build_xr_config_command(
            [f"interface {iosxr_interface(intf)}", f" {action}"]
        )
        # Native commits can take minutes on a busy XRd instance.
        output = self.runtime.exec(host, f"{command} && echo XR_COMMIT_OK", timeout=300)
        if "XR_COMMIT_OK" not in output.splitlines():
            raise RuntimeError(f"IOS XR failed to set {host}:{intf} {state}")

    def _iosxr_state_matches(self, host: str, intf: str, *, up: bool) -> bool:
        ops = native_fault_ops(self, host, "interface_up")
        return ops is not None and ops.interface_up(intf) == up

    def inject_fault(self, params: LinkFailureParams) -> None:
        host, intf = self._attachment(params, "inject_fault")
        self.faulty_intf = intf
        controller = HostTcController(self.runtime)
        shared = self._shared_lan(host, intf)
        if shared:
            dev = controller.attachment_dev(host, intf)
            controller.set_port_state(dev, "down")
            log_network_change(
                f"host_tc link down on shared LAN for {host}:{intf}",
                mechanism="host_tc",
                host=host,
                intf=intf,
                peer=dev,
                action="link_down",
                mode="host_peer",
            )
        else:
            controller.set_link_down(host, intf)
        for endpoint_host, endpoint_intf in self._iosxr_endpoints(
            host, intf, shared=shared
        ):
            self._set_iosxr_state(endpoint_host, endpoint_intf, "down")

    def verify_fault(self, params: LinkFailureParams) -> dict:
        """Check host ports and verify carrier loss on the selected attachment."""
        host, intf = self._attachment(params, "verify_fault")
        controller = HostTcController(self.runtime)
        states: dict = {}
        shared = self._shared_lan(host, intf)
        if shared:
            ports = [controller.attachment_dev(host, intf, states=states)]
        else:
            near = controller.peer_name(host, intf, states=states)
            ports = controller.wire_ends(near)
        # Bridge resolution read both endpoints in this same verification.
        operstate = states.get((host, intf)) or self.runtime.get_interface_operstate(
            host, intf
        )
        verified = operstate == "down" and all(
            controller.link_peer_down(dev) for dev in ports
        )
        if self.lab_backend == "kathara" and (
            peer := _link_peer(self.net_env, host, intf)
        ):
            verified = verified and states.get(peer) == "down"
        iosxr_endpoints = self._iosxr_endpoints(host, intf, shared=shared)
        if iosxr_endpoints and not all(
            self._iosxr_state_matches(ep_host, ep_intf, up=False)
            for ep_host, ep_intf in iosxr_endpoints
        ):
            operstate = "inconsistent"
            verified = False
        return build_verify_result(
            self, verified, {"host": host, "intf": intf, "operstate": operstate}
        )

    def oracle_playbook(self, params: LinkFailureParams) -> OraclePlaybook:
        intf = resolve_default_intf(params.intf_name, self.net_env, params.host_name)
        host = params.host_name

        def down(node, port, *, evidence):
            purpose = f"Check operational state on {node}:{port}."
            if native_router_profile(self.net_env, node) == "iosxr":
                from nika.platforms.iosxr.common import iosxr_interface

                return iosxr(
                    node,
                    f"show interfaces {iosxr_interface(port)}",
                    purpose,
                    contains(
                        r"line protocol is (?:administratively )?down\b",
                        f"{node}:{port} is down",
                    ),
                    evidence=evidence,
                )
            return carrier_read(
                self.net_env, node, port, up=False, purpose=purpose, evidence=evidence
            )

        steps = [down(host, intf, evidence=True)]
        peer = _link_peer(self.net_env, host, intf)
        if peer is not None:
            steps.append(down(*peer, evidence=False))
        return OraclePlaybook(
            finding=f"The link on {host}:{intf} is operationally down, cutting traffic across it.",
            steps=steps,
        )

    def recover_fault(self, params: LinkFailureParams) -> dict:
        """Restore carrier without replacing node-side routes or neighbors."""
        host = params.host_name
        intf = resolve_default_intf(params.intf_name, self.net_env, host)
        controller = HostTcController(self.runtime)
        shared = self._shared_lan(host, intf)
        if shared:
            dev = controller.attachment_dev(host, intf)
            controller.set_port_state(dev, "up")
        else:
            dev = controller.peer_name(host, intf)
            controller.set_link_up(dev)
        iosxr_endpoints = self._iosxr_endpoints(host, intf, shared=shared)
        for endpoint_host, endpoint_intf in iosxr_endpoints:
            self._set_iosxr_state(endpoint_host, endpoint_intf, "up")
        resolve = controller.attachment_dev if shared else controller.peer_name

        def carrier_up() -> bool:
            # Reread the attachment identity and both carriers on each poll.
            if self.lab_backend != "kathara":
                return self.runtime.get_interface_operstate(host, intf) == "up"
            states: dict = {}
            return (
                resolve(host, intf, states=states) == dev
                and len(states) == (1 if shared else 2)
                and all(state == "up" for state in states.values())
            )

        # The first read raises on an unreadable device; later polls only wait.
        restored = carrier_up() or wait_until(carrier_up, 30)
        if restored and iosxr_endpoints:
            restored = wait_until(
                lambda: all(
                    self._iosxr_state_matches(ep_host, ep_intf, up=True)
                    for ep_host, ep_intf in iosxr_endpoints
                ),
                15,
            )
        return {"verified": restored, "details": {"host": host, "intf": intf}}


# ==========================================
# Failure: Link flapping from controller-owned link endpoints
# ==========================================


class LinkFlapParams(BaseModel):
    """Parameters for injecting a link-flap fault."""

    host_name: str = Field(description="Target host name.")
    intf_name: str = Field(default="eth0", description="Target interface name.")
    down_time: int = Field(default=1, description="Down duration in seconds.")
    up_time: int = Field(default=1, description="Up duration in seconds.")
    probe_dst_ip: str | None = Field(
        default=None,
        description="ICMP-reachable destination for flap symptom probes.",
    )
    observer_device: str | None = Field(
        default=None,
        description="Optional probe source host for path symptom checks.",
    )
    symptom_host: str | None = Field(
        default=None,
        description="Optional probe source override (ISP stub hosts).",
    )
    peer_host: str | None = Field(
        default=None,
        description="Optional peer host for cross-subnet probe resolution.",
    )


class LinkFlap(_PointToPointLinkFault):
    failure_domain = FailureDomain.LINK_INTERFACE
    symptom_class = "loss"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.link_interface import flap_probes as probes

        return CustomProbes(
            baseline=probes.flap_baseline, symptom=probes.evaluate_link_flap_symptom
        )

    dynamic_artifact = True
    root_cause_name = "link_flap"
    description = "Logical link flaps between up and down."
    RECORDED_ATTRS = ("faulty_intf", "_controller_target")

    Params = LinkFlapParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        params = backbone_link_target(ctx)
        if params is not None:
            params["down_time"] = "1"
            params["up_time"] = (
                CARRIER_FLAP_UP_SEC if ctx.backend == "containerlab" else "1"
            )
            if routeros_flap_peer(
                ctx.net_env, params["host_name"], params["intf_name"]
            ):
                params["up_time"] = str(_ROUTEROS_FLAP_UP_SEC)
            return params
        return resolve_link_flap_params(ctx)

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        if ctx.net_env.LINK_TARGETS.canonical_flap_only:
            return [base]
        rows = super().benchmark_inject_options(ctx, base)
        for row in rows:
            if routeros_flap_peer(ctx.net_env, row["host_name"], row["intf_name"]):
                row["up_time"] = str(_ROUTEROS_FLAP_UP_SEC)
        return rows

    def resolve_params(self, params=None, **overrides) -> LinkFlapParams:
        resolved = self.parse_params(params, **overrides)
        assert isinstance(resolved, LinkFlapParams)
        if "up_time" not in resolved.model_fields_set and routeros_flap_peer(
            self.net_env, resolved.host_name, resolved.intf_name
        ):
            resolved = resolved.model_copy(update={"up_time": _ROUTEROS_FLAP_UP_SEC})
            self._resolved_params = resolved
        return resolved

    symptom_desc = "Users report connectivity issues to other hosts."

    faulty_intf = "eth0"
    _controller_target = None

    def inject_fault(self, params: LinkFlapParams) -> None:
        host, intf = self._attachment(params, "inject_fault")
        self.faulty_intf = intf
        if params.down_time <= 0 or params.up_time <= 0:
            raise ValueError("down_time and up_time must be positive integers")
        controller = HostTcController(self.runtime)
        peer = controller.peer_name(host, intf)
        controller.start_link_flap(peer, params.down_time, params.up_time)
        self._controller_target = peer
        system_logger.info(
            f"Injected link flap on {host}:{intf} "
            f"(down_time={params.down_time}, up_time={params.up_time})"
        )

    def verify_fault(self, params: LinkFlapParams) -> dict:
        """Verify controller-side flap state without exposing it to lab nodes."""
        host, intf = self._attachment(params, "verify_fault")
        controller = HostTcController(self.runtime)
        running = controller.link_flap_running(
            self._flap_target(controller, host, intf)
        )
        return build_verify_result(self, running, {"host": host, "intf": intf})

    def oracle_playbook(self, params: LinkFlapParams) -> OraclePlaybook:
        intf = resolve_default_intf(params.intf_name, self.net_env, params.host_name)
        host = params.host_name
        steps = [
            interface_read(
                self.net_env,
                host,
                intf,
                f"Inspect {host}:{intf}, the attachment on the lossy paths.",
            )
        ]
        period = params.down_time + params.up_time
        state_seconds = max(8, 2 * period)
        probe_seconds = max(12, 3 * period)
        routeros_pair = routeros_flap_peer(self.net_env, host, intf)
        # Kathara flaps take the carrier down, as native and SR Linux ports show.
        if (
            self.lab_backend == "kathara"
            or native_router_profile(self.net_env, host)
            or srl_cli(self.net_env, host)
        ):
            # RouterOS fabric traffic can take another ECMP path. Observe
            # two complete outages directly on the guest port in that case.
            for up in (
                (True, False, True, False, True) if routeros_pair else (True, False)
            ):
                steps.append(
                    carrier_read(
                        self.net_env,
                        host,
                        intf,
                        up=up,
                        attempts=state_seconds * 2,
                        purpose=f"Observe {host}:{intf} transition {'up' if up else 'down'}.",
                    )
                )
        elif self.lab_backend == "containerlab":
            steps.append(
                shell(
                    host,
                    f"for i in $(seq 1 {state_seconds * 2}); do cat /sys/class/net/{intf}/operstate; "
                    "sleep 0.5; done | sort | uniq -c",
                    f"Sample the operational state of {host}:{intf} for {state_seconds} seconds.",
                    all_of(
                        contains(r"\bup$", f"{host}:{intf} is seen up"),
                        contains(
                            r"\b(lowerlayer)?down$", f"{host}:{intf} is seen down"
                        ),
                    ),
                    evidence=True,
                    timeout=state_seconds + 10,
                )
            )
        if routeros_pair:
            return OraclePlaybook(
                finding=f"The carrier on {host}:{intf} repeatedly drops and recovers.",
                steps=steps,
            )
        src = params.symptom_host or params.observer_device
        purpose = (
            f"Probe across the link with a 100 ms reply deadline for {probe_seconds} seconds and look at which "
            "probes are lost."
        )
        fabric = fabric_flap_paths(self.net_env, host, intf)
        if fabric:
            src, destinations = fabric
            steps.append(
                shell(
                    src,
                    fabric_echo_command(destinations, probe_seconds * 10),
                    purpose,
                    Check(
                        _ON_OFF_LOSS.description,
                        lambda out: any(
                            dst in destinations
                            and len(pattern) == probe_seconds * 10
                            and len(re.findall(r"\.+", pattern)) >= 2
                            for dst, pattern in fabric_echo_patterns(out).items()
                        ),
                    ),
                    evidence=True,
                    timeout=probe_seconds + 10,
                )
            )
        elif src and params.probe_dst_ip:
            steps.append(
                shell(
                    src,
                    _burst_loss_ping(params.probe_dst_ip, seconds=probe_seconds),
                    purpose,
                    _ON_OFF_LOSS,
                    evidence=True,
                    timeout=probe_seconds + 10,
                )
            )
        elif (ends := _probe_ends(self.net_env, host, intf)) is not None:
            src, target = ends
            steps += [
                addr_step(*target, "flap_peer"),
                toward(
                    src,
                    "flap_peer",
                    _burst_loss_ping("{ip}", seconds=probe_seconds),
                    purpose,
                    _ON_OFF_LOSS,
                    evidence=True,
                    timeout=probe_seconds + 10,
                ),
            ]
        return OraclePlaybook(
            finding=(
                f"The link on {host}:{intf} repeatedly goes down for about a "
                "second and comes back, so traffic across it is lost in bursts."
            ),
            steps=steps,
        )

    def recover_fault(self, params: LinkFlapParams) -> dict:
        """Stop controller-side flapping and restore the logical link."""
        host = params.host_name
        intf = resolve_default_intf(params.intf_name, self.net_env, host)
        controller = HostTcController(self.runtime)
        target = self._flap_target(controller, host, intf)
        controller.stop_link_flap(target)
        restored = not controller.link_flap_running(target)
        if restored:
            self._controller_target = None
        return {"verified": restored, "details": {"host": host, "intf": intf}}

    def _flap_target(self, controller: HostTcController, host: str, intf: str) -> str:
        # Kathara's veth names are assigned at deploy time. Resolve both ends
        # on the current bridge before operating on a recorded worker.
        if self.lab_backend == "containerlab" and self._controller_target:
            return self._controller_target
        return controller.peer_name(host, intf)


# ==========================================
# Failure: Link capacity bottleneck (controller-side TBF)
# ==========================================


class LinkCapacityBottleneckParams(BaseModel):
    """Parameters for injecting a link capacity bottleneck fault."""

    host_name: str = Field(description="Target host name.")
    intf_name: str = Field(default="eth0", description="Target interface name.")
    rate: str = Field(default="200kbit", description="Bandwidth rate.")
    burst: str = Field(default="64kb", description="TBF burst.")
    limit: str = Field(default="500kb", description="TBF limit.")
    probe_dst_ip: str | None = Field(
        default=None,
        description="Optional ICMP/iperf destination for symptom probes.",
    )
    observer_device: str | None = Field(
        default=None,
        description="Optional probe source host for path symptom checks.",
    )
    symptom_host: str | None = Field(
        default=None,
        description="Optional probe source override (ISP stub hosts).",
    )
    peer_host: str | None = Field(
        default=None,
        description="Optional peer host for cross-subnet probe resolution.",
    )


class LinkCapacityBottleneck(_PointToPointLinkFault):
    failure_domain = FailureDomain.LINK_INTERFACE
    symptom_class = "degradation"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.link_interface import corruption_probes as probes

        return CustomProbes(
            baseline=probes.capacity_baseline,
            symptom=probes.evaluate_link_capacity_symptom,
        )

    dynamic_artifact = True
    root_cause_name = "link_capacity_bottleneck"
    description = "Logical link capacity is bottlenecked below demand."
    RECORDED_ATTRS = ("faulty_intf",)

    Params = LinkCapacityBottleneckParams

    # A circuit below demand only shows under load: the shaped direction must
    # carry the scenario's sustained bulk traffic.
    SYMPTOM_WORKLOAD = BULK_TRANSIT

    @classmethod
    def symptom_workload_target(cls, inject):
        return (inject.get("host_name") or "", inject.get("intf_name") or "")

    @classmethod
    def benchmark_inject_params(cls, ctx):
        workload = ctx.net_env.business_workload()
        if workload is not None:
            # A carrier circuit provisioned at a 512 kbit/s tier under a
            # workload that needs at least three times that; control traffic
            # (IGP hellos, BGP keepalives) still fits.
            params = _loaded_link_target(ctx, workload)
            if params is not None:
                params.update(rate="512kbit", burst="16kb", limit="32kb")
                return params
            # No loaded link: workload validation rejects every target here.
        params = endpoint_target(ctx, link=True)
        params["rate"] = ctx.net_env.LINK_TARGETS.capacity_rate
        params["burst"] = "64kb"
        params["limit"] = "500kb"
        return params

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        # The shaper acts on traffic leaving ``host_name:intf_name``. Under a
        # business workload that loads one direction of a link, each end is a
        # distinct target.
        rows = super().benchmark_inject_options(ctx, base)
        if ctx.net_env.business_workload() is None:
            return rows
        reverse = []
        for row in rows:
            peer = _link_peer(ctx.net_env, row["host_name"], row["intf_name"])
            if peer is not None:
                reverse.append(_link_row(ctx, row, *peer))
        return unique(rows + [row for row in reverse if row is not None])

    symptom_desc = "Users report slow throughput across a link."

    faulty_intf = "eth0"

    def inject_fault(self, params: LinkCapacityBottleneckParams) -> None:
        host, intf = self._attachment(params, "inject_fault")
        self.faulty_intf = intf
        HostTcController(self.runtime).set_tbf(
            host, intf, rate=params.rate, burst=params.burst, limit=params.limit
        )

    def verify_fault(self, params: LinkCapacityBottleneckParams) -> dict:
        """Verify the controller-side TBF without exposing it to lab nodes."""
        host, intf = self._attachment(params, "verify_fault")
        controller = HostTcController(self.runtime)
        verified = "tbf" in controller.qdisc(controller.egress_dev(host, intf)).lower()
        return build_verify_result(
            self, verified, {"host": host, "intf": intf, "mode": "host_peer"}
        )

    def oracle_playbook(self, params: LinkCapacityBottleneckParams) -> OraclePlaybook:
        return capacity_bottleneck_oracle_playbook(
            self.net_env, self.lab_backend, params
        )

    def recover_fault(self, params: LinkCapacityBottleneckParams) -> dict:
        """Remove controller-side capacity limiting and restore the logical link."""
        host = params.host_name
        intf = resolve_default_intf(params.intf_name, self.net_env, host)
        controller = HostTcController(self.runtime)
        restored = (
            "tbf" not in controller.clear(controller.egress_dev(host, intf)).lower()
        )
        return {"verified": restored, "details": {"host": host, "intf": intf}}


# ==========================================
# Failure: Link detached.
# ==========================================


class LinkDetachParams(BaseModel):
    """Parameters for injecting a link-detach fault."""

    host_name: str = Field(description="Target host name.")
    intf_name: str = Field(default="eth0", description="Target interface name.")
    probe_dst_ip: str | None = Field(
        default=None,
        description="ICMP-reachable destination for detach symptom probes.",
    )
    observer_device: str | None = Field(
        default=None,
        description="Optional probe source host for path symptom checks.",
    )
    symptom_host: str | None = Field(
        default=None,
        description="Optional probe source override (ISP stub hosts).",
    )
    peer_host: str | None = Field(
        default=None,
        description="Optional peer host for cross-subnet probe resolution.",
    )


class LinkDetach(Failure):
    failure_domain = FailureDomain.LINK_INTERFACE
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.link_interface import path_probes as probes

        return CustomProbes(
            baseline=probes.link_detach_baseline, symptom=probes.link_path_lost
        )

    root_cause_name = "link_detach"
    description = "Network attachment is detached; the interface is gone from the node."
    TAGS = ["link"]
    supported_backends = ("kathara", "containerlab")
    # Moves the container interface out of the node, outside the router OS;
    # recovery asks the router to bind its port to the returned interface.
    native_router_operations = frozenset({"interface_up", "reattach_interface"})
    RECORDED_ATTRS = ("faulty_intf",)

    Params = LinkDetachParams

    BENCHMARK_TARGETS = "link"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return endpoint_target(ctx, link=True, detach=True)

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        rows = super().benchmark_inject_options(ctx, base)
        excluded = ctx.net_env.LINK_TARGETS.detach_excluded_prefixes
        if excluded:
            rows = [row for row in rows if not row["host_name"].startswith(excluded)]
        return rows

    symptom_desc = "Users report connectivity issues to other hosts."

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self.faulty_intf = "eth0"
        self._detach_holder: str | None = None
        self._saved_addrs: list[str] = []
        self._saved_routes: list[str] = []
        self._saved_tbf = None
        self._saved_master = ""

    def root_cause_resources(self, params: LinkDetachParams):
        return [interface_on(self.net_env, params.host_name, params.intf_name)]

    def _save_l3_state(self, host: str, intf: str) -> None:
        """Remember addresses and static routes; the netns move drops them.

        Routing-daemon routes are skipped because the daemons reinstall them.
        """
        self._saved_addrs, self._saved_routes = save_l3_state(self.runtime, host, intf)

    def _interface_master(self, host: str, intf: str) -> str:
        """The bridge or VRF that holds ``intf``, which the netns move drops."""
        return interface_master(self.runtime, host, intf)

    def _interface_admin_up(self, host: str, intf: str) -> bool:
        """Whether ``intf`` has the Linux administrative UP flag (IFF_UP)."""
        return interface_admin_up(self.runtime, host, intf)

    def _restore_l3_state(self, host: str, intf: str) -> None:
        restore_l3_state(
            self.runtime, host, intf, self._saved_addrs, self._saved_routes
        )
        self._saved_addrs = []
        self._saved_routes = []

    def inject_fault(self, params: LinkDetachParams):
        """Move the attachment into a netns held outside the node.

        A holder process inside the node (``unshare -n sleep infinity``) would
        sit in its process list next to the missing interface. The holder is a
        controller-side container labelled for the lab, so lab teardown removes
        it even when recovery never runs. A router with a fault-operations
        provider sees the loss as its own port going down.
        """
        if self.lab_backend not in ("kathara", "containerlab"):
            raise RuntimeCapabilityError(
                f"{type(self).__name__} cannot inject_fault: unsupported backend "
                f"{self.lab_backend!r}."
            )
        intf = resolve_default_intf(params.intf_name, self.net_env, params.host_name)
        self.faulty_intf = intf
        host = params.host_name
        native_fault_ops(self, host, "reattach_interface")
        self._save_l3_state(host, intf)
        self._saved_master = self._interface_master(host, intf)
        # Moving a device across namespaces discards its root queue.
        self._saved_tbf = tbf_shape(
            self.runtime.exec(host, f"tc -j -r qdisc show dev {intf}")
        )
        if self._saved_tbf and self._saved_tbf["limit_bytes"] is None:
            raise RuntimeCapabilityError(
                f"Cannot read the TBF queue limit on {host}:{intf}"
            )
        node = self.runtime.get_container(host)
        if node.client is None:
            raise RuntimeCapabilityError(f"No container client for {host}")
        holder = node.client.containers.run(
            nika_image("base"),
            command=["sleep", "infinity"],
            network_mode="none",
            detach=True,
            labels={"nika.lab_name": self.runtime.lab_name},
        )
        moved = False
        try:
            holder.reload()
            self._move_netns(node, f"container:{node.id}", intf, holder)
            moved = True
            deadline = time.time() + 5.0
            while self.runtime.interface_exists(host, intf):
                if time.time() > deadline:
                    raise RuntimeError(
                        f"link_detach failed: {host}:{intf} still present"
                    )
                time.sleep(0.2)
        except BaseException as exc:
            self._detach_holder = rollback_detached_holder(
                runtime=self.runtime,
                move_netns=self._move_netns,
                node=node,
                holder=holder,
                host=host,
                intf=intf,
                moved=moved,
                exc=exc,
            )
            raise
        self._detach_holder = holder.id
        system_logger.info(f"Injected link detach on {host}:{intf} (host-side netns)")

    def _move_netns(self, node, network_mode: str, intf: str, target) -> None:
        """Move ``intf`` from the netns of ``network_mode`` to ``target``'s."""
        if not network_mode.startswith("container:"):
            raise RuntimeCapabilityError("Link detach requires a container namespace")
        source = node.client.containers.get(network_mode.partition(":")[2])
        isolated_container_pid(source)
        pid = isolated_container_pid(target)
        output = run_labelled_helper(
            node.client,
            nika_image("base"),
            [
                "/bin/sh",
                "-ec",
                "host_ns=$(stat -Lc %i /proc/1/ns/net); "
                'test "$(stat -Lc %i /proc/self/ns/net)" != "$host_ns"; '
                f'test "$(stat -Lc %i /proc/{pid}/ns/net)" != "$host_ns"; '
                f"exec ip link set dev {shlex.quote(intf)} netns {pid}",
            ],
            lab_name=self.runtime.lab_name,
            network_mode=network_mode,
            pid_mode="host",
            privileged=True,
        )
        text = output.strip() if isinstance(output, bytes) else str(output).strip()
        if text:
            raise RuntimeError(f"moving {intf} to pid {pid}: {output!r}")

    def verify_fault(self, params: LinkDetachParams) -> dict:
        """Verify the interface is gone from the node namespace."""
        intf = resolve_default_intf(params.intf_name, self.net_env, params.host_name)
        interface_gone = not self.runtime.interface_exists(params.host_name, intf)
        details = {
            "host": params.host_name,
            "intf": intf,
            "interface_exists": not interface_gone,
        }
        nos_down = True
        ops = native_fault_ops(self, params.host_name, "interface_up")
        if ops is not None and ops.port_follows_link:
            nos_down = not ops.interface_up(intf)
            details["router_port_up"] = not nos_down
        return build_verify_result(self, interface_gone and nos_down, details)

    def oracle_playbook(self, params: LinkDetachParams) -> OraclePlaybook:
        return link_detach_oracle_playbook(self.net_env, params)

    def recover_fault(self, params: LinkDetachParams) -> dict:
        """Move the detached interface back into the node namespace."""
        intf = resolve_default_intf(params.intf_name, self.net_env, params.host_name)
        host = params.host_name
        if self._detach_holder:
            node = self.runtime.get_container(host)
            if node.client is None:
                raise RuntimeCapabilityError(f"No container client for {host}")
            holder = node.client.containers.get(self._detach_holder)
            # Keep the holder if the move fails, so a recovery retry still
            # finds the interface in its namespace.
            self._move_netns(node, f"container:{holder.id}", intf, node)
            holder.remove(force=True, v=True)
            self._detach_holder = None
        if self._saved_master:
            checked_exec(
                self.runtime,
                host,
                f"ip link set dev {intf} master {shlex.quote(self._saved_master)}",
            )
        checked_exec(self.runtime, host, f"ip link set dev {intf} up")
        if self._saved_tbf:
            shape = self._saved_tbf
            # tc rounds the kernel's burst duration down to whole bytes. The
            # displayed size or the next byte reproduces that duration.
            for burst in (shape["burst_bytes"], shape["burst_bytes"] + 1):
                checked_exec(
                    self.runtime,
                    host,
                    f"tc qdisc replace dev {intf} root tbf "
                    f"rate {shape['rate_bps']}bit burst {burst}b limit {shape['limit_bytes']}b",
                )
                if (
                    tbf_shape(
                        self.runtime.exec(host, f"tc -j -r qdisc show dev {intf}")
                    )
                    == shape
                ):
                    break
            else:
                raise RuntimeError(
                    f"Could not restore the TBF profile on {host}:{intf}"
                )
            self._saved_tbf = None
        self._restore_l3_state(host, intf)
        restore_endpoint_network(self.runtime, self.net_env, host)
        details: dict[str, str | bool] = {"host": host, "intf": intf}
        exists = self.runtime.interface_exists(host, intf)
        admin_up = exists and self._interface_admin_up(host, intf)
        master_ok = exists and self._interface_master(host, intf) == self._saved_master
        restored = exists and admin_up and master_ok
        details["interface_admin_up"] = admin_up
        ops = native_fault_ops(self, host, "reattach_interface")
        if ops is not None and restored:
            ops.reattach_interface(intf)
            restored = wait_until(lambda: ops.interface_up(intf), 60)
            details["router_port_up"] = restored
        details["interface_exists"] = self.runtime.interface_exists(host, intf)
        return {"verified": restored, "details": details}
