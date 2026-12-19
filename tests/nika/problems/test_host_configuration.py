"""Unit tests for host configuration oracle playbooks."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nika.problems.addressing_neighbor_naming.host_configuration import (
    HostIncorrectDNS,
    HostIncorrectDNSParams,
)
from nika.problems.registry import get_problem_instance

pytestmark = pytest.mark.unit


def test_host_incorrect_dns_oracle_uses_dns_records_on_dc_clos() -> None:
    problem = get_problem_instance(
        ["host_incorrect_dns"], "dc_clos", offline=True, topo_size="s"
    )
    params = problem.parse_params({"host_name": "client_1_1"})
    playbook = problem.oracle_playbook(params)

    assert len(playbook.steps) == 3
    lookup_args = playbook.steps[1].args({"cfg": "nameserver 10.0.1.99\n"})
    assert lookup_args["host_name"] == "client_1_1"
    assert "web-1.fabric" in lookup_args["command"]

    dns_step = playbook.steps[2]
    assert dns_step.args["host_name"] == "web_1"
    assert "@127.0.0.1 web-1.fabric" in dns_step.args["command"]


def test_host_incorrect_dns_oracle_skips_ip_only_web_urls() -> None:
    problem = HostIncorrectDNS.__new__(HostIncorrectDNS)
    problem.net_env = SimpleNamespace(
        web_urls=["http://10.0.1.11/", "http://web1.pod0/"],
        servers={"dns": ["dns_pod0"]},
    )
    playbook = problem.oracle_playbook(HostIncorrectDNSParams(host_name="client_1"))
    assert len(playbook.steps) == 3
    assert playbook.steps[2].args["host_name"] == "dns_pod0"
    assert "@127.0.0.1 web1.pod0" in playbook.steps[2].args["command"]

    problem.net_env = SimpleNamespace(
        web_urls=["http://10.0.1.11/"],
        servers={"dns": ["dns_server"]},
    )
    fallback = problem.oracle_playbook(HostIncorrectDNSParams(host_name="client_1"))
    assert len(fallback.steps) == 3
    assert "@127.0.0.1 web0.local" in fallback.steps[2].args["command"]
