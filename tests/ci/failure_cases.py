"""Pick one runnable inject → verify → symptom → recover case per failure for PR CI.

Candidates come, in order, from a changed benchmark row on a PR-runnable scenario, the curated Nightly case in ``tests/nika/problems/test_failure_e2e.py``, a row of ``benchmark/working/cases.yaml``, and the compatible scenarios whose seeded parameters form a legal benchmark task. A requested scenario wins; otherwise lighter scenarios come first. Vendor device profiles need licensed images, so PR CI does not select them.
"""

from __future__ import annotations

import inspect
import json
import posixpath
import subprocess
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]

# Lightest first. Every scenario here starts on a GitHub-hosted runner.
_RANK = (
    "dc_clos",
    "campus_lan",
    "enterprise_branch",
    "p4_dc_gateway",
    "p4_dc_fabric",
    "sdn_l3_clos",
    "min3clos",
    "k8s_lab",
    "isp_abilene",
    "isp_abilene_ebgp_rpki",
    "isp_abilene_ebgp_rtbh",
    "llmd_lab",
)
_KATHARA_SIZED = frozenset(_RANK[:6])
_ISP_COLUMN_ARGS: dict[str, tuple[tuple[str, ...], dict[str, Any]]] = {
    "isis": (("--igp", "isis"), {"igp": "isis", "bgp_mode": "none", "rpki": False}),
    "ospf": (("--igp", "ospf"), {"igp": "ospf", "bgp_mode": "none", "rpki": False}),
    "ibgp_rr": (
        ("--igp", "isis", "--bgp-mode", "ibgp_rr"),
        {"igp": "isis", "bgp_mode": "ibgp_rr", "rpki": False},
    ),
    "ebgp": (
        ("--igp", "ospf", "--bgp-mode", "ebgp"),
        {"igp": "ospf", "bgp_mode": "ebgp", "rpki": False},
    ),
}


def _rank(scenario: str, env_run_args: tuple[str, ...] = ()) -> tuple[int, int]:
    index = _RANK.index(scenario) if scenario in _RANK else len(_RANK)
    return index, int("containerlab" in env_run_args)


def failures_in_module(path: str) -> list[str]:
    """Registered failure ids whose class is defined in repository file ``path``."""
    from nika.problems.registry import list_avail_problem_instances

    target = (REPO / path).resolve()
    names = []
    for name, cls in list_avail_problem_instances().items():
        source = inspect.getsourcefile(cls)
        if source and Path(source).resolve() == target:
            names.append(name)
    return sorted(names)


def failures_in_package(path: str) -> list[str]:
    """Registered failure ids defined in the package directory of ``path``."""
    from nika.problems.registry import list_avail_problem_instances

    package = (REPO / path).resolve().parent
    return sorted(
        name
        for name, cls in list_avail_problem_instances().items()
        if (source := inspect.getsourcefile(cls))
        and Path(source).resolve().parent == package
    )


def changed_case_rows(path: str, *, base: str, repo: Path = REPO) -> list[dict]:
    """Tasks in benchmark YAML ``path`` that are new or changed since ``base``.

    ``path`` is a pool candidate file, a task matrix (inline tasks or task
    file references), or a single task file.
    """

    def read(rel: str, rev: str | None) -> str | None:
        if rev is None:
            file = repo / rel
            return file.read_text(encoding="utf-8") if file.is_file() else None
        shown = subprocess.run(
            ["git", "show", f"{rev}:{rel}"], cwd=repo, capture_output=True, text=True
        )
        return shown.stdout if shown.returncode == 0 else None

    def rows(rel: str, rev: str | None) -> list[dict]:
        text = read(rel, rev)
        data = yaml.safe_load(text) if text else None
        if not isinstance(data, dict):
            return []
        if "failure" in data:  # one pool candidate file
            scenario = (data.get("scenario") or {}).get("name")
            failure = data["failure"]
            return [
                {**row, "scenario": scenario, "problem": failure.get("fault_type")}
                for row in failure.get("cases") or []
            ]
        if "cases" not in data:  # one task file
            return [data] if isinstance(data.get("scenario"), str) else []
        tasks: list[dict] = []
        for entry in data.get("cases") or []:
            if isinstance(entry, dict):
                tasks.append(entry)
            elif isinstance(entry, str):
                ref = posixpath.normpath(posixpath.join(posixpath.dirname(rel), entry))
                tasks.extend(rows(ref, rev))
        return tasks

    before = {json.dumps(row, sort_keys=True) for row in rows(path, base)}
    return [
        row for row in rows(path, None) if json.dumps(row, sort_keys=True) not in before
    ]


@lru_cache(maxsize=1)
def _curated() -> tuple:
    import tests.nika.problems.test_failure_e2e as nightly

    return tuple(
        case
        for case in nightly._all_e2e_cases()
        if nightly._device_profile(case) is None and case.scenario in _RANK
    )


@lru_cache(maxsize=1)
def _working_rows() -> tuple[dict, ...]:
    path = REPO / "benchmark" / "working" / "cases.yaml"
    if not path.is_file():
        return ()
    from nika.workflows.benchmark.load_config import read_benchmark_document

    # The loader expands task file references, so every row is a mapping.
    return tuple(read_benchmark_document(path)["cases"])


def _row_case(row: dict):
    from tests.support.failure_e2e import FailureE2ECase

    scenario = row["scenario"]
    # Each backend's default device profile, written out or omitted.
    default_profile = "nokia_srlinux" if scenario == "min3clos" else "frr"
    if row.get("device_profile") not in (None, default_profile):
        return None
    if row.get("backend") not in (None, "kathara") and scenario != "min3clos":
        return None
    if scenario in _KATHARA_SIZED:
        topo = row.get("topo_size") or "s"
        if topo != "s":
            return None
        args: tuple[str, ...] = ("-s", "s")
    elif scenario == "min3clos":
        topo, args = "s", ()
    else:
        return None
    return FailureE2ECase(
        problem=row["problem"],
        scenario=scenario,
        env_run_args=args,
        topo_size=topo,
        inject_params=dict(row.get("inject") or {}) or None,
    )


def _column_cases(problem: str) -> list:
    from nika.net_env.net_env_pool import parse_column
    from nika.problems.registry import compatible_columns
    from tests.support.failure_e2e import FailureE2ECase

    options = []
    for column in compatible_columns(problem):
        scenario, config = parse_column(column)
        if scenario.startswith("isp_") and config in _ISP_COLUMN_ARGS:
            args, isp = _ISP_COLUMN_ARGS[config]
            options.append(
                FailureE2ECase(
                    problem=problem,
                    scenario="isp_abilene",
                    env_run_args=args,
                    topo_size="",
                    isp_options=isp,
                )
            )
        elif scenario in _KATHARA_SIZED:
            options.append(
                FailureE2ECase(
                    problem=problem, scenario=scenario, env_run_args=("-s", "s")
                )
            )
        elif scenario in _RANK:
            options.append(
                FailureE2ECase(problem=problem, scenario=scenario, topo_size="")
            )
    return options


def _is_legal(case) -> bool:
    """Whether the benchmark generator accepts the parameters ``case`` injects.

    Compatible columns come from tags, which do not describe the topology: a
    failure that needs a point-to-point link has no target on a shared LAN.
    """
    from nika.workflows.benchmark.inject_resolve import (
        resolve_inject_params,
        validate_benchmark_case,
    )

    try:
        inject = resolve_inject_params(
            case.problem,
            case.scenario,
            case.topo_size,
            seed=case.inject_seed,
            isp_options=case.isp_options,
        )
        validate_benchmark_case(
            case.scenario,
            case.problem,
            inject,
            case.topo_size,
            isp_options=case.isp_options,
        )
    except ValueError:
        return False
    return True


def select_failure_case(
    problem: str,
    scenario: str | None = None,
    inject: dict | None = None,
    topo_size: str | None = None,
    device_profile: str | None = None,
    backend: str | None = None,
) -> dict | None:
    """Return one serializable case for ``problem``, or None if PR CI cannot run it."""
    from nika.problems.registry import get_problem_class

    if get_problem_class(problem) is None:
        return None

    def ranked(cases) -> list:
        return sorted(cases, key=lambda c: _rank(c.scenario, c.env_run_args))

    rows = [r for r in _working_rows() if r.get("problem") == problem]
    known = [
        *ranked(c for c in _curated() if c.problem == problem),
        *ranked(c for r in rows if (c := _row_case(r)) is not None),
    ]
    if scenario is not None and inject is not None:
        row = {
            "problem": problem,
            "scenario": scenario,
            "inject": inject,
            "topo_size": topo_size,
            "device_profile": device_profile,
            "backend": backend,
        }
        if (changed := _row_case(row)) is not None:
            known.insert(0, changed)
    candidates = [*known, *ranked(_column_cases(problem))]
    preferred = [c for c in candidates if c.scenario == scenario]
    ordered = [*preferred, *(c for c in candidates if c.scenario != scenario)]
    chosen = next((c for c in ordered if c in known or _is_legal(c)), None)
    return None if chosen is None else _as_dict(chosen)


def _as_dict(case) -> dict:
    data = asdict(case)
    data["env_run_args"] = list(case.env_run_args)
    data["checks"] = sorted(case.checks)
    data["id"] = f"{case.problem}@{case.scenario}"
    args = case.env_run_args
    data["needs_clab"] = case.scenario == "min3clos" or "containerlab" in args
    # Kubernetes labs need the disk headroom the Nightly k8s job frees.
    data["needs_disk"] = case.scenario in {"k8s_lab", "llmd_lab"}
    # GitHub matrix entries carry no nulls.
    return {k: v for k, v in data.items() if v is not None}


def case_from_dict(data: dict):
    """Rebuild the ``FailureE2ECase`` a planner dict describes."""
    from tests.support.failure_e2e import FailureE2ECase

    fields = {
        k: v for k, v in data.items() if k not in {"id", "needs_clab", "needs_disk"}
    }
    fields["env_run_args"] = tuple(fields.get("env_run_args") or ())
    fields["checks"] = frozenset(
        fields.get("checks") or ("verify", "symptom", "recover")
    )
    return FailureE2ECase(**fields)
