"""Oracle evidence and recovery decision of the load balancer overload failure."""

from __future__ import annotations

import pytest

from nika.problems.service_networking.load_balancer import (
    _vip_recovered,
    _vip_slower_than_control,
)
from nika.problems.support.ab_helpers import AbSummary

pytestmark = pytest.mark.unit


def _probe(p50: float, p95: float, *, failed: int = 0) -> AbSummary:
    return AbSummary(
        complete_requests=60, failed_requests=failed, percentiles_ms={50: p50, 95: p95}
    )


def test_healthy_vip_with_backend_tail_is_recovered():
    # A few requests waited behind a slow page on one backend (dev Nightly 49080285153).
    assert _vip_recovered(_probe(11, 930), _probe(11, 13))


def test_vip_close_to_slow_control_is_recovered():
    assert _vip_recovered(_probe(627, 1986), _probe(655, 1519))


def test_overloaded_vip_is_not_recovered():
    assert not _vip_recovered(_probe(1500, 4000), _probe(12, 15))


def test_vip_errors_or_missing_samples_are_not_recovered():
    assert not _vip_recovered(_probe(11, 20, failed=1), _probe(11, 13))
    assert not _vip_recovered(AbSummary(raw="timeout"), _probe(11, 13))


def _paired(vip: list[tuple[str, float]], control: list[tuple[str, float]]) -> str:
    return "\n".join(
        f"{label} {code} {seconds}"
        for pair in zip(vip, control)
        for label, (code, seconds) in zip(("vip", "control"), pair)
    )


def test_one_control_timeout_does_not_void_vip_slowdown():
    # campus_lan l, release-engine Nightly 49499137911: the VIP median was 6x
    # the parallel path's, but one control request timed out.
    output = _paired(
        [("000", 10.0), ("200", 5.48), ("200", 5.89), ("200", 4.71), ("000", 10.0)],
        [("200", 0.40), ("200", 1.52), ("200", 0.98), ("200", 0.65), ("000", 10.0)],
    )
    assert _vip_slower_than_control(output)


def test_vip_close_to_control_or_failing_control_is_not_evidence():
    # Same trial, second attempt: the parallel web server was queueing too.
    slow_control = _paired(
        [("200", 1.84), ("200", 7.57), ("200", 2.80), ("200", 1.30), ("200", 2.36)],
        [("200", 2.57), ("200", 2.35), ("200", 2.16), ("200", 3.14), ("200", 2.98)],
    )
    assert not _vip_slower_than_control(slow_control)
    failing_control = _paired(
        [("000", 10.0)] * 5,
        [("000", 0.01), ("000", 0.01), ("000", 0.01), ("200", 0.01), ("200", 0.01)],
    )
    assert not _vip_slower_than_control(failing_control)
