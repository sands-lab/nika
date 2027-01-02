"""Published coverage follows the split's fault IDs and ISP protocols."""

import pytest

from nika.config import BENCHMARK_DIR
from nika.net_env.net_env_pool import _NET_ENV_SPECS
from scripts.render_coverage_matrix import (
    DEFAULT_RELEASE,
    DOCS_PATH,
    release_pairs,
    render_coverage,
)

pytestmark = pytest.mark.contract


def test_coverage_keeps_published_ids_and_protocols(monkeypatch):
    pairs = release_pairs(BENCHMARK_DIR / "releases" / "0.2.0")
    assert {
        ("k8s_lab", "frr_service_down"),
        ("isp_abilene/isis", "icmp_frag_needed_filter_misconfiguration"),
        ("isp_abilene/ebgp", "bgp_max_prefix_exceeded"),
    } <= pairs
    assert {failure for _, failure in pairs}.isdisjoint(
        {"routing_service_down", "healthy"}
    )
    # The test suite registers an extra topology outside the shipped catalog.
    monkeypatch.delitem(_NET_ENV_SPECS, "simple_bgp")
    assert DOCS_PATH.read_text() == render_coverage(DEFAULT_RELEASE)
