"""Receiver contention needs a receiver signal and a healthy path."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nika.failures.endpoint_application import transport_probes

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "baseline, current, rwnd, loss, stalls, fault_bps, expected",
    [
        # Receiver delays ACKs with its window open.
        (3, 171, 0.014, 0, (0, 0), 12e6, True),
        # Healthy repeat, even with a high lifetime count.
        (3, 3, 0.014, 0, (0, 0), 12e6, False),
        (3, 60, 0.014, 0, (0, 0), 12e6, False),  # Increase over baseline is too small.
        (30, 171, 0.014, 0, (0, 0), 12e6, False),  # Already noisy before injection.
        (None, 171, 0.014, 0, (0, 0), 12e6, False),
        (0, -1, 0.014, 0, (0, 0), 12e6, False),  # Counter reset.
        (0, None, 0.2, 0, (0, 0), 12e6, True),  # Window evidence alone suffices.
        (0, 171, 0.014, 10, (0, 0), 12e6, False),
        (0, 0, 0.3, 10, (0, 0), 12e6, False),
        (217, 1157, 0.031, 0, (1, 80), 12e6, True),
        # One host scheduling slice on a 1.3s multi-Gbps burst (~6%) stays healthy.
        (217, 1157, 0.031, 0, (6, 80), 12e6, True),
        (217, 1157, 0.031, 10, (1, 80), 12e6, False),
        # A receiver signal without a goodput drop is host load, not the fault.
        (3, 171, 0.014, 0, (0, 0), 24e6, False),
        (0, None, 0.2, 0, (0, 0), 24e6, False),
        (217, 1157, 0.031, 0, (1, 80), 16e6, False),
    ],
)
def test_receiver_contention(
    monkeypatch, baseline, current, rwnd, loss, stalls, fault_bps, expected
):
    runtime, failure, params, ping, stream = _receiver_lab(
        monkeypatch, baseline, current, stalls
    )
    healthy, sample = transport_probes.receiver_baseline(failure, params)
    assert healthy
    assert sample["delayed_acks"]["delta"] == baseline

    stream["rwnd_limited_share"] = rwnd
    stream["bps"] = fault_bps
    ping.loss_percent = loss
    verified, result = transport_probes.receiver_contention(failure, params)
    assert verified is expected
    assert result["details"]["throughput_degraded"] is (fault_bps <= 15e6)
    assert result["details"]["delayed_acks"]["delta"] == (
        None if current == -1 else current
    )
    assert all(call.args[0] == "sender" for call in runtime.exec.call_args_list)


def test_receiver_baseline_rejects_a_receiver_that_already_stalls(monkeypatch):
    _, failure, params, _, _ = _receiver_lab(monkeypatch, 217, 1157, (50, 80))
    healthy, sample = transport_probes.receiver_baseline(failure, params)
    assert not healthy
    assert sample["receiver_stall_share"] == 0.5


def _receiver_lab(monkeypatch, baseline, current, stalls):
    def snapshot(value, stalled, duration):
        if value is None:
            return f"STALLED {stalled} {duration}\n"
        return f"STALLED {stalled} {duration}\nTcpExt: SyncookiesSent DelayedACKs\nTcpExt: 0 {value}\n"

    runtime = Mock()
    runtime.get_host_ip.return_value = "10.0.0.2"
    runtime.exec.side_effect = [
        snapshot(100, 0, 0),
        snapshot(100 + baseline if baseline is not None else None, stalls[0], 100),
        snapshot(5000, stalls[0], 100),
        snapshot(5000 + current if current is not None else None, sum(stalls), 200),
    ]
    failure = SimpleNamespace(
        root_cause_name="receiver_resource_contention",
        runtime=runtime,
        _resolve_peer_hosts=lambda params: [],
        net_env=SimpleNamespace(
            RECEIVER_PROBE="tcp_stream",
            target_roles=lambda: {"web": ["receiver", "sender"]},
        ),
    )
    params = SimpleNamespace(host_name="receiver")
    ping = SimpleNamespace(loss_percent=0, rtt_avg_ms=1)
    stream = {"ok": True, "bps": 30e6, "rwnd_limited_share": 0.01}
    monkeypatch.setattr(transport_probes, "start_sink", lambda *args, **kwargs: None)
    monkeypatch.setattr(transport_probes, "stream", lambda *args: stream.copy())
    monkeypatch.setattr(transport_probes, "ping_stats", lambda *args, **kwargs: ping)
    return runtime, failure, params, ping, stream
