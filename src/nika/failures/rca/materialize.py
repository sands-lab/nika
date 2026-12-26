"""Offline ground-truth helpers used by catalog generation and migrate."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from nika.failures.rca.models import (
    FailureGroundTruth,
    UnresolvedRootCauseError,
    canonical_root_causes,
)

if TYPE_CHECKING:
    from nika.failures.base import Failure


def combine_ground_truth(parts: Iterable[FailureGroundTruth]) -> FailureGroundTruth:
    """Combine the resolved faults in injection order, without parsing them again."""
    return FailureGroundTruth(
        is_anomaly=True,
        root_causes=[cause for part in parts for cause in part.root_causes],
        failure_domain="multiple_faults",
    )


def offline_failure(
    *,
    failure: str,
    params: BaseModel | dict[str, Any] | None,
    scenario: str,
    topo_size: str = "",
    net_env: Any = None,
) -> Failure:
    """The failure bound to a deployment and parameters, without a lab."""
    from nika.failures.rca.inventory import load_offline_net_env
    from nika.failures.registry import get_failure_class

    cls = get_failure_class(failure)
    if cls is None:
        raise UnresolvedRootCauseError(f"Unknown failure {failure!r}.")
    # Runtime constructors can open a lab. Offline mapping needs only the
    # deployment and the class's own parameter and resource definitions.
    instance = cls.__new__(cls)
    instance.net_env = (
        net_env if net_env is not None else load_offline_net_env(scenario, topo_size)
    )
    instance.scenario_name = scenario
    instance.parse_params(params)
    return instance


def ground_truth_for_case(
    *,
    failure: str,
    params: BaseModel | dict[str, Any] | None,
    scenario: str,
    topo_size: str = "",
    net_env: Any = None,
) -> FailureGroundTruth:
    return offline_failure(
        failure=failure,
        params=params,
        scenario=scenario,
        topo_size=topo_size,
        net_env=net_env,
    ).get_ground_truth()


def assert_root_causes_match(actual: FailureGroundTruth | dict, expected: list) -> None:
    left = canonical_root_causes(
        actual.root_causes
        if isinstance(actual, FailureGroundTruth)
        else actual.get("root_causes") or []
    )
    right = canonical_root_causes(expected)
    if left != right:
        raise ValueError(
            "Injected ground truth does not match materialized benchmark "
            f"root_causes.\nactual={left}\nexpected={right}"
        )
