"""Path probes count replies from both iputils and BusyBox hosts."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nika.validation.symptom.path_probes import echo

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("sequence", ["icmp_seq", "seq"])
def test_echo_counts_unique_replies_from_linux_and_k3s(sequence):
    output = "\n".join(
        f"64 bytes from 192.0.2.1: {sequence}={seq} ttl=63 time=1.2 ms"
        for seq in (0, 1, 1)
    )
    runtime = SimpleNamespace(exec=Mock(return_value=output))
    sample = echo(runtime, "sender", "192.0.2.1", count=3)
    assert sample["received"] == 2
    assert sample["loss_percent"] == 33.3
    assert sample["ttls"] == [63]


def test_detach_probes_numbered_link_from_surviving_peer(monkeypatch):
    from nika.problems.registry import get_problem_instance
    from nika.validation.symptom import path_probes

    problem = get_problem_instance(
        ["link_detach"], "dc_clos", topo_size="m", offline=True
    )
    params = problem.resolve_params(
        dict(
            host_name="leaf_4",
            intf_name="eth6",
            observer_device="client_4_2",
            probe_dst_ip="10.0.1.11",
        )
    )
    replies = "\n".join(f"icmp_seq={i} ttl=64" for i in range(1, 11))
    output = f"{replies}\n10 packets transmitted, 10 received"

    def sample(node, command, timeout):
        if "addr show" in command:
            return {"leaf_4": "192.0.2.0/31", "spine_3": "192.0.2.1/31"}[node]
        assert node == "spine_3" and "-I eth3 192.0.2.0" in command
        return output

    problem.runtime = SimpleNamespace(exec=sample)
    monkeypatch.setattr(path_probes, "LINK_READS", 1)
    assert path_probes.link_detach_baseline(problem, params)[0]
    assert not path_probes.link_path_lost(problem, params)[0]
    output = ""
    assert not path_probes.link_path_lost(problem, params)[0]
    output = "10 packets transmitted, 0 received"
    assert path_probes.link_path_lost(problem, params)[0]
