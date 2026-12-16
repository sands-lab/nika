"""Build a task's reference diagnosis plan from a session or a benchmark row."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from nika.failures.support.oracle import (
    OraclePlaybook,
    OracleStep,
    healthy_playbook,
    triage,
)
from nika.failures.support.oracle_access import native_step
from nika.incident import HEALTHY_FAILURE
from nika.net_env.isp.identity import ISP_DEPLOY_KEYS

if TYPE_CHECKING:
    from nika.failures.base import Failure

# Benchmark row fields that select the deployment a failure instance targets.
_DEPLOY_KEYS = ("topo_size", *ISP_DEPLOY_KEYS)


@dataclass
class FaultPlan:
    """Reference playbook and expected root causes for one injected fault."""

    fault_type: str
    playbook: OraclePlaybook
    root_causes: list[dict[str, str]]


def fault_playbook(failure: Failure, params: Any) -> OraclePlaybook:
    """The failure's playbook in the commands its target nodes run.

    Raises ``ValueError`` or ``RuntimeCapabilityError`` when the diagnosis tools
    cannot show the fault on this target.
    """
    playbook = failure.oracle_playbook(params)
    playbook = replace(
        playbook, steps=[native_step(step, failure.net_env) for step in playbook.steps]
    )
    if playbook.anomaly and not any(step.evidence for step in playbook.steps):
        raise ValueError(
            f"{failure.root_cause_name} playbook has no evidence step for this target"
        )
    return playbook


def fault_plan(
    failure_name: str,
    scenario: str,
    scenario_params: dict[str, Any],
    inject: dict[str, Any],
    *,
    offline: bool = False,
) -> FaultPlan:
    """Instantiate *failure_name* on *scenario* and build its playbook."""
    from nika.failures.registry import create_failure

    if failure_name == HEALTHY_FAILURE:
        return FaultPlan(HEALTHY_FAILURE, healthy_playbook(), [])
    failure = create_failure(
        [failure_name], scenario, offline=offline, **scenario_params
    )
    params = failure.resolve_params(dict(inject))
    playbook = fault_playbook(failure, params)
    causes = [
        {"resource_id": c.resource_id, "fault_type": c.fault_type}
        for c in failure.get_ground_truth().root_causes
    ]
    return FaultPlan(failure_name, playbook, causes)


def row_plans(row: dict[str, Any]) -> list[FaultPlan]:
    """Plans for every fault of a benchmark case row, built without a lab."""
    from nika.incident import nested_inject_map, row_failures

    scenario = str(row["scenario"])
    params = {k: row[k] for k in _DEPLOY_KEYS if row.get(k) not in (None, "")}
    if row["failure"] == HEALTHY_FAILURE:
        return [fault_plan(HEALTHY_FAILURE, scenario, params, {})]
    injects = nested_inject_map(row)
    return [
        fault_plan(name, scenario, params, injects.get(name, {}), offline=True)
        for name in row_failures(row)
    ]


def submission_causes(
    fault_type: str,
    causes: list[dict[str, str]],
    catalog: set[str] | None = None,
) -> list[dict[str, str]]:
    """Choose visible resources for one occurrence, counting equivalent endpoints once."""
    from nika.failures.registry import get_failure_class

    visible = [c for c in causes if catalog is None or c["resource_id"] in catalog]
    if len(visible) > 1:
        cls = get_failure_class(fault_type)
        if cls is not None and cls.root_cause_resource_match == "any":
            return visible[:1]
    return visible


def triaged_steps(
    playbooks: list[OraclePlaybook | None], *, pingmesh: bool
) -> list[list[OracleStep]]:
    """Steps to run per playbook; the first fault playbook starts with triage."""
    step_lists: list[list[OracleStep]] = []
    triaged = not pingmesh
    for playbook in playbooks:
        steps = list(playbook.steps) if playbook is not None else []
        if playbook is not None and playbook.anomaly and not triaged:
            steps.insert(0, triage())
            triaged = True
        step_lists.append(steps)
    return step_lists


def describe_plans(plans: list[FaultPlan], *, pingmesh: bool) -> list[dict[str, Any]]:
    """YAML-friendly view of *plans* for ``nika benchmark describe --oracle``."""
    views = []
    step_lists = triaged_steps([plan.playbook for plan in plans], pingmesh=pingmesh)
    for plan, plan_steps in zip(plans, step_lists, strict=True):
        steps = []
        for index, step in enumerate(plan_steps, start=1):
            args = "<from earlier output>" if callable(step.args) else dict(step.args)
            item: dict[str, Any] = {"step": index, "purpose": step.purpose}
            item["call"] = {"tool": step.tool, "args": args}
            if step.expect is not None:
                item["expect"] = step.expect.description
            if step.evidence:
                item["evidence"] = True
            steps.append(item)
        views.append(
            {
                "fault_type": plan.fault_type,
                "finding": plan.playbook.finding,
                "steps": steps,
                "submit": submission_causes(plan.fault_type, plan.root_causes),
            }
        )
    return views
