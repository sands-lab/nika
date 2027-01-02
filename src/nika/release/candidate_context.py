"""Shared candidate-pool helpers for audit and coverage-guided selection."""

from __future__ import annotations

import json
import random
from collections import defaultdict
from copy import deepcopy
from typing import Any

from nika.incident import is_healthy_case
from nika.net_env.deploy_options import OPTION_KEYS
from nika.net_env.net_env_pool import list_all_net_envs, scenario_selects_protocols
from nika.task import task_definition
from nika.task_identity import benchmark_option_id

MAJOR_SCENARIOS: tuple[str, ...] = tuple(
    name for name, spec in list_all_net_envs().items() if spec.coverage_major
)


def normalize_topo_scale(row: dict[str, Any]) -> str:
    """Return ``s`` / ``m`` / ``l`` or ``fixed`` for fixed-size scenarios."""
    scale = str(row.get("topo_size") or "").strip()
    if scale in {"s", "m", "l"}:
        return scale
    return "fixed"


def deployment_profile_key(row: dict[str, Any]) -> tuple[str, str, bool]:
    return (
        str(row.get("igp") or ""),
        str(row.get("bgp_mode") or ""),
        bool(row.get("rpki", False)),
    )


def stack_profile_key(row: dict[str, Any]) -> tuple[str, str]:
    """Backend + device-stack identity (empty when not declared on the row)."""
    return (
        str(row.get("backend") or ""),
        str(row.get("device_profile") or ""),
    )


def deployment_environment_key(
    row: dict[str, Any],
) -> tuple[str, str, str, str, bool, str, str]:
    """Identity of one benchmark deployment environment (protocols and platform included)."""
    return (
        str(row.get("scenario") or ""),
        normalize_topo_scale(row),
        *deployment_profile_key(row),
        *stack_profile_key(row),
    )


def pool_context_key(row: dict[str, Any]) -> tuple[Any, ...]:
    """Collapse key: one representative inject per deployment context."""
    scenario = str(row.get("scenario") or "")
    # Keep the seed input stable: only these scenarios vary by protocol.
    protocol = (
        deployment_profile_key(row) if scenario_selects_protocols(scenario) else ()
    )
    return (
        row["failure"],
        scenario,
        normalize_topo_scale(row),
        *protocol,
        *stack_profile_key(row),
    )


def selection_context_key(row: dict[str, Any]) -> tuple[Any, ...]:
    """Distinct root-cause and deployment-environment identity."""
    return (str(row["failure"]), *deployment_environment_key(row))


def failure_domain_for(failure: str) -> str:
    from nika.failures.registry import get_failure_class

    if is_healthy_case(failure):
        return ""
    cls = get_failure_class(failure)
    if cls is None:
        return ""
    domain = cls.failure_domain
    return str(getattr(domain, "value", domain))


def collapse_candidates(
    rows: list[dict[str, Any]], *, seed: int = 42
) -> list[dict[str, Any]]:
    """Sample a target per deployment context, then an option for that target."""
    buckets = defaultdict(lambda: defaultdict(dict))
    for row in rows:
        option_id = row.get("candidate_option_id") or benchmark_option_id(row)
        # A device with multiple prefixes or interfaces gets one draw.
        nodes = tuple(
            sorted(
                {
                    cause["resource"]["node"]
                    for cause in row.get("root_causes") or []
                    if cause["resource"].get("node")
                }
            )
        )
        buckets[pool_context_key(row)][nodes][option_id] = row
    selected = []
    for context, targets in sorted(buckets.items()):
        rng = random.Random(json.dumps([seed, context]))
        options = targets[rng.choice(sorted(targets))]
        option = rng.choice(sorted(options))
        selected.append(dict(options[option], candidate_option_id=option))
    return selected


def row_to_case(row: dict[str, Any]) -> dict[str, Any]:
    """Export a flat benchmark case (strip loader-only fields)."""
    case: dict[str, Any] = {
        "scenario": row["scenario"],
        "failure": row["failure"],
        "inject": row.get("inject") or {},
    }
    topo_size = row.get("topo_size") or ""
    if topo_size:
        case["topo_size"] = topo_size
    for key in (
        *OPTION_KEYS,
        "telemetry",
        "traffic",
        "root_causes",
        "failures",
        "schedule",
    ):
        if row.get(key) is not None:
            case[key] = row[key]
    return deepcopy(task_definition(case))
