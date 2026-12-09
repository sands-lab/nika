"""Helpers for multi-fault benchmark rows and injection overrides."""

from __future__ import annotations

from typing import Any

from nika.problems.multi import fault_instance_keys


def join_problem_label(problems: list[str]) -> str:
    return "+".join(problems)


def row_problems(row: dict[str, Any]) -> list[str]:
    raw = row.get("problems")
    if isinstance(raw, list) and raw:
        return [str(item) for item in raw]
    problem = str(row.get("problem") or "")
    if "+" in problem:
        return [part for part in problem.split("+") if part]
    if problem:
        return [problem]
    return []


def row_problem_types(row: dict[str, Any]) -> list[str]:
    """Distinct failure types of a row, in first-occurrence order."""
    return list(dict.fromkeys(row_member_problems(row)))


def row_member_problems(row: dict[str, Any]) -> list[str]:
    """Ordered failure placements of a row, including timed schedule events.

    A repeated failure appears once per placement, unlike ``row_problem_types``.
    """
    schedule = row.get("schedule")
    if isinstance(schedule, dict):
        return [
            str(event["problem"])
            for event in schedule.get("events") or ()
            if isinstance(event, dict) and event.get("problem")
        ]
    return row_problems(row)


def nested_inject_map(row: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Per-placement inject parameters keyed by ``fault_instance_keys``."""
    problems = row_problems(row)
    inject = dict(row.get("inject") or {})
    if not problems:
        return {}
    if len(problems) == 1:
        return {problems[0]: {str(k): str(v) for k, v in inject.items()}}
    nested: dict[str, dict[str, str]] = {}
    for problem in fault_instance_keys(problems):
        piece = inject.get(problem)
        if not isinstance(piece, dict) or not piece:
            raise ValueError(
                f"Multi-fault case must provide inject.{problem} mapping; got {piece!r}."
            )
        nested[problem] = {str(k): str(v) for k, v in piece.items()}
    return nested
