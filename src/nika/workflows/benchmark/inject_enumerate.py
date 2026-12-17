"""Semantic inject-target enumeration built on the canonical resolver."""

from __future__ import annotations

from nika.failures.support.benchmark_targets import (
    unique as _unique,
)
from nika.failures.support.benchmark_targets import (
    workload_exercises,
)
from nika.workflows.benchmark.inject_resolve import (
    DEFAULT_SEED,
    TargetInventory,
    _benchmark_failure_class,
    _resolve,
)


def enumerate_inject_params(
    failure: str,
    scenario: str,
    topo_size: str = "",
    *,
    deploy_options: dict[str, str] | None = None,
    net_env=None,
) -> list[dict[str, str]]:
    """Return legal target variants while retaining canonical auxiliary knobs."""
    base, ctx = _resolve(
        failure,
        scenario,
        topo_size,
        seed=DEFAULT_SEED,
        deploy_options=deploy_options,
        inventory=TargetInventory.from_deployment(
            scenario, topo_size, deploy_options=deploy_options, net_env=net_env
        ),
    )
    failure_cls = _benchmark_failure_class(failure)
    return [
        option
        for option in _unique(failure_cls.benchmark_inject_options(ctx, base))
        if workload_exercises(failure_cls, ctx.net_env, option)
    ]
