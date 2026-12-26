"""Silent per-flow black hole in a forwarding device."""

import json
import re
import shlex

from nika.failures.base import CustomProbes
from nika.failures.forwarding_encapsulation_policy.switch_internal_corruption import (
    DeviceForwardingPacketCorruption,
    SwitchInternalPacketCorruptionParams,
    server_facing_port,
    tcp_probe_pairs,
)
from nika.failures.forwarding_encapsulation_policy.switch_internal_corruption_bpf import (
    SwitchEgressClassifier,
)
from nika.failures.rca.inventory import kernel_data_interface
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    router_cli,
    shell,
    vtysh,
)
from nika.runtime.spec import NodeRole


class SwitchFlowBlackhole(SwitchEgressClassifier):
    SOURCE = "flow_blackhole.bpf.c"


class DeviceFlowBlackhole(DeviceForwardingPacketCorruption):
    """Drop every forwarded packet of a hash-selected quarter of five-tuples.

    Pingmesh calls this a packet black hole: a switch deterministically drops
    packets with certain source and destination addresses and ports, while
    the same host pair works over other ports and ping succeeds. Its authors
    suspect errors in ECMP next-hop selection. Guo et al., "Pingmesh",
    SIGCOMM 2015, Section 5.1:
    https://conferences.sigcomm.org/sigcomm/2015/pdf/papers/p139.pdf
    """

    # META is built from the class's own taxonomy fields.
    failure_domain = DeviceForwardingPacketCorruption.failure_domain
    symptom_probe = "custom"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.forwarding_encapsulation_policy import (
            corruption_probes as probes,
        )

        return CustomProbes(
            baseline=probes.flow_blackhole_baseline, symptom=probes.flow_blackhole
        )

    root_cause_name = "device_flow_blackhole"
    description = "A forwarding device silently drops all packets of some flows."
    symptom_desc = (
        "Some TCP and UDP connections across the fabric hang while ping and "
        "routing stay healthy."
    )
    Params = SwitchInternalPacketCorruptionParams
    INJECTOR = SwitchFlowBlackhole
    # The controller attaches the classifier outside the router OS.
    native_router_operations = frozenset()
    root_cause_resources = DeviceForwardingPacketCorruption.root_cause_resources

    def oracle_playbook(
        self, params: SwitchInternalPacketCorruptionParams
    ) -> OraclePlaybook:
        device, intf = params.forwarding_device, params.intf_name
        pair = next(tcp_probe_pairs(self.net_env, device, intf), None)
        if pair is None:
            raise ValueError(f"No declared TCP service crosses {device}:{intf}")
        client, web, port, _ = pair

        def probe_args(outputs):
            match = re.search(r"\binet ([0-9.]+)/", outputs["flow_server"])
            if not match:
                raise ValueError("The web server address was not observed.")
            script = f"""
import json, socket, struct
address = {match[1]!r}
results = {{}}
for port in range(20000, 20048):
    outcomes = []
    for repeat in range(2):
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
            sock.settimeout(1.5)
            try:
                sock.bind(('', port))
                sock.connect((address, {port}))
                outcomes.append('connected')
            except TimeoutError:
                outcomes.append('timeout')
            except OSError as error:
                outcomes.append(type(error).__name__)
    results[str(port)] = outcomes
print(json.dumps(results))
"""
            return {
                "host_name": client,
                "command": f"ping -c 3 -W 1 {match[1]}; python3 -c {shlex.quote(script)}",
                "timeout": 180,
            }

        def selective_handshake_loss(output):
            if not re.search(r"\b[1-9]\d* (?:packets )?received", output):
                return False
            results = json.loads(output[output.index("{") :])
            values = list(results.values())
            return (
                len(values) == 48
                and all(v in (["connected"] * 2, ["timeout"] * 2) for v in values)
                and ["connected"] * 2 in values
                and ["timeout"] * 2 in values
            )

        steps = [
            shell(
                web,
                f"ip -4 -o addr show dev {kernel_data_interface(self.net_env, web)} scope global",
                f"Read the live address of TCP service host {web}.",
                save_as="flow_server",
            ),
            OracleStep(
                "Repeat TCP handshakes on 48 fixed source ports and compare them with ICMP reachability.",
                "exec_shell",
                probe_args,
                Check(
                    "ICMP succeeds, but identical TCP tuples consistently time out while others connect. Handshake loss distinguishes flow blackholing from payload corruption.",
                    selective_handshake_loss,
                ),
                evidence=True,
                attempts=3,
            ),
        ]
        if self.net_env.machine_identities[device].role == NodeRole.ROUTER:
            steps.append(
                router_cli(
                    self.net_env,
                    device,
                    "Inspect the forwarding device's routing state through its native CLI.",
                    frr=vtysh("show ip route", "show bgp summary"),
                    iosxr_command="show route ipv4 unicast",
                    srl_command="show network-instance default route-table ipv4-unicast summary",
                    routeros_command="/ip route print detail",
                )
            )
        return OraclePlaybook(
            finding=f"{device}:{intf} consistently loses selected TCP handshakes, while other flows and ICMP use the same path successfully.",
            steps=steps,
        )

    @classmethod
    def benchmark_inject_params(cls, ctx):
        params = super().benchmark_inject_params(ctx)
        port = server_facing_port(ctx)
        if port is None:
            return params
        return {
            "seed": params["seed"],
            "forwarding_device": port[0],
            "intf_name": port[1],
        }
