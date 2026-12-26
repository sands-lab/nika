from types import SimpleNamespace

import pytest

from nika.failures.support.path_probes import direct_peer_probe
from nika.runtime.spec import LabSpec, LinkSpec, NodeIdentity, NodeRole

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("capabilities", "address", "next_hop", "expected"),
    [
        (("linux",), "192.0.2.0/31", "", ("eth1", "192.0.2.1")),
        (("linux",), "192.0.2.0/31", "via 192.0.2.254 ", None),
        # A bridge port: the kernel still names it as the output device.
        (("linux",), "", "", None),
        (("linux", "srl"), "192.0.2.0/31", "", None),
    ],
)
def test_flap_peer_requires_a_kernel_probe_path(
    capabilities, address, next_hop, expected
):
    spec = LabSpec(
        name="test",
        links=[
            LinkSpec(("edge:eth1", "peer:eth4")),
            LinkSpec(("edge:eth2", "other:eth0")),
        ],
    )
    env = SimpleNamespace(
        backend="containerlab",
        get_lab_spec=lambda: spec,
        machine_identities={"edge": NodeIdentity(NodeRole.ROUTER, capabilities)},
    )
    params = SimpleNamespace(host_name="edge", intf_name="eth0")

    def exec_in_lab(node, command, *, timeout):
        if node == "peer" and "dev eth4 " in command:
            return "192.0.2.1/31\n"
        if node == "edge" and "addr show" in command:
            return address
        if node == "edge":
            return f"192.0.2.1 {next_hop}dev eth1 src 192.0.2.0\n"
        return ""

    failure = SimpleNamespace(net_env=env, runtime=SimpleNamespace(exec=exec_in_lab))
    assert direct_peer_probe(failure, params) == expected


def test_ovs_flap_requires_bursts_on_one_flow_from_affected_rack():
    from nika.failures.link_interface.flap_probes import (
        evaluate_link_flap_symptom,
        flap_baseline,
    )
    from nika.failures.registry import create_failure

    problem = create_failure(["link_flap"], "sdn_l3_clos", topo_size="s", offline=True)
    params = problem.resolve_params(
        dict(
            host_name="leaf_2",
            intf_name="eth3",
            observer_device="client_1_1",
            probe_dst_ip="10.0.3.11",
        )
    )
    step = problem.oracle_playbook(params).steps[-1]
    assert step.args["host_name"] == "client_2_1"
    single = "!" * 110 + "." * 10
    assert not step.expect(f"10.0.1.11 {single}\n10.0.3.11 {single}")
    assert step.expect("10.0.1.11 " + ("!" * 10 + "." * 10) * 6)
    patterns = {
        e.ip: "!" * 150 for e in problem.net_env.model.endpoints if e.leaf_id != 2
    }

    def sample(node, cmd, timeout):
        assert node == step.args["host_name"]
        return "\n".join(f"{ip} {pattern}" for ip, pattern in patterns.items())

    problem.runtime = SimpleNamespace(exec=sample, backend="kathara")
    assert flap_baseline(problem, params)[0]
    assert not evaluate_link_flap_symptom(problem, params)[0]
    patterns["10.0.3.11"] = ("!" * 10 + "." * 10) * 7 + "!" * 10
    assert evaluate_link_flap_symptom(problem, params)[0]


def test_routeros_flap_counts_native_timeouts_across_intermediate_summaries():
    from nika.failures.link_interface.flap_probes import _echo_train

    def exec_in_lab(node, command, *, timeout):
        assert "/ping 10.0.0.1 interface=ether2" in command
        return """  SEQ HOST            SIZE TTL TIME       STATUS
    0 10.0.0.1          56  64 705us
    1 10.0.0.1                                timeout
    sent=2 received=1 packet-loss=50%
  SEQ HOST            SIZE TTL TIME       STATUS
    2 10.0.0.1                                timeout
    3 10.0.0.1          56  64 2ms123us
    sent=4 received=2 packet-loss=50%"""

    result = _echo_train(
        SimpleNamespace(exec=exec_in_lab),
        "edge",
        "10.0.0.1",
        count=4,
        interface="ether2",
        routeros=True,
    )
    assert result["pattern"] == "!..!"
    assert result["loss_percent"] == 50
