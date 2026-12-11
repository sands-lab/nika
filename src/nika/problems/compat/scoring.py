"""Scoring rules that only published releases apply."""

from __future__ import annotations

from collections.abc import Callable

from nika.problems.rca import RootCause
from nika.problems.rca.models import FaultResource

# The published scorer folds both ends of these faults into one resource.
FOLDED_ENDPOINT_FAULTS = frozenset({"bgp_max_prefix_exceeded"})


def published_endpoint_fold(
    truths: list[RootCause],
    within: Callable[[FaultResource, FaultResource], bool],
) -> tuple[Callable[[FaultResource], FaultResource], Callable[[RootCause], RootCause]]:
    """Return resource and cause maps that fold the endpoints of folded faults.

    A resource inside any ground-truth endpoint of a folded fault maps to the
    endpoint with the smallest ID. Without such endpoints both maps return
    their argument.
    """
    endpoints = [
        item.resource for item in truths if item.fault_type in FOLDED_ENDPOINT_FAULTS
    ]

    def fold_resource(resource: FaultResource) -> FaultResource:
        if any(within(resource, target) for target in endpoints):
            return min(endpoints, key=lambda target: target.id)
        return resource

    def fold_cause(item: RootCause) -> RootCause:
        if endpoints and item.fault_type in FOLDED_ENDPOINT_FAULTS:
            return item.model_copy(update={"resource": fold_resource(item.resource)})
        return item

    return fold_resource, fold_cause
