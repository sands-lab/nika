"""Multi-fault tasks: the tested catalog and the checks for user combinations.

``cases.yaml`` lists the multi-fault tasks a benchmark release may contain.
Each task fixes its deployment and every failure's parameters and passed the
live combination test. Benchmark files outside a release may combine any
registered failures; ``check_multi_fault_task`` rejects combinations that
cannot be injected, without promising that their symptoms appear.

A combination may place the same failure more than once. Each placement is
addressed by its instance key from ``fault_instance_keys``: the bare failure
name when it occurs once, ``name[1]``, ``name[2]`` and so on when repeated.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import yaml

from nika.problems.multi import fault_instance_keys

CATALOG = Path(__file__).with_name("cases.yaml")
# Deployment fields a catalog task may fix besides the scenario.
DEPLOY_KEYS = ("topo_size", "igp", "bgp_mode", "rpki", "backend", "device_profile")


@dataclass(frozen=True)
class FailureCombination:
    """Failures that are admitted together, with the tasks that realize them."""

    name: str
    description: str
    failures: tuple[str, ...]
    tasks: tuple[dict[str, Any], ...]
    # Public evidence that the failures occur together.
    sources: tuple[dict[str, Any], ...] = ()
    # Delay of every failure after the first, when the order matters.
    trigger_at: str | None = None
    # Time the network needs to converge after the last failure.
    settle: str = "0s"

    @property
    def instance_keys(self) -> list[str]:
        return fault_instance_keys(self.failures)

    def schedule(self, inject: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        """Return the task schedule for ``inject``, or ``None`` when untimed."""
        if self.trigger_at is None:
            return None
        from nika.schedule import seconds

        start = seconds(self.trigger_at) + seconds(self.settle)
        return {
            "agent_start": f"{start:g}s",
            "events": [
                {
                    "problem": name,
                    "inject": dict(inject[key]),
                    "at": self.trigger_at if index else "0s",
                }
                for index, (name, key) in enumerate(
                    zip(self.failures, self.instance_keys, strict=True)
                )
            ],
        }

    def rows(self) -> list[dict[str, Any]]:
        """Benchmark rows of every task, without ground truth."""
        rows = []
        for task in self.tasks:
            row = {"scenario": task["scenario"]}
            row.update({key: task[key] for key in DEPLOY_KEYS if key in task})
            schedule = self.schedule(task["inject"])
            if schedule is None:
                row["problems"] = list(self.failures)
                row["inject"] = {
                    key: dict(task["inject"][key]) for key in self.instance_keys
                }
            else:
                row["schedule"] = schedule
            rows.append(row)
        return rows


@cache
def _catalog() -> dict[str, FailureCombination]:
    combinations = {}
    for entry in yaml.safe_load(CATALOG.read_text(encoding="utf-8")):
        combination = FailureCombination(
            name=entry["name"],
            description=entry["description"],
            failures=tuple(entry["failures"]),
            tasks=tuple(entry["tasks"]),
            sources=tuple(entry.get("sources") or ()),
            trigger_at=entry.get("trigger_at"),
            settle=entry.get("settle", "0s"),
        )
        if not combination.sources:
            raise ValueError(f"{combination.name} needs at least one source")
        if len(combination.failures) < 2:
            raise ValueError(f"{combination.name} needs two failure placements")
        for task in combination.tasks:
            if set(task["inject"]) != set(combination.instance_keys):
                raise ValueError(f"{combination.name} task does not set every failure")
        if combination.name in combinations:
            raise ValueError(f"Duplicate failure combination {combination.name!r}")
        combinations[combination.name] = combination
    return combinations


def list_combinations() -> list[FailureCombination]:
    return [_catalog()[name] for name in sorted(_catalog())]


def get_combination(name: str) -> FailureCombination:
    try:
        return _catalog()[name]
    except KeyError:
        raise ValueError(f"Unknown failure combination {name!r}") from None


def _str_inject(params: dict[str, Any]) -> dict[str, str]:
    return {str(key): str(value) for key, value in params.items()}


def row_members(row: dict[str, Any]) -> list[tuple[str, str, dict[str, str]]]:
    """Ordered ``(failure, instance key, params)`` placements of a row.

    Timed rows take one placement per failure event, so repeated failures keep
    distinct keys and parameters; untimed rows read their nested inject map.
    """
    from nika.workflows.benchmark.multi_fault import (
        nested_inject_map,
        row_member_problems,
    )

    names = row_member_problems(row)
    keys = fault_instance_keys(names)
    if row.get("schedule"):
        events = [e for e in row["schedule"]["events"] if e.get("problem")]
        return [
            (name, key, _str_inject(event.get("inject") or {}))
            for name, key, event in zip(names, keys, events, strict=True)
        ]
    if len(names) > 1:
        inject = row.get("inject") or {}
        return [
            (name, key, _str_inject(inject.get(key) or {}))
            for name, key in zip(names, keys, strict=True)
        ]
    inject = nested_inject_map(row)
    return [(name, key, inject.get(key, {})) for name, key in zip(names, keys)]


def task_placement(row: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Per-placement params of a multi-fault row, keyed by instance key."""
    return {key: params for _, key, params in row_members(row)}


def _deployment(row: dict[str, Any]) -> dict[str, Any]:
    deploy = {key: row[key] for key in DEPLOY_KEYS if row.get(key) not in (None, "")}
    deploy.setdefault("topo_size", "")
    return deploy


def combination_for_row(row: dict[str, Any], release: str | None = None) -> str | None:
    """The catalog combination whose task a multi-fault row reproduces.

    The deployment fields the task fixes, the failures in order, every
    placement's params, and the timing must all match.
    """
    from nika.schedule import normalize_schedule

    timed = bool(row.get("schedule"))
    members = row_members(row)
    failures = tuple(name for name, _, _ in members)
    placement = {key: params for _, key, params in members}
    deploy = _deployment(row)
    scenario = str(row.get("scenario") or "")
    for combination in list_combinations():
        if (
            combination.failures != failures
            or (combination.trigger_at is not None) != timed
        ):
            continue
        for task in combination.tasks:
            fixed = {key: task[key] for key in DEPLOY_KEYS if key in task}
            if (
                task["scenario"] == scenario
                and all(deploy.get(key) == value for key, value in fixed.items())
                and {
                    key: _str_inject(task["inject"][key])
                    for key in combination.instance_keys
                }
                == placement
                and (
                    not timed
                    or normalize_schedule(
                        row["schedule"], scenario, release
                    ).case_value()
                    == normalize_schedule(
                        combination.schedule(task["inject"]), scenario, release
                    ).case_value()
                )
            ):
                return combination.name
    return None


def check_multi_fault_task(row: dict[str, Any], release: str | None = None) -> None:
    """Reject a multi-fault task whose failures cannot all be injected.

    Each failure must be registered, compatible with the deployment, and have
    params that fit its schema and the topology. Passing does not mean the
    failures produce a joint symptom; only catalog tasks are tested for that.
    """
    from nika.problems.registry import get_problem_class
    from nika.workflows.benchmark.inject_resolve import validate_benchmark_case
    from nika.workflows.benchmark.multi_fault import row_member_problems

    names = row_member_problems(row)
    if len(names) < 2:
        return
    if not row.get("schedule") and set(row.get("inject") or {}) != set(
        fault_instance_keys(names)
    ):
        raise ValueError(
            "Multi-fault task must provide parameters for every declared failure"
        )
    scenario = str(row["scenario"])
    deploy = _deployment(row)
    topo_size = str(deploy.pop("topo_size") or "")
    errors = []
    for name, _key, params in row_members(row):
        try:
            cls = get_problem_class(name, scenario, release)
            if cls is None:
                raise ValueError("unknown failure")
            if cls.Params is not None:
                cls.Params.model_validate(params)
            validate_benchmark_case(
                scenario,
                name,
                params,
                topo_size,
                isp_options=deploy or None,
                release=release,
                combined=True,
            )
        except ValueError as exc:  # pydantic errors are ValueErrors
            errors.append(f"{name}: {exc}")
    if errors:
        raise ValueError("Multi-fault task cannot be injected: " + "; ".join(errors))


__all__ = [
    "FailureCombination",
    "check_multi_fault_task",
    "combination_for_row",
    "get_combination",
    "list_combinations",
    "row_members",
    "task_placement",
]
