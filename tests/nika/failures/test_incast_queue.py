"""Parsing behind the incast fault's verify_fault and symptom probe."""

import pytest

from nika.failures.traffic_queueing_resource.link import (
    tbf_shape,
    tc_rate_bps,
    tc_size_bytes,
)

pytestmark = pytest.mark.unit


def test_tbf_shape_recovers_queue_limit_from_reported_latency() -> None:
    # ``tc -j qdisc show`` for ``tbf rate 20mbit burst 2kb limit 16kb``.
    output = (
        '[{"kind":"tbf","handle":"b7f8:","root":true,"refcnt":2,'
        '"options":{"rate":2500000,"burst":2048,"lat":5734}}]'
    )
    shape = tbf_shape(output)
    assert shape is not None
    assert shape["rate_bps"] == tc_rate_bps("20mbit")
    assert abs(shape["limit_bytes"] - tc_size_bytes("16kb")) <= 8


def test_tbf_shape_ignores_other_root_qdiscs() -> None:
    output = '[{"kind":"fq_codel","handle":"0:","root":true,"options":{}}]'
    assert tbf_shape(output) is None
    assert tbf_shape("Cannot find device") is None


@pytest.mark.parametrize("scenario", ["p4_dc_fabric", "p4_dc_gateway"])
def test_healthy_endpoint_ports_have_room_for_fan_in(scenario):
    from nika.net_env.net_env_pool import get_net_env_instance

    env = get_net_env_instance(scenario, topo_size="s")
    model = env.model
    endpoints = {endpoint.name for endpoint in model.endpoints}
    for switch, ports in model.ports.items():
        commands = env.lab.fs.readtext(f"{switch}.startup").splitlines()
        queues = {
            cmd.split()[4]: cmd.split()[5:]
            for cmd in commands
            if cmd.startswith("tc qdisc")
        }
        assert queues == {
            p.name: ["root", "tbf", "rate", "20mbit", "burst", "2kb", "limit", "256kb"]
            for p in ports
            if p.peer in endpoints
        }


def _incast_sample(
    *,
    drops_delta: int,
    mean_utilization: float = 0.05,
    control_loss_percent: float = 0.0,
) -> dict:
    return {
        "egress": "leaf_1:eth4",
        "window_s": 12.0,
        "drops_delta": drops_delta,
        "mean_rate_bps": 1_000_000,
        "port_rate_bps": 20_000_000,
        "mean_utilization": mean_utilization,
        "observer": "client_1",
        "receiver_ip": "10.0.1.11",
        "victim_rtt_ms": 5.0,
        "victim_loss_percent": 0.0,
        "control": "service_2_1",
        "control_rtt_ms": 2.0,
        "control_loss_percent": control_loss_percent,
    }


def test_incast_queueing_samples_windows_and_requires_positive_drops(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from nika.failures.traffic_queueing_resource import queueing_probes

    failure = SimpleNamespace(root_cause_name="incast_traffic_network_limitation")
    params = SimpleNamespace()
    max_attempts = queueing_probes._INCAST_MAX_ATTEMPTS

    # Passes immediately on the first window.
    windows = [_incast_sample(drops_delta=4)]
    calls = 0

    def fake_sample(_failure, _params):
        nonlocal calls
        sample = windows[calls]
        calls += 1
        return sample

    monkeypatch.setattr(queueing_probes, "_sample", fake_sample)
    ok, result = queueing_probes.incast_queueing(failure, params)
    assert ok is True
    assert calls == 1
    assert result["details"]["attempt"] == 1
    assert result["details"]["drops_delta"] == 4

    # Retries when early windows see zero or negative drops, and stops on pass.
    windows = [
        _incast_sample(drops_delta=-2),
        _incast_sample(drops_delta=0),
        _incast_sample(drops_delta=7),
    ]
    calls = 0
    ok, result = queueing_probes.incast_queueing(failure, params)
    assert ok is True
    assert calls == 3
    assert result["details"]["attempt"] == 3
    assert result["details"]["drops_delta"] == 7

    # Stops after max_attempts windows when positive drops never occur.
    windows = [
        _incast_sample(drops_delta=-1 if idx == 0 else 0) for idx in range(max_attempts)
    ]
    calls = 0
    ok, result = queueing_probes.incast_queueing(failure, params)
    assert ok is False
    assert calls == max_attempts
    assert result["details"]["attempt"] == max_attempts
    assert result["details"]["tail_drops"] is False
