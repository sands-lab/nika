"""Receiver contention needs a receiver signal and a healthy path."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nika.failures.endpoint_application import transport_probes

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "baseline, current, rwnd, loss, stalls, expected",
    [
        (3, 171, 0.014, 0, (0, 0), True),  # Receiver delays ACKs with its window open.
        (
            3,
            3,
            0.014,
            0,
            (0, 0),
            False,
        ),  # Healthy repeat, even with a high lifetime count.
        (3, 60, 0.014, 0, (0, 0), False),  # Increase over baseline is too small.
        (30, 171, 0.014, 0, (0, 0), False),  # Already noisy before injection.
        (None, 171, 0.014, 0, (0, 0), False),
        (0, -1, 0.014, 0, (0, 0), False),  # Counter reset.
        (0, None, 0.2, 0, (0, 0), True),  # Window evidence alone still suffices.
        (0, 171, 0.014, 10, (0, 0), False),
        (0, 0, 0.3, 10, (0, 0), False),
        (217, 1157, 0.031, 0, (1, 80), True),
        (217, 1157, 0.031, 0, (50, 80), False),
        (217, 1157, 0.031, 10, (1, 80), False),
    ],
)
def test_receiver_contention(
    monkeypatch, baseline, current, rwnd, loss, stalls, expected
):
    def snapshot(value, stalled, duration):
        if value is None:
            return ""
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
    healthy, sample = transport_probes.receiver_baseline(failure, params)
    assert healthy
    assert sample["delayed_acks"]["delta"] == baseline

    stream["rwnd_limited_share"] = rwnd
    ping.loss_percent = loss
    verified, result = transport_probes.receiver_contention(failure, params)
    assert verified is expected
    assert result["details"]["delayed_acks"]["delta"] == (
        None if current == -1 else current
    )
    assert all(call.args[0] == "sender" for call in runtime.exec.call_args_list)
