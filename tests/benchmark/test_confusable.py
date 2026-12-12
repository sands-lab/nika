"""Confusable-fault admission pairs are symmetric across declarations."""

from __future__ import annotations

import pytest

from nika.problems.registry import list_avail_problem_instances
from scripts.release_admission.confusable import FAMILIES, confusable_graph, neighbors

pytestmark = pytest.mark.contract


def test_confusable_pairs_are_symmetric_and_cover_declarations():
    graph = confusable_graph()
    for fault, others in graph.items():
        for other in others:
            assert fault in graph[other], (fault, other)
    for name, cls in list_avail_problem_instances().items():
        for other in cls.CONFUSABLE_WITH:
            assert other in neighbors(name)
            assert name in neighbors(other)
    assert "host_static_blackhole" in neighbors("host_incorrect_gateway")


def test_families_only_add_undeclared_pairs():
    declared = {
        frozenset((name, other))
        for name, cls in list_avail_problem_instances().items()
        for other in cls.CONFUSABLE_WITH
    }
    for group in FAMILIES:
        pairs = {frozenset((a, b)) for i, a in enumerate(group) for b in group[i + 1 :]}
        assert not pairs <= declared, group
