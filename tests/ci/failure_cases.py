"""Pick one runnable inject → verify → symptom → recover case per failure for PR CI.

Candidates come, in order, from a changed benchmark row on a PR-runnable scenario, the curated Nightly case in ``tests/support/failure_catalog.py``, a row of ``benchmark/working/cases.yaml``, and the compatible scenarios whose seeded parameters form a legal benchmark task. A requested scenario wins; otherwise lighter scenarios come first. Vendor device profiles need licensed images, so PR CI does not select them.
"""

from __future__ import annotations

import inspect
import json
import posixpath
import subprocess
from dataclasses import asdict, replace
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

import yaml

from tests.support.failure_catalog import (
    FAILURE_CASES,
    FailureE2ECase,
)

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
# Only these PR deployments request a small topology. Cluster jobs use
# their declared default, and fixed topologies take no size argument.
_KATHARA_SIZED = frozenset(
    {
        "dc_clos",
        "campus_lan",
        "enterprise_branch",
        "p4_dc_gateway",
        "p4_dc_fabric",
        "sdn_l3_clos",
    }
)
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
    from nika.failures.registry import failure_classes

    target = (REPO / path).resolve()
    names = []
    for name, cls in failure_classes().items():
        source = inspect.getsourcefile(cls)
        if source and Path(source).resolve() == target:
            names.append(name)
    return sorted(names)


def failures_in_package(path: str) -> list[str]:
    """Registered failure ids defined in the package directory of ``path``."""
    from nika.failures.registry import failure_classes

    package = (REPO / path).resolve().parent
    return sorted(
        name
        for name, cls in failure_classes().items()
        if (source := inspect.getsourcefile(cls))
        and Path(source).resolve().parent == package
    )


def case_failures(row: dict) -> list[str]:
    """Read just the incident from a task file or an inline catalog row."""
    from nika.task import resolve_incident

    names, _ = resolve_incident(row)
    return names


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
        if isinstance(data.get("failure"), dict):  # one pool candidate file
            scenario = (data.get("scenario") or {}).get("name")
            failure = data["failure"]
            return [
                {**row, "scenario": scenario, "failure": failure.get("fault_type")}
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

    # Old base revisions used different keys for the same incident. Keep
    # the head rows untouched so they still go through current validation.
    before = set()
    for row in rows(path, base):
        for old, new in (("problem", "failure"), ("problems", "failures")):
            if old in row and new not in row:
                row[new] = row.pop(old)
        before.add(json.dumps(row, sort_keys=True))
    return [
        row for row in rows(path, None) if json.dumps(row, sort_keys=True) not in before
    ]


@lru_cache(maxsize=1)
def _curated() -> tuple[FailureE2ECase, ...]:
    return tuple(
        case
        for case in FAILURE_CASES
        if case.licensed_profile is None and case.scenario in _RANK
    )


@lru_cache(maxsize=1)
def _working_rows() -> tuple[dict, ...]:
    path = REPO / "benchmark" / "working" / "cases.yaml"
    if not path.is_file():
        return ()
    from nika.release.load_config import read_benchmark_document

    # Only single-failure cases have an unambiguous set of inject parameters.
    return tuple(
        {**row, "failure": names[0]}
        for row in read_benchmark_document(path)["cases"]
        if len(names := case_failures(row)) == 1 and not row.get("schedule")
    )


def _row_case(row: dict) -> FailureE2ECase | None:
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
        failure=row["failure"],
        scenario=scenario,
        env_run_args=args,
        topo_size=topo,
        inject_params=dict(row.get("inject") or {}) or None,
    )


def _column_cases(failure: str) -> list[FailureE2ECase]:
    from nika.failures.registry import compatible_columns
    from nika.net_env.net_env_pool import parse_column

    options = []
    for column in compatible_columns(failure):
        scenario, config = parse_column(column)
        if scenario.startswith("isp_") and config in _ISP_COLUMN_ARGS:
            args, isp = _ISP_COLUMN_ARGS[config]
            options.append(
                FailureE2ECase(
                    failure=failure,
                    scenario="isp_abilene",
                    env_run_args=args,
                    topo_size="",
                    deploy_options=isp,
                )
            )
        elif scenario in _KATHARA_SIZED:
            options.append(
                FailureE2ECase(
                    failure=failure, scenario=scenario, env_run_args=("-s", "s")
                )
            )
        elif scenario in _RANK:
            options.append(
                FailureE2ECase(failure=failure, scenario=scenario, topo_size="")
            )
    return options


def failure_domain(failure: str) -> str:
    """Return the declared ``FailureDomain`` value of ``failure``, or ``unknown``."""
    from nika.failures.registry import get_failure_class

    cls = get_failure_class(failure)
    if cls is None:
        return "unknown"
    domain = getattr(cls, "failure_domain", None)
    if domain is None and getattr(cls, "META", None) is not None:
        domain = getattr(cls.META, "failure_domain", None)
    return str(getattr(domain, "value", domain) or "unknown")


@lru_cache(maxsize=64)
def _cached_offline_env(scenario: str, topo_size: str, deploy_options_json: str):
    from nika.failures.rca.inventory import load_offline_net_env

    options = json.loads(deploy_options_json) if deploy_options_json else {}
    return load_offline_net_env(scenario, topo_size=topo_size, **options)


@cache
def _is_legal_cached(
    failure: str,
    scenario: str,
    topo_size: str,
    inject_seed: int,
    deploy_options_json: str,
) -> bool:
    from nika.workflows.benchmark.inject_resolve import (
        resolve_inject_params,
        validate_benchmark_case,
    )

    deploy_options = json.loads(deploy_options_json) if deploy_options_json else None
    try:
        net_env = _cached_offline_env(scenario, topo_size, deploy_options_json)
        inject = resolve_inject_params(
            failure,
            scenario,
            topo_size,
            seed=inject_seed,
            deploy_options=deploy_options,
            net_env=net_env,
        )
        validate_benchmark_case(
            scenario,
            failure,
            inject,
            topo_size,
            deploy_options=deploy_options,
            net_env=net_env,
        )
    except ValueError:
        return False
    return True


def _is_legal(case) -> bool:
    """Whether the benchmark generator accepts the parameters ``case`` injects.

    Compatible columns come from tags, which do not describe the topology: a
    failure that needs a point-to-point link has no target on a shared LAN.
    """
    opts_json = (
        json.dumps(case.deploy_options, sort_keys=True) if case.deploy_options else ""
    )
    return _is_legal_cached(
        case.failure,
        case.scenario,
        case.topo_size,
        case.inject_seed,
        opts_json,
    )


def select_failure_case(
    failure: str,
    scenario: str | None = None,
    inject: dict | None = None,
    topo_size: str | None = None,
    device_profile: str | None = None,
    backend: str | None = None,
) -> dict | None:
    """Return one serializable case for ``failure``, or None if PR CI cannot run it."""
    from nika.failures.registry import get_failure_class

    if get_failure_class(failure) is None:
        return None

    def ranked(cases) -> list:
        return sorted(cases, key=lambda c: _rank(c.scenario, c.env_run_args))

    if scenario is not None and inject is not None:
        row = {
            "failure": failure,
            "scenario": scenario,
            "inject": inject,
            "topo_size": topo_size,
            "device_profile": device_profile,
            "backend": backend,
        }
        if changed := _row_case(row):
            return _as_dict(changed)

    def candidates():
        yield from ranked(c for c in _curated() if c.failure == failure)
        yield from ranked(
            c
            for row in _working_rows()
            if row["failure"] == failure and (c := _row_case(row)) is not None
        )
        # Tags do not describe the topology, so check that the generator
        # accepts a seeded compatible column.
        yield from (c for c in ranked(_column_cases(failure)) if _is_legal(c))

    fallback = None
    for case in candidates():
        if scenario is None or case.scenario == scenario:
            return _as_dict(case)
        if fallback is None:
            fallback = case
    return _as_dict(fallback) if fallback is not None else None


def _as_dict(case: FailureE2ECase) -> dict:
    data = asdict(case)
    data["env_run_args"] = list(case.env_run_args)
    data["checks"] = sorted(case.checks)
    data["id"] = f"{case.failure}@{case.scenario}"
    data["needs_clab"] = case.needs_clab
    # Kubernetes labs need the disk headroom the Nightly k8s job frees.
    data["needs_disk"] = case.scenario in {"k8s_lab", "llmd_lab"}
    # GitHub matrix entries carry no nulls.
    return {k: v for k, v in data.items() if v is not None}


def case_from_dict(data: dict) -> FailureE2ECase:
    """Rebuild the ``FailureE2ECase`` a planner dict describes."""
    fields = {
        k: v
        for k, v in data.items()
        if k not in {"id", "needs_clab", "needs_disk", "inject_variants"}
    }
    fields["env_run_args"] = tuple(fields.get("env_run_args") or ())
    fields["checks"] = frozenset(
        fields.get("checks") or ("verify", "symptom", "recover")
    )
    return FailureE2ECase(**fields)


def cases_from_dict(data: dict) -> list[FailureE2ECase]:
    """Expand a planner dict (including grouped ``inject_variants``) into cases."""
    base = case_from_dict(data)
    variants = data.get("inject_variants")
    if isinstance(variants, list) and variants:
        return [replace(base, inject_params=dict(variant)) for variant in variants]
    return [base]
