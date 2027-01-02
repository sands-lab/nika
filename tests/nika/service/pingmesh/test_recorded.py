"""Healthy auditing uses recorded outcomes and path-specific latency baselines."""

import pytest

from nika.net_env.probe_intent import ProbeIntent
from nika.service.pingmesh import recorded

pytestmark = pytest.mark.unit

RAW_ONE_PAGE = 'probe_success{expected=~"reachable|isolated"}[60s]'


def test_recorded_audit_reports_policy_violations_and_failed_scrapes(monkeypatch):
    queries = []

    def query(_api, *, query, limit):
        assert limit is None
        queries.append(query)
        if "probe_success" in query:
            return [
                {
                    "metric": {
                        "source": "a",
                        "target": "b",
                        "expected": "isolated",
                        "module": "icmp",
                    },
                    "value": 1,
                }
            ]
        if query.startswith("up"):
            return [{"metric": {"source": "b", "target": "a"}, "value": 0}]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    result = recorded.recorded_mesh(
        None, intent=ProbeIntent(max_expected_rtt_ms=2000), baselines={}
    )
    assert {row["type"] for row in result["anomalies"]} == {
        "policy_violation",
        "unknown",
    }
    assert result["summary"]["total_pairs"] == 1
    assert any("max_over_time" in q and "isolated" in q for q in queries)
    assert (
        queries[-1]
        == 'probe_icmp_duration_seconds{phase="rtt",expected="reachable"}[60s] offset 60s'
    )


@pytest.mark.parametrize(
    ("samples", "anomaly"),
    [
        ([0.01, 0.104, 0.01, 0.01], False),
        ([0.104], False),
        ([0.104, 0.104, 0.01], True),
        ([0.104, 0.104], True),
        ([0.104, 0.104, 0.01, 0.01], False),
    ],
)
def test_recorded_latency_requires_repeated_majority_of_raw_samples(
    monkeypatch, samples, anomaly
):
    labels = {"source": "a", "target": "b", "expected": "reachable"}

    def query(_api, *, query, limit):
        if "probe_success" in query:
            return [{"metric": labels, "value": 1}]
        if "duration_seconds" in query:
            return [{"metric": labels, "values": list(enumerate(samples))}]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    # Re-reading overlapping windows must not promote a single outlier.
    for _ in range(2):
        result = recorded.recorded_mesh(None, baselines={("a", "b"): 0.01})
        assert bool(result["anomalies"]) is anomaly
        if anomaly:
            assert result["anomalies"][0]["type"] == "high_latency"


@pytest.mark.parametrize("earlier", [[], [0.2], [0.2, 0.01, 0.01]])
def test_recorded_latency_requires_a_majority_in_both_windows(monkeypatch, earlier):
    labels = {"source": "a", "target": "b", "expected": "reachable"}

    def query(_api, *, query, limit):
        if "probe_success" in query:
            return [{"metric": labels, "value": 1}]
        if "duration_seconds" in query:
            samples = earlier if "offset" in query else [0.2, 0.2, 0.01]
            return [{"metric": labels, "values": list(enumerate(samples))}]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    assert recorded.recorded_mesh(None, baselines={("a", "b"): 0.01})["anomalies"] == []


@pytest.mark.parametrize("budget_ms, high", [(None, True), (2000, True), (100, True)])
def test_recorded_latency_retains_healthy_history_with_a_declared_limit(
    monkeypatch, budget_ms, high
):
    labels = {"source": "a", "target": "b", "expected": "reachable"}

    def query(_api, *, query, limit):
        if "probe_success" in query:
            return [{"metric": labels, "value": 1}]
        if "duration_seconds" in query:
            return [{"metric": labels, "values": [[1, 0.2], [6, 0.2]]}]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    intent = ProbeIntent(max_expected_rtt_ms=budget_ms)
    result = recorded.recorded_mesh(None, intent, baselines={("a", "b"): 0.01})
    assert bool(result["anomalies"]) is high
    assert result["summary"]["latency_status"] == ("failed" if high else "verified")


def test_recorded_latency_reports_missing_path_baseline(monkeypatch):
    labels = {"source": "a", "target": "b", "expected": "reachable"}

    def query(_api, *, query, limit):
        if "probe_success" in query:
            return [{"metric": labels, "value": 1}]
        if "duration_seconds" in query:
            return [{"metric": labels, "values": [[1, 0.2], [2, 0.2]]}]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    result = recorded.recorded_mesh(None, baselines={})
    assert not result["anomalies"]
    assert result["unverified"][0]["type"] == "latency_unverified"
    assert result["summary"]["latency_status"] == "unverified"


def test_unavailable_latency_baseline_does_not_hide_unreachable_path(monkeypatch):
    labels = {"source": "a", "target": "b", "expected": "reachable", "module": "icmp"}

    def query(_api, *, query, limit):
        if "probe_success" in query:
            return [{"metric": labels, "value": 0}]
        if "duration_seconds" in query:
            return [{"metric": labels, "values": [[1, 0.2], [2, 0.2]]}]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    anomalies = recorded.recorded_mesh(None, baselines={("a", "b"): None})["anomalies"]
    assert [row["type"] for row in anomalies] == ["unreachable"]


def test_recorded_latency_compares_each_direction_to_its_own_baseline(monkeypatch):
    def query(_api, *, query, limit):
        if "probe_success" in query:
            return [{"metric": {"source": "a", "target": "b"}, "value": 1}]
        if "duration_seconds" in query:
            return [
                {"metric": {"source": a, "target": b}, "values": [[1, 0.2], [2, 0.2]]}
                for a, b in [("a", "b"), ("b", "a")]
            ]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    anomalies = recorded.recorded_mesh(
        None, baselines={("a", "b"): 0.01, ("b", "a"): 0.2}
    )["anomalies"]
    assert [(a["source"], a["target"], a["type"]) for a in anomalies] == [
        ("a", "b", "high_latency")
    ]


@pytest.mark.parametrize("budget_ms, high", [(2000, False), (100, True)])
def test_declared_design_limit_checks_latency_without_waiting_for_a_baseline(
    monkeypatch, budget_ms, high
):
    labels = {"source": "a", "target": "b", "expected": "reachable"}

    def query(_api, *, query, limit):
        if "probe_success" in query:
            return [{"metric": labels, "value": 1}]
        if "duration_seconds" in query:
            return [{"metric": labels, "values": [[1, 0.2], [2, 0.2]]}]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    result = recorded.recorded_mesh(
        None, ProbeIntent(max_expected_rtt_ms=budget_ms), baselines={("a", "b"): None}
    )
    assert bool(result["anomalies"]) is high
    assert result["summary"]["latency_status"] == ("failed" if high else "verified")


@pytest.mark.parametrize("after_offset, anomaly", [(-20.0, False), (-120.0, True)])
def test_recorded_outcomes_ignore_samples_before_the_telemetry_fence(
    monkeypatch, after_offset, anomaly
):
    """A start-up drop before the fence is not a healthy-lab anomaly."""
    import time

    now = time.time()
    after = now + after_offset
    reachable = {"source": "a", "target": "b", "expected": "reachable"}
    isolated = {"source": "a", "target": "c", "expected": "isolated"}
    queries = []

    def query(_api, *, query, limit):
        queries.append(query)
        if query == RAW_ONE_PAGE:
            return [
                {"metric": reachable, "values": [[after - 10, 0.0], [after + 5, 1.0]]},
                {"metric": isolated, "values": [[after - 10, 1.0], [after + 5, 0.0]]},
            ]
        if "probe_success" in query:
            # The unfenced one-minute minimum still holds the start-up drop.
            return [
                {"metric": reachable, "value": 0.0},
                {"metric": isolated, "value": 0.0},
            ]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    result = recorded.recorded_mesh(None, baselines={}, after=after)
    assert bool(result["anomalies"]) is anomaly
    assert (RAW_ONE_PAGE in queries) is (not anomaly)


def test_recorded_latency_counts_only_samples_after_the_fence(monkeypatch):
    labels = {"source": "a", "target": "b", "expected": "reachable"}

    def query(_api, *, query, limit):
        if "probe_success" in query:
            return [{"metric": labels, "value": 1}]
        if "duration_seconds" in query:
            return [{"metric": labels, "values": [[1, 0.2], [2, 0.2], [3, 0.2]]}]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    result = recorded.recorded_mesh(None, baselines={("a", "b"): 0.01}, after=2.5)
    assert not result["anomalies"]
    assert result["summary"]["latency_status"] == "unverified"


def test_rotated_pages_widen_every_query_window(monkeypatch):
    """Three 30 s pages need a 180 s (two-rotation) window to hold two scrapes of each target."""
    labels = {"source": "a", "target": "b", "expected": "reachable"}
    queries = []

    def query(_api, *, query, limit):
        queries.append(query)
        if query == "max(pingmesh_coverage_window_seconds)":
            return [{"value": 90.0}]
        if "probe_success" in query:
            return [{"metric": labels, "value": 1}]
        if "duration_seconds" in query:
            return [{"metric": labels, "values": [[1, 0.01], [2, 0.01]]}]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    result = recorded.recorded_mesh(None, baselines={("a", "b"): 0.01})
    assert result["summary"]["latency_status"] == "verified"
    assert any('probe_success{expected="reachable"}[180s]' in q for q in queries)
    assert queries[-2:] == [
        'probe_icmp_duration_seconds{phase="rtt",expected="reachable"}[180s]',
        'probe_icmp_duration_seconds{phase="rtt",expected="reachable"}[180s] offset 180s',
    ]


def test_outcomes_after_fences_stale_drop_without_discarding_latency_history(
    monkeypatch,
):
    """A second round on a rotated mesh fences probe_success past round 1 while keeping RTT history."""
    import time

    now = time.time()
    window_start = now - 300.0
    round1_end = now - 110.0
    labels = {"source": "a", "target": "b", "expected": "reachable", "module": "icmp"}

    def query(_api, *, query, limit):
        if query == "max(pingmesh_coverage_window_seconds)":
            return [{"value": 90.0}]
        if query == 'probe_success{expected=~"reachable|isolated"}[180s]':
            return [
                {
                    "metric": labels,
                    "values": [[round1_end - 20.0, 0.0], [round1_end + 35.0, 1.0]],
                }
            ]
        if "duration_seconds" in query:
            if "offset" in query:
                return [
                    {
                        "metric": labels,
                        "values": [[now - 260.0, 0.01], [now - 210.0, 0.01]],
                    }
                ]
            return [
                {
                    "metric": labels,
                    "values": [[round1_end - 15.0, 0.01], [round1_end + 35.0, 0.01]],
                }
            ]
        return []

    monkeypatch.setattr(recorded, "prometheus_query_for", query)
    result = recorded.recorded_mesh(
        None,
        baselines={("a", "b"): 0.01},
        after=window_start,
        outcomes_after=round1_end,
    )
    assert result["anomalies"] == []
    assert result["summary"]["latency_status"] == "verified"
