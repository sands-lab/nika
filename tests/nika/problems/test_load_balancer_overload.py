"""Recovery decision of the load balancer overload failure."""

from __future__ import annotations

import pytest

from nika.problems.service_networking.load_balancer import _vip_recovered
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
