"""Browse catalog presets and launch one through the normal session lifecycle."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from nika.config import BENCHMARK_POOL_DIR
from nika.failures.registry import get_failure_class
from nika.incident import is_healthy_case
from nika.net_env import deploy_options
from nika.net_env.net_env_pool import (
    resolve_scenario_backend,
    scenario_requires_topo_size,
)
from nika.release.candidate_context import pool_context_key
from nika.release.load_config import (
    load_benchmark_input,
    load_candidate_catalog,
    normalize_benchmark_row,
)
from nika.task_identity import (
    index_rows_by_task_id,
    parse_task_selector,
    task_id_for_row,
)

DEPLOY_KEYS = ("topo_size", *deploy_options.DEPLOY_KEYS)


def discover_case_failures(
    *, env: str | None, failure: str | None
) -> dict[str, set[str]]:
    """Candidate menu entries from registry contexts and working-pool filenames."""
    from nika.workflows.benchmark.generate import iter_failure_case_specs

    candidates: dict[str, set[str]] = {}
    for path in BENCHMARK_POOL_DIR.glob("*/*.yaml"):
        if env and path.parent.name != env or failure and path.stem != failure:
            continue
        if not is_healthy_case(path.stem):
            candidates.setdefault(path.parent.name, set()).add(path.stem)
    for failure_id, scenario, _, _ in iter_failure_case_specs(
        include_benchmark_excluded=True, env=env, failure=failure
    ):
        candidates.setdefault(scenario, set()).add(failure_id)
    return candidates


def load_example_cases(
    catalog: Path | None = None,
    *,
    env: str | None = None,
    failure: str | None = None,
    task_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return compatible single-fault presets in browse order, with stable IDs."""
    wanted = parse_task_selector(task_id)[0] if task_id is not None else None
    if catalog is None or Path(catalog).resolve() == BENCHMARK_POOL_DIR.resolve():
        rows = load_candidate_catalog(
            BENCHMARK_POOL_DIR, env=env, failure=failure, task_id=wanted
        )
    else:
        # A custom directory need not use scenario and failure names as paths.
        rows = load_benchmark_input(catalog)
    cases = index_rows_by_task_id(_compatible_presets(rows, env, failure))
    del rows
    if catalog is None and (wanted is None or wanted not in cases):
        covered = {pool_context_key(row) for row in cases.values()}
        for row in _uncovered_presets(covered, env, failure, wanted):
            identifier = task_id_for_row(row)
            cases.setdefault(identifier, row)
            if identifier == wanted:
                break

    if wanted is not None:
        if wanted not in cases:
            raise ValueError(f"Unknown task id {task_id!r}")
        cases = {wanted: cases[wanted]}

    def sort_key(row):
        return (
            row["scenario"],
            {"": 0, "s": 0, "m": 1, "l": 2}.get(row.get("topo_size", ""), 3),
            row.get("backend", "kathara") != "kathara",
            row.get("device_profile") or "",
            row["task_id"],
        )

    for key, row in cases.items():
        row.update(task_id=key, experimental=True)
    return sorted(cases.values(), key=sort_key)


def _compatible_presets(
    rows: list[dict[str, Any]], env: str | None, failure: str | None
) -> Iterator[dict[str, Any]]:
    for row in rows:
        if (env and row["scenario"] != env) or (failure and row["failure"] != failure):
            continue
        if is_healthy_case(row["failure"]) or len(row.get("failures", [])) > 1:
            continue
        cls = get_failure_class(row["failure"])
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
        row["case_source"] = "catalog"
        yield row


def _uncovered_presets(
    covered: set[tuple[Any, ...]],
    env: str | None,
    failure: str | None,
    wanted: str | None,
) -> Iterator[dict[str, Any]]:
    from nika.utils.logger import log_warning_event
    from nika.workflows.benchmark.generate import (
        iter_failure_case_specs,
        iter_generated_failure_cases,
    )

    specs = []
    for failure_id, scenario, size, options in iter_failure_case_specs(
        include_benchmark_excluded=True, env=env, failure=failure, task_id=wanted
    ):
        context = {
            "scenario": scenario,
            "failure": failure_id,
            "topo_size": size,
            **(options or {}),
        }
        if pool_context_key(context) in covered:
            continue
        specs.append((failure_id, scenario, size, options))
    for (
        failure_id,
        scenario,
        size,
        generated,
        rejected,
    ) in iter_generated_failure_cases(specs):
        for item in generated:
            row = normalize_benchmark_row(
                {"scenario": scenario, "failure": failure_id, **item}
            )
            row["case_source"] = "generated"
            yield row
        if not generated:
            log_warning_event(
                "case_unavailable",
                f"No legal injection preset for {scenario}/{failure_id}/{size or '-'}",
                scenario=scenario,
                failure_id=failure_id,
                rejected=rejected,
            )


def start_example_case(row: dict[str, Any], *, result_dir: str | None = None) -> str:
    """Validate, deploy an isolated lab, and inject the preset; leave it running."""
    from nika.agents.sandbox.backend import ensure_sandbox_hooks_registered
    from nika.execution.env_start import start_net_env
    from nika.execution.fault_inject import inject_failure
    from nika.execution.session_close import close_session
    from nika.metrics.stack import ensure_monitoring_hooks_registered
    from nika.workflows.benchmark.inject_resolve import validate_benchmark_case

    ensure_sandbox_hooks_registered()
    ensure_monitoring_hooks_registered()

    options = {key: row[key] for key in deploy_options.DEPLOY_KEYS if key in row}
    from nika.workflows.benchmark.licensed import require_licensed_images

    require_licensed_images([row])
    validate_benchmark_case(
        row["scenario"],
        row["failure"],
        row["inject"],
        row.get("topo_size", ""),
        deploy_options=options,
    )
    cls = get_failure_class(row["failure"])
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
            [row["failure"]],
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
        except Exception as cleanup_exc:  # noqa: BLE001 - preserve injection error
            from nika.utils.logger import log_warning_event

            log_warning_event(
                "case_cleanup_failed",
                f"Could not close session {session_id} after failed injection: {cleanup_exc}",
                session_id=session_id,
            )
        raise
    return session_id
