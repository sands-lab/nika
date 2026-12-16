"""Materialize structured root-cause labels on benchmark case rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from nika.failures.rca import canonical_root_causes
from nika.failures.rca.inventory import load_offline_net_env
from nika.failures.rca.materialize import (
    assert_root_causes_match,
    combine_ground_truth,
    ground_truth_for_case,
)
from nika.incident import is_healthy_case
from nika.net_env.isp.identity import ISP_DEPLOY_KEYS
from nika.schedule import Schedule
from nika.task import Task, task_definition
from nika.utils.yaml_io import write_yaml_atomic


def _materialize_schedule(task: Task, plan: Schedule, env: Any) -> dict[str, Any]:
    normalized = task.model_dump(mode="json")
    events, causes = [], []
    for event in plan.events:
        if event.failure:
            truth = ground_truth_for_case(
                failure=event.failure,
                params=event.inject,
                scenario=normalized["scenario"],
                net_env=env,
            )
            if event.root_causes is not None:
                assert_root_causes_match(truth, event.root_causes)
            roots = canonical_root_causes(truth.root_causes)
            causes.extend(truth.root_causes)
            event = event.model_copy(update={"root_causes": roots})
        events.append(event)
    normalized["schedule"] = plan.model_copy(update={"events": events}).case_value()
    normalized["root_causes"] = canonical_root_causes(
        list({cause.pair_key(): cause for cause in causes}.values())
    )
    return normalized


def materialize_case(
    row: dict[str, Any],
    *,
    env_cache: dict[tuple[Any, ...], Any] | None = None,
) -> dict[str, Any]:
    """Copy identity fields and attach ``root_causes`` from the failure class."""
    task = Task.model_validate(row)
    out = task.to_row()
    out["topo_size"] = task.topo_size or None
    if not task.schedule and is_healthy_case(task.failure):
        return out

    profile = {key: out[key] for key in ISP_DEPLOY_KEYS if key in out}
    cache = env_cache if env_cache is not None else {}
    key = (task.scenario, task.topo_size, *profile.items())
    if key not in cache:
        cache[key] = load_offline_net_env(task.scenario, task.topo_size, **profile)
    env = cache[key]
    if task.schedule is not None:
        return _materialize_schedule(task, task.schedule, env)
    if len(task.failures) > 1:
        gt = combine_ground_truth(
            ground_truth_for_case(
                failure=name,
                params=out["inject"][name],
                scenario=task.scenario,
                net_env=env,
            )
            for name in task.failures
        )
    else:
        gt = ground_truth_for_case(
            failure=task.failure,
            params=out["inject"],
            scenario=task.scenario,
            net_env=env,
        )
    out["root_causes"] = canonical_root_causes(gt.root_causes)
    out.pop("root_causes_status", None)
    return out


def materialize_cases(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    env_cache: dict[tuple[Any, ...], Any] = {}
    return [materialize_case(row, env_cache=env_cache) for row in rows]


def write_cases_yaml(
    path: str | Path,
    *,
    seed: Any,
    cases: list[dict[str, Any]],
) -> None:
    write_yaml_atomic(
        Path(path), {"seed": seed, "cases": [task_definition(row) for row in cases]}
    )
