"""Shared helpers for failure inject contract tests."""

from __future__ import annotations

from nika.execution.fault_inject import inject_failure as inject_failure_workflow
from nika.utils.session_store import SessionStore
from tests.benchmark.helpers import inject_params_from_benchmark_yaml


def resolve_inject_params(
    scenario: str,
    failure: str,
    *,
    topo_size: str = "",
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    try:
        params = inject_params_from_benchmark_yaml(scenario, failure, topo_size)
    except ValueError:
        from nika.workflows.benchmark.inject_resolve import (
            resolve_inject_params as bench_resolve,
        )

        params = bench_resolve(failure, scenario, topo_size, seed=42)
    if overrides:
        params.update(overrides)
    return params


def inject_and_assert_ground_truth(
    session_id: str,
    scenario: str,
    failure: str,
    params: dict[str, str],
) -> None:
    inject_failure_workflow([failure], session_id=session_id, param_overrides=params)
    failures = SessionStore().list_failure_injections(session_id=session_id)
    matching = [row for row in failures if row.get("problem_name") == failure]
    assert matching, f"No failure record for {failure}"
    assert matching[-1].get("status") == "injected"

    session_dir = SessionStore().get_session(session_id)["session_dir"]
    import json
    from pathlib import Path

    gt_path = Path(session_dir) / "ground_truth.json"
    assert gt_path.is_file(), "ground_truth.json must exist after inject"
    ground_truth = json.loads(gt_path.read_text(encoding="utf-8"))
    assert ground_truth.get("is_anomaly") is True
    assert ground_truth.get("root_causes"), f"missing root_causes for {failure}"
    fault_types = {
        item.get("fault_type") for item in ground_truth.get("root_causes") or []
    }
    assert failure in fault_types
