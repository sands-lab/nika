"""Read mesh history and report latency coverage separately from readiness."""

import math
import time

from nika.service.kathara.prometheus_api import prometheus_query_for
from nika.service.pingmesh.baseline import sustained_high_latency

_OUTCOME_QUERY = 'min_over_time(probe_success{{expected="reachable"}}[{w}s]) or max_over_time(probe_success{{expected="isolated"}}[{w}s])'
_RAW_OUTCOME_QUERY = 'probe_success{{expected=~"reachable|isolated"}}[{w}s]'
_LATENCY_QUERY = 'probe_icmp_duration_seconds{{phase="rtt",expected="reachable"}}[{w}s]'


def _after(stamp, after: float | None) -> bool:
    return after is None or (isinstance(stamp, (int, float)) and stamp >= after)


def pingmesh_window_sec(api) -> int:
    """Seconds per query window, so each window holds two scrapes of every page.

    One target page (a coverage window of at most 30 s) keeps the one-minute
    window. Rotated pages widen it to two full rotations so a 1 s service
    discovery refresh at a 30 s page boundary cannot leave a target with only
    one 15 s scrape.
    """
    try:
        rows = prometheus_query_for(
            api, query="max(pingmesh_coverage_window_seconds)", limit=None
        )
        coverage = float(rows[0]["value"]) if rows else 0.0
    except (ValueError, TypeError, KeyError):
        coverage = 0.0
    if not math.isfinite(coverage) or coverage <= 30:
        return 60
    return 2 * int(math.ceil(coverage))


def _probe_outcomes(api, after: float | None, window_sec: int) -> list[dict]:
    """Worst probe outcome per pair over the last window, from ``after`` on.

    While the window still reaches back before ``after``, read the raw samples
    and drop the earlier ones, so a start-up drop is not reported.
    """
    if after is None or time.time() - after >= window_sec:
        return prometheus_query_for(
            api, query=_OUTCOME_QUERY.format(w=window_sec), limit=None
        )
    rows = []
    raw = prometheus_query_for(
        api, query=_RAW_OUTCOME_QUERY.format(w=window_sec), limit=None
    )
    for series in raw:
        points = [
            value
            for stamp, value in series.get("values") or []
            if _after(stamp, after) and isinstance(value, (int, float))
        ]
        if not points:
            continue
        labels = series["metric"]
        worst = max if labels.get("expected") == "isolated" else min
        rows.append({"metric": labels, "value": worst(points)})
    return rows


def recorded_mesh(
    api,
    intent=None,
    *,
    baselines: dict[tuple[str, str], float | None],
    after: float | None = None,
    outcomes_after: float | None = None,
) -> dict:
    """Audit recorded probe outcomes and latency; ``after`` fences earlier samples."""
    window_sec = pingmesh_window_sec(api)
    outcome_fence = after if outcomes_after is None else outcomes_after
    rows = _probe_outcomes(api, outcome_fence, window_sec)
    if not rows:
        raise RuntimeError("No recorded probe samples are available yet.")
    anomalies = []
    for row in rows:
        labels = row["metric"]
        expected = 0 if labels.get("expected") == "isolated" else 1
        if row["value"] != expected:
            anomalies.append(
                {
                    "source": labels["source"],
                    "target": labels["target"],
                    "type": "policy_violation" if expected == 0 else "unreachable",
                    "detail": f"{labels.get('module')} probe success={row['value']}",
                }
            )
    unavailable = prometheus_query_for(api, query='up{job="pingmesh"} == 0', limit=None)
    for row in unavailable:
        labels = row["metric"]
        anomalies.append(
            {
                "source": labels["source"],
                "target": labels["target"],
                "type": "unknown",
                "detail": "The endpoint prober scrape failed.",
            }
        )
    latency_query = _LATENCY_QUERY.format(w=window_sec)
    latency = prometheus_query_for(api, query=latency_query, limit=None)
    previous_latency = prometheus_query_for(
        api, query=f"{latency_query} offset {window_sec}s", limit=None
    )
    previous = {
        (row["metric"]["source"], row["metric"]["target"]): row["values"]
        for row in previous_latency
    }
    current = {
        (row["metric"]["source"], row["metric"]["target"]): row["values"]
        for row in latency
    }
    paths = set(baselines) | set(current)
    paths.update(
        (row["metric"]["source"], row["metric"]["target"])
        for row in rows
        if row["metric"].get("expected") != "isolated"
        and row["metric"].get("module", "icmp") == "icmp"
    )
    unverified = []
    latency_failed = False
    for source, target in sorted(paths):
        path = (source, target)
        baseline = baselines.get(path)
        threshold = (
            intent.latency_threshold_ms(0) / 1000
            if intent is not None and intent.max_expected_rtt_ms is not None
            else None
        )
        basis = "declared design limit"
        if baseline is not None:
            relative = max(0.05, baseline * 2.5, baseline + 0.075)
            if threshold is None or relative < threshold:
                threshold = relative
                basis = f"healthy baseline {baseline} seconds"

        # Count raw scrapes, not overlapping maxima or resampled instant values.
        def values(points):
            return [
                value
                for stamp, value in points
                if _after(stamp, after)
                and isinstance(value, (int, float))
                and math.isfinite(value)
                and value > 0
            ]

        samples = values(current.get(path, []))
        earlier = values(previous.get(path, []))
        if threshold is None or min(len(samples), len(earlier)) < 2:
            unverified.append(
                {
                    "source": source,
                    "target": target,
                    "type": "latency_unverified",
                    "detail": "A declared latency limit or healthy baseline and repeated observations are required.",
                }
            )
            continue
        high = sustained_high_latency(samples, threshold)
        prior_high = sustained_high_latency(earlier, threshold)
        if not high or not prior_high:
            continue
        latency_failed = True
        anomalies.append(
            {
                "source": source,
                "target": target,
                "type": "high_latency",
                "detail": f"ICMP RTT exceeds {threshold} seconds ({basis}) in {prior_high}/{len(earlier)} and {high}/{len(samples)} samples in consecutive one-minute windows",
            }
        )
    pairs = {(row["metric"]["source"], row["metric"]["target"]) for row in rows}
    return {
        "summary": {
            "total_pairs": len(pairs),
            "observed_targets": len(rows),
            "anomaly_count": len(anomalies),
            "latency_status": "failed"
            if latency_failed
            else "unverified"
            if unverified
            else "verified"
            if paths
            else "not_applicable",
            "latency_pairs": len(paths),
            "latency_unverified_pairs": len(unverified),
        },
        "anomalies": anomalies,
        "unverified": unverified,
    }
