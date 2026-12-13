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
