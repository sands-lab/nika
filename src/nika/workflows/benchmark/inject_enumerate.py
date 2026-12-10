"""Semantic inject-target enumeration built on the canonical resolver."""

from __future__ import annotations

from nika.problems.support.benchmark_targets import (
    unique as _unique,
    workload_exercises,
)
from nika.workflows.benchmark.inject_resolve import (
    DEFAULT_SEED,
    _benchmark_problem_class,
    _resolve,
)


def enumerate_inject_params(
    problem: str,
    scenario: str,
    topo_size: str = "",
    *,
    isp_options: dict[str, str] | None = None,
    net_env=None,
    require_workload: bool = True,
) -> list[dict[str, str]]:
    """Return legal target variants while retaining canonical auxiliary knobs."""
    base, ctx = _resolve(
        problem,
        scenario,
        topo_size,
        seed=DEFAULT_SEED,
        isp_options=isp_options,
        net_env=net_env,
    )
    problem_cls = _benchmark_problem_class(problem)
    return [
        option
        for option in _unique(problem_cls.benchmark_inject_options(ctx, base))
        if not require_workload or workload_exercises(problem_cls, ctx.net_env, option)
    ]
