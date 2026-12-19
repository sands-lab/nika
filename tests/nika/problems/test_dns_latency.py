from unittest.mock import Mock

import pytest

from nika.problems.addressing_neighbor_naming.dns_latency import DNSLookupLatency


@pytest.mark.unit
@pytest.mark.parametrize(
    ("times", "last_ip", "verified"),
    [
        ([1, 1201, 1202], "10.0.1.11", True),
        ([1, 2, 1202], "10.0.1.11", False),
        ([1201, 1202, 1203], "10.0.1.99", False),
        ([1201, 1202, 1203], None, False),
    ],
)
def test_dns_latency_requires_sustained_delay_and_authoritative_answers(
    times, last_ip, verified
):
    def reply(ip, ms):
        if not ip:
            return ";; connection timed out"
        return f"web-1.fabric. 0 IN A {ip}\n;; Query time: {ms} msec"

    problem = DNSLookupLatency.__new__(DNSLookupLatency)
    problem._query_name = Mock(return_value="web-1.fabric")
    ip = "10.0.1.11"
    problem.runtime = Mock()
    problem.runtime.exec.side_effect = [
        reply(ip, 1),
        reply(ip, times[0]),
        reply(ip, times[1]),
        reply(last_ip, times[2]),
    ]
    assert (
        problem.verify_fault(problem.Params(host_name="web_1"))["verified"] is verified
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("pinned_connect_ms", "pinned_total_ms", "expected"),
    [
        (2.0, 3150.0, True),  # Slow app body queueing, fast TCP connect -> DNS fault.
        (
            600.0,
            1600.0,
            False,
        ),  # Network/netem delay slows TCP connect -> not DNS-only.
    ],
)
def test_dns_lookup_slow_uses_pinned_tcp_connect_for_control(
    monkeypatch, pinned_connect_ms, pinned_total_ms, expected
):
    from types import SimpleNamespace

    from nika.validation.symptom import dns_probes

    problem = SimpleNamespace(
        scenario_name="campus_lan",
        root_cause_name="dns_lookup_latency",
        runtime=Mock(),
        net_env=None,
        _audit_dns_baseline={
            "by_name": {"ok": 3, "parsed": True, "median_lookup_ms": 1.3},
            "by_address": {
                "ok": 3,
                "parsed": True,
                "pinned_ip": "10.200.0.3",
                "median_connect_ms": 1.5,
                "median_total_ms": 1038.6,
            },
        },
    )
    monkeypatch.setattr(
        dns_probes,
        "_observe",
        lambda *_args, **_kwargs: (
            problem._audit_dns_baseline,
            {
                "client": "pc_1_1_1_1",
                "by_name": {
                    "ok": 3,
                    "parsed": True,
                    "median_lookup_ms": 1205.0,
                    "median_connect_ms": 2.0,
                    "median_total_ms": 2250.0,
                },
                "by_address": {
                    "ok": 3,
                    "parsed": True,
                    "pinned_ip": "10.200.0.3",
                    "median_lookup_ms": 0.0,
                    "median_connect_ms": pinned_connect_ms,
                    "median_total_ms": pinned_total_ms,
                },
                "control_ok": True,
            },
        ),
    )
    verified, result = dns_probes.dns_lookup_slow(problem, SimpleNamespace())
    assert verified is expected
    assert result["details"]["control_ok"] is expected
