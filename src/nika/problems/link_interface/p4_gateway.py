"""Link-interface failures for the P4 gateway benchmark."""

import re
import shlex
from collections.abc import Mapping

from pydantic import BaseModel, Field

from nika.problems.base import FailureDomain, ProblemBase, build_verify_result
from nika.problems.rca import interface_resource
from nika.problems.support.benchmark_targets import (
    p4_gateway_port_target,
    p4_port_options,
)
from nika.problems.support.p4_oracle import (
    bmv2_ports,
    summary_regex,
)
from nika.problems.support.oracle import (
    OraclePlaybook,
    OracleStep,
    all_of,
    compare,
    contains,
    p4rt,
    shell,
)
from nika.runtime.kathara.vde_proxy import KatharaVdeFaultProxy


# A dedicated DSCP identifies the probe packets even after INT adds headers.
_PROBE_DSCP = 46
_PROBE_PACKETS = 6000
_PROBE_COMMAND = """
import socket, sys, time
tos, count = map(int, sys.argv[1:3])
destinations = sys.argv[3:]
for index in range(count):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, tos)
        sock.sendto(b"port loss probe", (destinations[index % len(destinations)], 19407))
    time.sleep(0.012)
"""


def _filtered_packets(output: str) -> int:
    # Linux counts BPF matches before tcpdump reads them from the capture buffer.
    received = re.search(r"^(\d+) packets? received by filter$", output, re.M)
    if not received or not re.search(r"^0 packets? dropped by kernel$", output, re.M):
        raise ValueError("missing or incomplete packet capture")
    return int(received[1])


def _counter_capture(
    node: str, intf: str, direction: str
) -> tuple[OracleStep, OracleStep]:
    """Count only marked packets on this interface, without writing a pcap."""
    key = f"port_loss:{node}:{intf}:{direction}"
    # Put direction in the BPF filter so the kernel count excludes the reverse path.
    packet_filter = f"{direction}bound and ip and (ip[1] & 0xfc = {_PROBE_DSCP << 2})"
    start = shell(
        node,
        "log=$(mktemp /tmp/port-probe.XXXXXX) || exit; "
        f"LC_ALL=C nohup timeout -s INT 240 tcpdump -p -n -i {shlex.quote(intf)} "
        f'-w /dev/null {shlex.quote(packet_filter)} >"$log" 2>&1 </dev/null & '
        "pid=$!; for i in $(seq 20); do "
        'if grep -q "listening on" "$log"; then printf "%s %s\\n" "$pid" "$log"; exit; fi; '
        'sleep 0.1; done; cat "$log"; exit 1',
        f"Start counting marked {direction} packets on {node}:{intf}.",
        save_as=f"{key}:capture",
    )

    def stop_args(outputs: Mapping[str, str]) -> dict:
        pid, log = outputs[f"{key}:capture"].split()
        if not pid.isdecimal() or not re.fullmatch(
            r"/tmp/port-probe\.[A-Za-z0-9]+", log
        ):
            raise ValueError("missing packet capture process")
        command = (
            f"kill -INT {pid} 2>/dev/null; "
            f'for i in $(seq 20); do grep -q "dropped by kernel" {log} && break; sleep 0.1; done; '
            f"cat {log}; rm -f {log}"
        )
        return {"host_name": node, "command": command, "timeout": 15}

    stop = OracleStep(
        f"Count marked {direction} packets on {node}:{intf} and check for capture drops.",
        "exec_shell",
        stop_args,
        save_as=key,
    )
    return start, stop


class SilentEgressPacketLossParams(BaseModel):
    host_name: str = Field(
        description="Gateway or spine that owns the egress interface."
    )
    intf_name: str = Field(description="Target egress interface.")
    bmv2_port: int = Field(gt=0)
    loss_basis_points: int = Field(default=200, ge=1, le=10000)
    seed: int = 42


class SilentEgressPacketLoss(ProblemBase):
    """A defective egress port silently discards a fraction of its packets.

    The loss sits past the switch pipeline, on the transmit side of the port
    (optics, SerDes, or MAC), in the hardware below anything the switch OS or
    P4Runtime can read. The switch counts the packets out, the link stays up,
    and the peer receives fewer than were sent. Only the port's transmit
    direction loses packets, at random, so only flows hashed onto that uplink
    see low-rate loss.
    """

    failure_domain = FailureDomain.LINK_INTERFACE
    symptom_probe = "custom"
    symptom_class = "gray"
    root_cause_name = "silent_egress_packet_loss"
    description = "Egress silently drops a subset of packets."
    symptom_desc = (
        "A fraction of packets disappears after one healthy egress interface."
    )
    TAGS = ["p4_runtime", "telemetry", "flow_tracking"]
    COMPATIBLE_COLUMNS = frozenset({"p4_dc_gateway"})
    supported_backends = ("kathara",)
    Params = SilentEgressPacketLossParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        if ctx.scenario != "p4_dc_gateway":
            return {"host_name": ctx.host0}
        ctx.rng.choice(ctx.net_env.model.services)  # keep the shared service draw
        params = p4_gateway_port_target(ctx, gateways_only=False)
        params.update(loss_basis_points="200", seed=str(ctx.seed))
        return params

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        return p4_port_options(ctx, base, gateways_only=False)

    def root_cause_resources(self, params: SilentEgressPacketLossParams):
        return [interface_resource(params.host_name, params.intf_name)]

    @staticmethod
    def loss_percent(basis_points: int) -> float:
        return basis_points / 100

    def inject_fault(self, params: SilentEgressPacketLossParams):
        # Lossy transmit path on the wire side of the port, outside every
        # lab node: the proxy drops toward the peer only.
        controller = KatharaVdeFaultProxy(self.runtime)
        self._proxy = controller.insert(params.host_name, params.intf_name)
        controller.set_netem_loss(
            self._proxy, self.loss_percent(params.loss_basis_points)
        )

    def _proxy_state(self, params: SilentEgressPacketLossParams):
        controller = KatharaVdeFaultProxy(self.runtime)
        state = getattr(self, "_proxy", None) or controller.discover(
            params.host_name, params.intf_name
        )
        return controller, state

    def verify_fault(self, params: SilentEgressPacketLossParams) -> dict:
        """Read the loss on the transmit side of the port, outside the switch."""
        controller, state = self._proxy_state(params)
        qdisc = controller.qdisc_show(state) if state is not None else ""
        expected = f"loss {self.loss_percent(params.loss_basis_points):g}%"
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=state is not None
            and state.endpoint.node == params.host_name
            and expected in qdisc,
            details={
                "interface": params.intf_name,
                "bmv2_port": params.bmv2_port,
                "loss_basis_points": params.loss_basis_points,
                "transmit_path": qdisc.strip(),
            },
        )

    def recover_fault(self, params: SilentEgressPacketLossParams) -> dict:
        controller, state = self._proxy_state(params)
        if state is not None:
            controller.remove(state)
        self._proxy = None
        return {
            "verified": controller.discover(params.host_name, params.intf_name) is None,
            "details": {"host": params.host_name, "intf": params.intf_name},
        }

    def oracle_playbook(self, params: SilentEgressPacketLossParams) -> OraclePlaybook:
        switch, intf, port = params.host_name, params.intf_name, params.bmv2_port
        model = self.net_env.model
        sources = (
            [model.client_on_gateway(switch).name]
            if switch in model.gateways
            else [client.name for client in model.clients]
        )
        probe = shlex.join(
            [
                "python3",
                "-c",
                _PROBE_COMMAND,
                str(_PROBE_DSCP << 2),
                str(_PROBE_PACKETS // len(sources)),
                *(service.ip for service in model.services),
            ]
        )
        traffic = [
            shell(
                src,
                probe,
                f"Send paced, marked flows from {src} across the fabric.",
                timeout=120,
            )
            for src in sources
        ]

        capture_starts = []
        capture_stops = []
        counters = {}
        for egress in model.ports[switch]:
            peer = egress.peer
            if peer not in model.switch_info:
                continue
            peer_port = model.port_to_peer(peer, switch)
            assert peer_port is not None
            tx_start, tx_stop = _counter_capture(switch, egress.name, "out")
            rx_start, rx_stop = _counter_capture(peer, peer_port.name, "in")
            capture_starts.extend((tx_start, rx_start))
            capture_stops.extend((tx_stop, rx_stop))
            counters[egress.bmv2_port] = (tx_stop.save_as, rx_stop.save_as)

        # Read the target link last so the evidence step sees all control
        # captures from the same traffic window.
        target_receive = counters[port][1]
        last = next(step for step in capture_stops if step.save_as == target_receive)
        capture_stops.remove(last)

        def gray_loss_on_port(output: str, observations: Mapping[str, str]) -> bool:
            sent = {}
            drops = {}
            for out, (tx, rx) in counters.items():
                sent[out] = _filtered_packets(observations[tx])
                got = _filtered_packets(
                    output if rx == target_receive else observations[rx]
                )
                drops[out] = sent[out] - got
            here = drops.pop(port)
            return (
                here >= 10
                and here <= 0.2 * sent[port]
                and all(abs(other) <= here / 4 for other in drops.values())
            )

        return OraclePlaybook(
            finding=(
                f"{switch}:{intf} (BMv2 port {port}) silently drops a small "
                "fraction of the packets it transmits: the link is up, the "
                "switch state is intact, and the peer receives fewer packets "
                "than the port sends."
            ),
            steps=[
                shell(
                    switch,
                    f"ip -s link show dev {intf}",
                    f"Check the state and error counters of {switch}:{intf}.",
                    all_of(
                        contains(r"state UP", "the link is up"),
                        contains(r"<[^>]*LOWER_UP", "carrier is present"),
                    ),
                ),
                bmv2_ports(
                    switch,
                    contains(rf"(^|\s){port}@{intf}\b", f"port {port} is {intf}"),
                ),
                p4rt(
                    f"read --switch {switch}",
                    f"Read {switch}'s programmed pipeline, routes, and groups.",
                    contains(
                        summary_regex(
                            switch,
                            r'"pipeline_matches_intent":\s*true,[^{}]*?'
                            r'"mismatches":\s*\[\s*\]',
                        ),
                        f"{switch}'s P4Runtime state matches the intent",
                    ),
                ),
                *capture_starts,
                *traffic,
                shell(
                    sources[-1],
                    "sleep 2",
                    "Let the last marked probes reach the receiving interfaces.",
                ),
                *capture_stops,
                OracleStep(
                    f"Compare the marked probe counts at both ends of {switch}'s fabric links.",
                    last.tool,
                    last.args,
                    compare(
                        f"the peer of {switch} port {port} receives fewer marked packets "
                        "than the port sends and the other links pass almost all probes",
                        gray_loss_on_port,
                    ),
                    evidence=True,
                ),
            ],
        )
