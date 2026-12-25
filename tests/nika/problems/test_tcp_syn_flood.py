"""Unit tests for TcpSynFloodAttack injection readiness and verification."""

from __future__ import annotations

import pytest

from nika.problems.security import tcp_syn_flood
from nika.problems.security.tcp_syn_flood import (
    TcpSynFloodAttack,
    TcpSynFloodAttackParams,
)

pytestmark = pytest.mark.unit


def test_tcp_syn_flood_inject_waits_for_spawned_probe(monkeypatch) -> None:
    pgrep_outputs = iter(["0\n", "0\n", "42\n"])
    sleeps: list[float] = []

    class _Runtime:
        def exec(self, host: str, cmd: str, timeout: float = 10.0) -> str:
            if "pgrep -fc" in cmd:
                return next(pgrep_outputs)
            return "101\n102\n"

    monkeypatch.setattr(tcp_syn_flood.time, "sleep", sleeps.append)
    problem = TcpSynFloodAttack.__new__(TcpSynFloodAttack)
    problem.runtime = _Runtime()
    params = TcpSynFloodAttackParams(
        attacker_device="client_1",
        target_ip="10.0.4.12",
        target_port=80,
        flows=10,
    )

    problem.inject_fault(params)
    assert problem._flow_pids == [101, 102]
    assert sleeps == [0.25, 0.25]


def test_tcp_syn_flood_inject_does_not_sleep_when_immediately_running(
    monkeypatch,
) -> None:
    sleeps: list[float] = []

    class _Runtime:
        def exec(self, host: str, cmd: str, timeout: float = 10.0) -> str:
            if "pgrep -fc" in cmd:
                return "10\n"
            return "201\n"

    monkeypatch.setattr(tcp_syn_flood.time, "sleep", sleeps.append)
    problem = TcpSynFloodAttack.__new__(TcpSynFloodAttack)
    problem.runtime = _Runtime()
    params = TcpSynFloodAttackParams(
        attacker_device="client_1",
        target_ip="10.0.4.12",
        target_port=80,
        flows=10,
    )

    problem.inject_fault(params)
    assert sleeps == []
