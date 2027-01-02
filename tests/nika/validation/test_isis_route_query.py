"""IS-IS route reads separate a failed query from an empty route table."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nika.failures.routing_control_plane import isis_probes
from nika.failures.routing_control_plane import isis_probes as probes
from nika.failures.support.routing_state import isis_routes
from nika.probes.routing import route_query

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("[TIMEOUT] command expired", None),
        (RuntimeError("container gone"), None),
        ("", set()),
        ("10.0.0.0/24 via 10.1.1.1 dev eth0 proto isis metric 20\n", {"10.0.0.0/24"}),
    ],
)
def test_linux_isis_routes(output, expected):
    def execute(*args, **kwargs):
        if isinstance(output, Exception):
            raise output
        return output

    failure = SimpleNamespace(runtime=SimpleNamespace(exec=execute))
    assert isis_routes(failure, "r1") == expected


def test_stub_baseline_requires_every_observers_route_read(monkeypatch):
    failure = SimpleNamespace(_audit_isis_stubs={"stale": True})
    monkeypatch.setattr(
        isis_probes,
        "adjacency_baseline",
        lambda *_: (True, {"adjacencies_up": ["isis|r2|eth0"]}),
    )
    monkeypatch.setattr(isis_probes, "lab_routers", lambda *_: ["r1", "r2", "r3"])
    monkeypatch.setattr(
        isis_probes,
        "_planned_stubs",
        lambda _, node: {"10.0.0.0/24"} if node == "r1" else set(),
    )
    monkeypatch.setattr(
        isis_probes,
        "_isis_routes",
        lambda _, node: None if node == "r3" else {"10.0.0.0/24"},
    )
    ok, details = probes.isis_stub_baseline(failure, SimpleNamespace(host_name="r1"))
    assert not ok
    assert details == {"error": "isis_route_query_failed", "routers": ["r3"]}
    assert failure._audit_isis_stubs is None


@pytest.mark.parametrize("status", [0, 255])
def test_route_query_separates_empty_output_from_silent_transport_failure(status):
    import subprocess

    def execute(node, command, **kwargs):
        return subprocess.run(
            ["sh", "-c", command], text=True, capture_output=True, check=True
        ).stdout

    runtime = SimpleNamespace(exec=execute)
    result = route_query(runtime, "r1", f"exit {status}", timeout=1)
    assert result == (None if status else "")


@pytest.mark.parametrize(
    "probe,lose_neighbors",
    [(probes.isis_adj_and_stubs_lost, True), (probes.isis_stubs_withdrawn, False)],
)
def test_stub_withdrawal_requires_matching_and_continuous_evidence(
    monkeypatch, probe, lose_neighbors
):
    up = ["isis|r2|eth0", "isis|r3|eth0"]
    params = SimpleNamespace(host_name="r1")
    failure = SimpleNamespace(
        root_cause_name="isis",
        _audit_isis_stubs={"stubs": {"r1": {"10.0.0.0/24": ["r2", "r3"]}}},
        audit_state={"routing_plan": {"up": up, "host": "other"}},
    )
    assert probe(failure, params) == (
        False,
        {"error": "no_healthy_adjacency_baseline", "host": "r1"},
    )
    failure.audit_state["routing_plan"]["host"] = "r1"

    clock = SimpleNamespace(now=0)

    def advance(seconds):
        clock.now += seconds

    monkeypatch.setattr(
        isis_probes, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=advance)
    )
    states = {} if lose_neighbors else dict.fromkeys(up, "Up")
    monkeypatch.setattr(isis_probes, "read_view", lambda *_: (states, {}, []))

    def routes(_, router):
        if router == "r2" and clock.now == 9:
            return None
        # A stale prefix at one neighbor is acceptable only after adjacency loss.
        if router == "r3" and (lose_neighbors or clock.now < 3):
            return {"10.0.0.0/24"}
        return set()

    monkeypatch.setattr(isis_probes, "_isis_routes", routes)
    ok, result = probe(failure, params)
    assert ok and clock.now >= 22
    assert result["details"]["remaining"] == {
        "10.0.0.0/24": ["r3"] if lose_neighbors else []
    }
    assert result["details"]["lost"] == (up if lose_neighbors else [])
