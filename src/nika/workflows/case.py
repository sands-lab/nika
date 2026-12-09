"""Browse catalog presets and launch one through the normal session lifecycle."""

from pathlib import Path
from typing import Any

from nika.config import BENCHMARK_DIR
from nika.net_env.net_env_pool import (
    resolve_scenario_backend,
    scenario_requires_topo_size,
)
from nika.problems.registry import get_problem_class
from nika.workflows.benchmark.healthy import is_healthy_case
from nika.workflows.benchmark.isp_options import ISP_DEPLOY_KEYS
from nika.workflows.benchmark.load_config import (
    load_benchmark_input,
    load_candidate_catalog,
    normalize_benchmark_row,
)
from nika.workflows.benchmark.candidate_context import pool_context_key
from nika.workflows.benchmark.trials import (
    parse_task_selector,
    sanitize_token,
    task_id_for_row,
)

DEFAULT_CATALOG = BENCHMARK_DIR / "working" / "pool"
DEPLOY_KEYS = ("topo_size", *ISP_DEPLOY_KEYS)


def discover_case_failures(
    *, env: str | None, failure: str | None
) -> dict[str, set[str]]:
    """Candidate menu entries from registry contexts and working-pool filenames."""
    from nika.workflows.benchmark.generate import iter_failure_case_specs

    candidates: dict[str, set[str]] = {}
    for path in DEFAULT_CATALOG.glob("*/*.yaml"):
        if env and path.parent.name != env or failure and path.stem != failure:
            continue
        if not is_healthy_case(path.stem):
            candidates.setdefault(path.parent.name, set()).add(path.stem)
    for problem, scenario, _, _ in iter_failure_case_specs(
        include_benchmark_excluded=True, env=env, failure=failure
    ):
        candidates.setdefault(scenario, set()).add(problem)
    return candidates


def load_example_cases(
    catalog: Path | None = None,
    *,
    env: str | None = None,
    failure: str | None = None,
    task_id: str | None = None,
) -> list[dict[str, Any]]:
    """List complete presets in browse order."""
    return list(
        index_example_cases(catalog, env=env, failure=failure, task_id=task_id).values()
    )


def index_example_cases(
    catalog: Path | None = None,
    *,
    env: str | None = None,
    failure: str | None = None,
    task_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Use catalog presets and fill missing registered contexts for default browsing."""
    wanted = parse_task_selector(task_id)[0] if task_id is not None else None
    cases: dict[str, dict[str, Any]] = {}
    catalog_rows = (
        load_benchmark_input(catalog)
        if catalog is not None
        else load_candidate_catalog(DEFAULT_CATALOG, env=env, failure=failure)
    )
    for row in catalog_rows:
        if (env and row["scenario"] != env) or (failure and row["problem"] != failure):
            continue
        if is_healthy_case(row["problem"]) or len(row.get("problems", [])) > 1:
            continue
        cls = get_problem_class(row["problem"], row["scenario"])
        if cls is None:
            continue
        backend = resolve_scenario_backend(
            row["scenario"],
            backend=row.get("backend"),
            default_when_ambiguous="kathara",
        )
        if not cls.is_compatible(
            row["scenario"], row.get("device_profile"), backend=backend
        ):
            continue
        cases[task_id_for_row(row)] = {
            **row,
            "case_source": "catalog",
            "experimental": True,
        }
        if wanted is not None and wanted in cases:
            return {wanted: cases[wanted]}
    del catalog_rows
    if catalog is None:
        from nika.workflows.benchmark.generate import (
            iter_generated_failure_cases,
            iter_failure_case_specs,
        )
        from nika.utils.logger import log_warning_event

        covered = {pool_context_key(row) for row in cases.values()}
        # Hashed task IDs can retain only the beginning of a long scenario name.
        scenario_prefix = wanted.partition("__")[0] if wanted else ""
        specs = []
        for problem, scenario, size, options in iter_failure_case_specs(
            include_benchmark_excluded=True, env=env, failure=failure
        ):
            if scenario_prefix and not sanitize_token(scenario).startswith(
                scenario_prefix
            ):
                continue
            context = {
                "scenario": scenario,
                "problem": problem,
                "topo_size": size,
                **(options or {}),
            }
            if pool_context_key(context) in covered:
                continue
            specs.append((problem, scenario, size, options))
        for (
            problem,
            scenario,
            size,
            generated,
            rejected,
        ) in iter_generated_failure_cases(specs):
            for item in generated:
                row = normalize_benchmark_row(
                    {"scenario": scenario, "problem": problem, **item}
                )
                cases.setdefault(
                    task_id_for_row(row),
                    {**row, "case_source": "generated", "experimental": True},
                )
            if not generated:
                log_warning_event(
                    "case_unavailable",
                    f"No legal injection preset for {scenario}/{problem}/{size or '-'}",
                    scenario=scenario,
                    problem=problem,
                    rejected=rejected,
                )
            if wanted is not None and wanted in cases:
                return {wanted: cases[wanted]}

    if wanted is not None:
        raise ValueError(f"Unknown task id {task_id!r}")

    def sort_key(item):
        identifier, row = item
        return (
            row["scenario"],
            {"": 0, "s": 0, "m": 1, "l": 2}.get(row.get("topo_size", ""), 3),
            row.get("backend", "kathara") != "kathara",
            row.get("device_profile") or "",
            identifier,
        )

    return dict(sorted(cases.items(), key=sort_key))


def start_example_case(row: dict[str, Any], *, result_dir: str | None = None) -> str:
    """Validate, deploy an isolated lab, and inject the preset; leave it running."""
    from nika.workflows.benchmark.inject_resolve import validate_benchmark_case
    from nika.workflows.env.start import start_net_env
    from nika.workflows.failure.inject import inject_failure
    from nika.workflows.session.close import close_session

    options = {key: row[key] for key in ISP_DEPLOY_KEYS if key in row}
    from nika.workflows.benchmark.licensed import require_licensed_images

    require_licensed_images([row])
    validate_benchmark_case(
        row["scenario"],
        row["problem"],
        row["inject"],
        row.get("topo_size", ""),
        isp_options=options,
    )
    cls = get_problem_class(row["problem"], row["scenario"])
    params_class = getattr(cls, "Params", None)
    if params_class is not None:
        params_class.model_validate(row["inject"])
    size = (
        row.get("topo_size") if scenario_requires_topo_size(row["scenario"]) else None
    )
    session_id = start_net_env(
        row["scenario"],
        size,
        instance_tag="case",
        result_dir=result_dir,
        telemetry=row.get("telemetry"),
        traffic=row.get("traffic"),
        **options,
    )
    try:
        inject_failure(
            [row["problem"]],
            session_id=session_id,
            param_overrides=row["inject"],
            expected_root_causes=row.get("root_causes"),
        )
    except BaseException as exc:
        try:
            close_session(
                session_id=session_id,
                status="error" if isinstance(exc, Exception) else "aborted",
            )
        except Exception as cleanup_exc:
            from nika.utils.logger import log_warning_event

            log_warning_event(
                "case_cleanup_failed",
                f"Could not close session {session_id} after failed injection: {cleanup_exc}",
                session_id=session_id,
            )
        raise
    return session_id
