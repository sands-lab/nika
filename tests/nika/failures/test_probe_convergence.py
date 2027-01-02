"""Symptom probes and recoveries wait for the condition they judge."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from nika.failures.support import dhcp_probes, dns_probes
from nika.failures.traffic_queueing_resource import queueing_probes

pytestmark = pytest.mark.unit

_FAILURE = SimpleNamespace(root_cause_name="fault")


def _incast_sample(drops: int) -> dict:
    return {"mean_utilization": 0.2, "drops_delta": drops}


@pytest.mark.parametrize(
    "drops, verified, attempts",
    [((0, 0, 7), True, 3), ((5,), True, 1), ((0, 0, 0), False, 3)],
)
def test_incast_samples_until_a_window_catches_the_burst(
    monkeypatch, drops, verified, attempts
):
    samples = iter(_incast_sample(d) for d in drops)
    monkeypatch.setattr(queueing_probes, "_sample", lambda *_: next(samples))
    monkeypatch.setattr(queueing_probes, "_control_ok", lambda _: True)
    ok, result = queueing_probes.incast_queueing(_FAILURE, None)
    assert ok is verified
    assert result["details"]["attempt"] == attempts


def test_syn_flood_recovery_kills_all_flows_at_once_and_waits(monkeypatch):
    from nika.failures.security.tcp_syn_flood import (
        TcpSynFloodAttack,
        TcpSynFloodAttackParams,
    )

    state = {"flows": 100, "polls": 0}

    def exec_(node, command, timeout=10):
        if command.startswith("pkill -f"):
            state["killed"] = command
            return ""
        if "pgrep -fc" in command:
            state["polls"] += 1
            # The kernel reaps the generators over a few polls.
            if "killed" in state and state["polls"] >= 3:
                state["flows"] = 0
            return str(state["flows"])
        if "collector.py" in command:
            return "yes"
        return str(int(time.time()))

    monkeypatch.setattr(time, "sleep", lambda _: None)
    failure = TcpSynFloodAttack(None)
    failure.runtime = SimpleNamespace(exec=exec_)
    params = TcpSynFloodAttackParams(attacker_device="client_1", target_ip="10.0.0.9")
    result = failure.recover_fault(params)
    assert result["verified"], result
    assert "-p 80 .*10.0.0.9" in state["killed"]
    assert state["polls"] >= 3


def _dns_details(*, lookup: float, connect: float, total: float) -> dict:
    return {
        "control_ok": True,
        "by_name": {"ok": 3, "median_lookup_ms": 1200.0},
        "by_address": {
            "median_lookup_ms": lookup,
            "median_connect_ms": connect,
            "median_total_ms": total,
        },
    }


@pytest.mark.parametrize(
    "lookup, connect, total, verified",
    [
        # A pinned page queued behind browsers on a slow origin is still healthy.
        (0.0, 2.0, 3156.0, True),
        (0.0, 900.0, 1500.0, False),  # The path itself slowed down.
        (400.0, 2.0, 600.0, False),  # The control still made a DNS lookup.
    ],
)
def test_dns_lookup_control_ignores_origin_queueing(
    monkeypatch, lookup, connect, total, verified
):
    base = {
        "by_name": {"median_lookup_ms": 2.0},
        "by_address": {"median_connect_ms": 1.0, "median_total_ms": 1000.0},
    }
    details = _dns_details(lookup=lookup, connect=connect, total=total)
    monkeypatch.setattr(dns_probes, "_observe", lambda *_: (base, details))
    ok, _ = dns_probes.dns_lookup_slow(_FAILURE, None)
    assert ok is verified


def test_dns_fetch_reports_the_tcp_handshake_without_the_lookup():
    runtime = SimpleNamespace(exec=lambda *_args, **_kw: "200 1.204 1.206 3.100 0")
    sample = dns_probes._fetch(runtime, "client", "http://web0.local/")
    assert sample["lookup_ms"] == 1204.0
    assert sample["connect_ms"] == 2.0


def test_spoofed_gateway_rereads_a_lease_that_is_renewing(monkeypatch):
    base = {"state": {"gateway": "10.0.0.1", "dns": ["10.0.9.9"]}}
    leased = {"address": "10.0.0.5/24", "gateway": "10.0.0.254", "dns": []}
    renewing = {**leased, "address": None}
    details = {"client": "pc_1", "state": leased}
    pings = iter([0, 2, 0])  # control lost mid-renewal, then control, remote
    monkeypatch.setattr(dhcp_probes, "_observe", lambda *_: (base, details))
    monkeypatch.setattr(dhcp_probes, "_client_state", lambda *_: renewing)
    monkeypatch.setattr(dhcp_probes, "_ping", lambda *_: next(pings))
    monkeypatch.setattr(dhcp_probes.time, "sleep", lambda _: None)
    ok, result = dhcp_probes.dhcp_spoofed_gateway(
        SimpleNamespace(runtime=None, root_cause_name="dhcp_spoofed_gateway"), None
    )
    assert ok, result
    assert result["details"]["attempt"] == 2
    assert result["details"]["baseline_gateway_replies"] == 2
