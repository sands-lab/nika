"""Failure selection and injection overrides for an incident."""

from __future__ import annotations

from typing import Any

from nika.utils.session_artifacts import HEALTHY_FAILURE

__all__ = [
    "HEALTHY_FAILURE",
    "diagnosis_prompt",
    "is_healthy_case",
    "join_failure_label",
    "nested_inject_map",
    "row_failures",
]


def diagnosis_prompt(net_desc: str) -> str:
    """Use identical instructions for healthy and faulty networks."""
    return f"""You are provided with the following network description and its current state:
{net_desc}

Your goal is to analyze the network condition and, if needed, use the available tools.
You need to generate a troubeshooting diagnosis report.
The report should reflect your assessment of the network's health, indicate any abnormal behavior you identify, and describe relevant findings based on your analysis.

Focus on producing an informative and coherent diagnostic report derived from the network state.
Do not need to propose any solutions or remediation steps at this stage."""


def is_healthy_case(failure: str | None) -> bool:
    return str(failure or "") == HEALTHY_FAILURE


def join_failure_label(failures: list[str]) -> str:
    return "+".join(failures)


def row_failures(row: dict[str, Any]) -> list[str]:
    raw = row.get("failures")
    if isinstance(raw, list) and raw:
        return [str(item) for item in raw]
    failure = str(row.get("failure") or "")
    if "+" in failure:
        return [part for part in failure.split("+") if part]
    if failure:
        return [failure]
    return []


def nested_inject_map(row: dict[str, Any]) -> dict[str, dict[str, str]]:
    failures = row_failures(row)
    inject = dict(row.get("inject") or {})
    if not failures:
        return {}
    if len(failures) == 1:
        return {failures[0]: {str(k): str(v) for k, v in inject.items()}}
    nested: dict[str, dict[str, str]] = {}
    for failure in failures:
        piece = inject.get(failure)
        if not isinstance(piece, dict) or not piece:
            raise ValueError(
                f"Multi-fault case must provide inject.{failure} mapping; got {piece!r}."
            )
        nested[failure] = {str(k): str(v) for k, v in piece.items()}
    return nested
