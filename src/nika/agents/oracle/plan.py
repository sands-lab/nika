"""Build a task's reference diagnosis plan from a session or a benchmark row."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from nika.problems.support.oracle import (
    OraclePlaybook,
    OracleStep,
    healthy_playbook,
    triage,
)
from nika.problems.support.oracle_access import native_step
from nika.workflows.benchmark.healthy import HEALTHY_PROBLEM

# Benchmark row fields that select the deployment a failure instance targets.
_DEPLOY_KEYS = (
    "topo_size",
    "topo",
    "igp",
    "bgp_mode",
    "rpki",
    "backend",
    "device_profile",
)


@dataclass
class FaultPlan:
    """Reference playbook and expected root causes for one injected fault."""

    fault_type: str
    playbook: OraclePlaybook
    root_causes: list[dict[str, str]]


def oracle_can_plan(
    scenario: str, faults: list[str], *, release: str | None = None
) -> bool:
    """Whether the installed registry has *scenario* and a playbook for each fault.

    The tasks of a release whose environments and failures run only on its
    engine, such as 0.1.0, fail this check.
    """
    from nika.net_env.net_env_pool import resolve_scenario_id
    from nika.problems.base import ProblemBase
    from nika.problems.registry import get_problem_class

    try:
        resolve_scenario_id(scenario)
    except ValueError:
        return False
    for fault in faults:
        if fault == HEALTHY_PROBLEM:
            continue
        problem = get_problem_class(fault, scenario, release=release)
        if problem is None or problem.oracle_playbook is ProblemBase.oracle_playbook:
            return False
    return True


def fault_plan(
    problem_name: str,
    scenario: str,
    scenario_params: dict[str, Any],
    inject: dict[str, Any],
    *,
    release: str | None = None,
    offline: bool = False,
) -> FaultPlan:
    """Instantiate *problem_name* on *scenario* and build its playbook."""
    from nika.problems.registry import get_problem_instance

    if problem_name == HEALTHY_PROBLEM:
        return FaultPlan(HEALTHY_PROBLEM, healthy_playbook(), [])
    problem = get_problem_instance(
        [problem_name], scenario, release=release, offline=offline, **scenario_params
    )
    params = problem.resolve_params(dict(inject))
    playbook = problem.oracle_playbook(params)
    playbook = replace(
        playbook, steps=[native_step(step, problem.net_env) for step in playbook.steps]
    )
    if playbook.anomaly and not any(step.evidence for step in playbook.steps):
        raise ValueError(
            f"{problem_name} playbook has no evidence step for this target"
        )
    causes = [
        {"resource_id": c.resource_id, "fault_type": c.fault_type}
        for c in problem.get_ground_truth().root_causes
    ]
    return FaultPlan(problem_name, playbook, causes)


def row_plans(row: dict[str, Any], *, release: str | None = None) -> list[FaultPlan]:
    """Plans for every fault of a benchmark case row, built without a lab."""
    from nika.workflows.benchmark.multi_fault import nested_inject_map, row_problems

    scenario = str(row["scenario"])
    params = {k: row[k] for k in _DEPLOY_KEYS if row.get(k) not in (None, "")}
    if row.get("problem") == HEALTHY_PROBLEM:
        return [fault_plan(HEALTHY_PROBLEM, scenario, params, {})]
    injects = nested_inject_map(row)
    return [
        fault_plan(
            name, scenario, params, injects.get(name, {}), release=release, offline=True
        )
        for name in row_problems(row)
    ]


def triaged_steps(playbooks: list[OraclePlaybook | None]) -> list[list[OracleStep]]:
    """Start the first fault playbook with the declared or default triage."""
    first_triage = next(
        (
            playbook.triage_step
            for playbook in playbooks
            if playbook is not None
            and playbook.anomaly
            and playbook.triage_step is not None
        ),
        None,
    )
    step_lists: list[list[OracleStep]] = []
    triaged = False
    for playbook in playbooks:
        steps = list(playbook.steps) if playbook is not None else []
        if playbook is not None and playbook.anomaly and not triaged:
            steps.insert(0, first_triage or triage())
            triaged = True
        step_lists.append(steps)
    return step_lists


def describe_plans(plans: list[FaultPlan]) -> list[dict[str, Any]]:
    """YAML-friendly view of *plans* for ``nika benchmark describe --oracle``."""
    views = []
    step_lists = triaged_steps([plan.playbook for plan in plans])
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
                "submit": plan.root_causes,
            }
        )
    return views
