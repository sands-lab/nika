"""Receiver contention needs a receiver signal and a healthy path."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nika.validation.symptom import perf_probes

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "baseline, current, rwnd, bps, loss, stalls, expected",
    [
        (
            3,
            171,
            0.014,
            30e6,
            0,
            (0, 0),
            True,
        ),  # Receiver delays ACKs with its window open.
        (
            3,
            3,
            0.014,
            30e6,
            0,
            (0, 0),
            False,
        ),  # Healthy repeat, even with a high lifetime count.
        (3, 60, 0.014, 30e6, 0, (0, 0), False),  # Increase over baseline is too small.
        (30, 171, 0.014, 30e6, 0, (0, 0), False),  # Already noisy before injection.
        (None, 171, 0.014, 30e6, 0, (0, 0), False),
        (0, -1, 0.014, 30e6, 0, (0, 0), False),  # Counter reset.
        (
            0,
            None,
            0.2,
            22.5e6,
            0,
            (0, 0),
            True,
        ),  # Window evidence + degraded throughput passes.
        (
            0,
            0,
            0.889,
            31.2e6,
            0,
            (0, 0),
            False,
        ),  # Healthy fast flow (ratio=1.04) is rejected.
        (
            0,
            0,
            0.889,
            24e6,
            0,
            (0, 0),
            False,
        ),  # High rwnd without sufficient slowdown (0.80) is rejected.
        (0, 171, 0.014, 30e6, 10, (0, 0), False),
        (0, 0, 0.3, 15e6, 10, (0, 0), False),
        (217, 1157, 0.031, 30e6, 0, (1, 80), True),
        (217, 1157, 0.031, 30e6, 0, (50, 80), False),
        (217, 1157, 0.031, 30e6, 10, (1, 80), False),
    ],
)
def test_receiver_contention(
    monkeypatch, baseline, current, rwnd, bps, loss, stalls, expected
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
    problem = SimpleNamespace(
        scenario_name="test",
        root_cause_name="receiver_resource_contention",
        runtime=runtime,
        _resolve_peer_hosts=lambda params: [],
        net_env=SimpleNamespace(target_roles=lambda: {"web": ["receiver", "sender"]}),
    )
    params = SimpleNamespace(host_name="receiver")
    ping = SimpleNamespace(loss_percent=0, rtt_avg_ms=1)
    stream = {"ok": True, "bps": 30e6, "rwnd_limited_share": 0.01}
    monkeypatch.setattr(perf_probes, "_start_sink", lambda *args, **kwargs: None)
    monkeypatch.setattr(perf_probes, "_stream", lambda *args: stream.copy())
    monkeypatch.setattr(perf_probes, "ping_stats", lambda *args, **kwargs: ping)
    healthy, sample = perf_probes.receiver_baseline(problem, params)
    assert healthy
    assert sample["delayed_acks"]["delta"] == baseline

    stream["rwnd_limited_share"] = rwnd
    stream["bps"] = bps
    ping.loss_percent = loss
    verified, result = perf_probes.receiver_contention(problem, params)
    assert verified is expected
    assert result["details"]["delayed_acks"]["delta"] == (
        None if current == -1 else current
    )
    assert all(call.args[0] == "sender" for call in runtime.exec.call_args_list)


@pytest.mark.parametrize(
    "baseline_rwnd, baseline_acks, baseline_stalls, expected_healthy",
    [
        (0.67, 1, 0, True),  # Fast link high rwnd but clean ACKs and zero stalls.
        (0.67, 30, 0, False),  # High rwnd plus noisy delayed ACKs is unhealthy.
        (0.67, 1, 20, False),  # High rwnd plus receiver stalls is unhealthy.
        (0.67, None, 0, False),  # High rwnd without ACK telemetry is unhealthy.
    ],
)
def test_receiver_baseline_high_rwnd_requires_clean_receiver(
    monkeypatch, baseline_rwnd, baseline_acks, baseline_stalls, expected_healthy
):
    def snapshot(value, stalled, duration):
        if value is None:
            return ""
        return f"STALLED {stalled} {duration}\nTcpExt: SyncookiesSent DelayedACKs\nTcpExt: 0 {value}\n"

    runtime = Mock()
    runtime.get_host_ip.return_value = "10.0.0.2"
    runtime.exec.side_effect = [
        snapshot(100, 0, 0),
        snapshot(
            100 + baseline_acks if baseline_acks is not None else None,
            baseline_stalls,
            100,
        ),
    ]
    problem = SimpleNamespace(
        scenario_name="test",
        root_cause_name="receiver_resource_contention",
        runtime=runtime,
        _resolve_peer_hosts=lambda params: [],
        net_env=SimpleNamespace(target_roles=lambda: {"web": ["receiver", "sender"]}),
    )
    params = SimpleNamespace(host_name="receiver")
    ping = SimpleNamespace(loss_percent=0, rtt_avg_ms=1)
    stream = {"ok": True, "bps": 500e6, "rwnd_limited_share": baseline_rwnd}
    monkeypatch.setattr(perf_probes, "_start_sink", lambda *args, **kwargs: None)
    monkeypatch.setattr(perf_probes, "_stream", lambda *args: stream.copy())
    monkeypatch.setattr(perf_probes, "ping_stats", lambda *args, **kwargs: ping)

    healthy, _ = perf_probes.receiver_baseline(problem, params)
    assert healthy is expected_healthy


def test_receiver_contention_high_baseline_rwnd_ignores_window_signal(monkeypatch):
    def snapshot(value, stalled, duration):
        return f"STALLED {stalled} {duration}\nTcpExt: SyncookiesSent DelayedACKs\nTcpExt: 0 {value}\n"

    runtime = Mock()
    runtime.get_host_ip.return_value = "10.0.0.2"
    runtime.exec.side_effect = [
        snapshot(100, 0, 0),
        snapshot(101, 0, 100),  # Baseline: delta=1, stall=0.0, rwnd=0.67
        snapshot(5000, 0, 100),
        snapshot(5002, 0, 200),  # Sham: delta=2, stall=0.0, rwnd=0.80, slower bps
        snapshot(6000, 0, 200),
        snapshot(6500, 90, 300),  # Fault: delta=500, stall=0.90
    ]
    problem = SimpleNamespace(
        scenario_name="test",
        root_cause_name="receiver_resource_contention",
        runtime=runtime,
        _resolve_peer_hosts=lambda params: [],
        net_env=SimpleNamespace(target_roles=lambda: {"web": ["receiver", "sender"]}),
    )
    params = SimpleNamespace(host_name="receiver")
    ping = SimpleNamespace(loss_percent=0, rtt_avg_ms=1)
    stream = {"ok": True, "bps": 500e6, "rwnd_limited_share": 0.67}
    monkeypatch.setattr(perf_probes, "_start_sink", lambda *args, **kwargs: None)
    monkeypatch.setattr(perf_probes, "_stream", lambda *args: stream.copy())
    monkeypatch.setattr(perf_probes, "ping_stats", lambda *args, **kwargs: ping)

    healthy, _ = perf_probes.receiver_baseline(problem, params)
    assert healthy is True

    # Even if throughput dips on a noisy host, high baseline rwnd disables window_limited.
    stream["rwnd_limited_share"] = 0.80
    stream["bps"] = 250e6
    verified_sham, _ = perf_probes.receiver_contention(problem, params)
    assert verified_sham is False

    # Actual receiver starvation still confirms via delayed ACKs and read stalls.
    stream["bps"] = 10e6
    verified_fault, _ = perf_probes.receiver_contention(problem, params)
    assert verified_fault is True
