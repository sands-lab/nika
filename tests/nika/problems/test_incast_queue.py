"""Parsing behind the incast fault's verify_fault and symptom probe."""

import pytest

from nika.problems.traffic_queueing_resource.link import (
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
