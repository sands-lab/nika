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


def test_reply_size_falls_back_to_df_probe_when_oversized_frames_drop(monkeypatch):
    from nika.validation.symptom import path_probes

    ends = {"src": "br1_pc1", "dst": "10.1.1.1", "probe": "reply_size"}
    df_calls = Mock(return_value=504)
    monkeypatch.setattr(path_probes, "largest_df_packet", df_calls)

    # Normal reply_size reading returns directly without running the DF fallback.
    monkeypatch.setattr(path_probes, "largest_reply_packet", lambda *_a: 500)
    assert path_probes._largest_packet(object(), ends) == 500
    df_calls.assert_not_called()

    # Silent RX drop on a shared bridge falls back to DF binary search.
    monkeypatch.setattr(path_probes, "largest_reply_packet", lambda *_a: None)
    problem = SimpleNamespace(
        runtime=object(),
        root_cause_name="mtu_mismatch",
        _audit_mtu={**ends, "before_bytes": 1428},
    )
    verified, result = path_probes.mtu_reduced(problem, SimpleNamespace())
    assert verified is True
    assert result["details"]["after_bytes"] == 504
    df_calls.assert_called_once_with(problem.runtime, "br1_pc1", "10.1.1.1")

    # A dead link still fails when the DF fallback also returns None.
    monkeypatch.setattr(path_probes, "largest_df_packet", lambda *_a: None)
    verified, result = path_probes.mtu_reduced(problem, SimpleNamespace())
    assert verified is False
    assert result["details"]["after_bytes"] is None
