"""Release tasks as a benchmark engine reads them from its own split files.

The engine owns a release's task rows: it normalizes them, computes their
task IDs and resource classes, and turns a task ID into the trial it deploys.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from nika.benchmark_engine.protocol import EngineError, TaskInfo, TrialRequest
from nika.incident import is_healthy_case, row_failures
from nika.net_env.isp.identity import ISP_DEPLOY_KEYS
from nika.release.catalog import release_task_rows as release_task_rows
from nika.release.resource_class import resource_class_for_row
from nika.task_identity import (
    index_rows_by_task_id as index_rows_by_task_id,
)
from nika.task_identity import (
    task_id_for_row,
    task_label,
)


def task_info(row: dict[str, Any]) -> TaskInfo:
    """What ``list_tasks`` reports about one task row."""
    task_id = task_id_for_row(row)
    scenario = str(row["scenario"])
    return TaskInfo(
        task_id=task_id,
        slice=row.get("slice"),
        router_platform=row.get("router_platform"),
        vendor_tier=row.get("vendor_tier"),
        base_task_id=row.get("base_task_id"),
        objectives=row.get("objectives"),
        scenario=scenario,
        topo_size=row.get("topo_size") or None,
        resource_class=resource_class_for_row({**row, "case_key": task_id}),
        faults=row_failures(row),
        label=task_label(row),
    )


class ResolvedTask(BaseModel):
    """Deployment inputs owned by the engine after it resolves a task source."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task: dict[str, Any]
    failures: list[str]
    inject: dict[str, Any]
    expected_root_causes: list[Any] | None
    healthy: bool

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> ResolvedTask:
        """Project a catalog row onto the fields that the network deploys."""
        from nika.schedule import normalize_schedule
        from nika.telemetry import telemetry_field
        from nika.traffic.profiles import traffic_field

        failures = row_failures(row)
        task = {
            "scenario": row["scenario"],
            "failure": row["failure"],
            "topo_size": row.get("topo_size") or "",
            "inject": dict(row["inject"]),
            **{
                key: row[key]
                for key in ISP_DEPLOY_KEYS
                if row.get(key) not in (None, "")
            },
            **telemetry_field(row.get("telemetry")),
            **traffic_field(row.get("traffic")),
        }
        if row.get("schedule") is not None:
            task["schedule"] = normalize_schedule(row["schedule"]).case_value()
        if failures:
            task["failures"] = failures
        return cls(
            task=task,
            failures=failures,
            inject=task["inject"],
            expected_root_causes=None
            if row.get("root_causes_status") == "unresolved"
            else row.get("root_causes"),
            healthy=is_healthy_case(row["failure"]),
        )


def resolve_trial(request: TrialRequest) -> ResolvedTask:
    """Resolve the deployment inputs without changing the frontend request.

    A ``task_id`` request takes them from the release's split file. A task
    row runs only without a release.
    """
    if request.task_id is None:
        if request.release is not None:
            raise EngineError(
                f"Release {request.release} tasks start by task_id; this engine "
                "does not run a task row for a release."
            )
        assert request.task is not None
        return ResolvedTask(
            task=request.task,
            failures=request.failures,
            inject=request.inject,
            expected_root_causes=request.expected_root_causes,
            healthy=request.healthy,
        )
    assert request.release is not None and request.split is not None
    row = release_task_rows(request.release, request.split).get(request.task_id)
    if row is None:
        raise EngineError(
            f"Unknown task id {request.task_id!r} in release {request.release} "
            f"split {request.split!r}."
        )
    return ResolvedTask.from_row(row)
