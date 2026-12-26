"""Manifest checks, task selection and image requirements for release runs."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from nika.benchmark_engine import benchmark_engine
from nika.benchmark_engine.client import EngineClient
from nika.engine_protocol import API_VERSION, EngineDescription, EngineError, TaskList
from nika.firecracker.engine import engine_variant
from nika.release.catalog import (
    BenchmarkRelease,
    ReleaseError,
    collect_images_for_cases,
    ensure_release_images,
    load_release,
    normalize_split,
    release_task_rows,
    verify_engine,
    verify_task_list,
)
from nika.release.official import (
    ReleaseReference,
    describe_drift,
    official_release_drift,
)
from nika.task_identity import parse_task_selector
from nika.workflows.benchmark.display import confirm_release_drift
from nika.workflows.benchmark.run_settings import check_run_settings
from nika.workflows.benchmark.trials import (
    Trial,
    expand_task_trials,
    select_trials,
)


def resolve_run_release(
    release_ref: str, split: str, release: BenchmarkRelease | None
) -> BenchmarkRelease:
    resolved_split = normalize_split(split, default="test")
    # The manifest alone: the release's benchmark engine owns its tasks.
    resolved = release or load_release(
        release_ref, split=resolved_split, read_tasks=False
    )
    if resolved.split != resolved_split:
        resolved = load_release(release_ref, split=resolved_split, read_tasks=False)
    return resolved


def check_release_plan(
    resolved: BenchmarkRelease,
    release_ref: str,
    agent_type: str,
    task_ids: list[str] | None,
    *,
    yes: bool,
) -> tuple[bool, ReleaseReference | None]:
    """Return launch permission and, independently, the verified official reference."""
    # Settings need only the manifest: check them before the benchmark engine
    # starts, which can mean building its image.
    check_run_settings(resolved, agent_type=agent_type)
    for selector in task_ids or []:
        parse_task_selector(selector)
    try:
        local = resolved
        if not local.manifest.get("engine") and not local.cases:
            local = replace(
                local,
                cases=load_release(
                    release_ref, split=resolved.split, read_tasks=None
                ).cases,
            )
        drift, reference = official_release_drift(local)
    except (ReleaseError, ValueError) as exc:
        print(f"Skipped the official release check for {resolved.ref}: {exc}")
    else:
        if drift.drifted and not confirm_release_drift(
            describe_drift(resolved, drift, reference), yes=yes
        ):
            print("Aborted.")
            return False, None
        if not drift.drifted and reference.source == "official":
            return True, reference
    return True, None


def verified_release_tasks(
    resolved: BenchmarkRelease,
) -> tuple[EngineDescription, TaskList]:
    engine = benchmark_engine()
    if isinstance(engine, EngineClient):
        engine.select_release_api(resolved)
    description = engine.describe(resolved.version)
    verify_engine(resolved, description)
    try:
        task_list = engine.list_tasks(resolved.version, resolved.split)
    except EngineError as exc:
        raise ReleaseError(
            f"The benchmark engine of {resolved.ref} could not list its "
            f"{resolved.split!r} tasks: {exc}"
        ) from exc
    verify_task_list(resolved, task_list)
    if isinstance(engine, EngineClient):
        # Spawned workers inherit the verified description with the client.
        engine.release_description = description
    return description, task_list


def plan_release_trials(
    resolved: BenchmarkRelease,
    task_list: TaskList,
    task_ids: list[str] | None,
    *,
    pinned_engine: dict[str, Any] | None,
    images: list[str],
    firecracker: bool,
    check_images: bool,
    lab_host_images: bool,
) -> tuple[list[Trial], list[Trial] | None]:
    """Build the full grid and resolve selectors before checking local licenses."""
    tasks = task_list.tasks
    if not task_ids:
        tasks = [task for task in tasks if task.slice != "vendor_twin"]
    all_trials = expand_task_trials(
        tasks,
        resolved.n_trials,
        # Only the in-process engine snapshots a deployed lab.
        rows=release_task_rows(resolved.version, resolved.split)
        if firecracker and pinned_engine is None
        else None,
    )
    if firecracker and pinned_engine is not None:
        api_version = pinned_engine.get("api", API_VERSION)
        options = {"api_version": api_version} if api_version != API_VERSION else {}
        for index, trial in enumerate(all_trials):
            if trial.task is None:
                raise ValueError("A release VM requires a benchmark task")
            variant = engine_variant(
                pinned_engine["image"],
                resolved.version,
                resolved.split,
                images,
                trial.task.scenario,
                **options,
            )
            all_trials[index] = replace(trial, engine_vm=variant)
    planned = select_trials(all_trials, task_ids) if task_ids else None
    # A pinned engine prepares its lab images; vendor twins still check host licenses.
    if check_images and not firecracker and not lab_host_images:
        from nika.workflows.benchmark.licensed import require_licensed_images

        active = planned if planned is not None else all_trials
        if pinned_engine is None:
            rows = release_task_rows(resolved.version, resolved.split)
            selected = [rows[k] for k in dict.fromkeys(t.case_key for t in active)]
            require_licensed_images(selected)
            ensure_release_images(resolved, collect_images_for_cases(selected))
        else:
            twins = {
                t.case_key: t.task
                for t in active
                if t.task is not None and t.task.slice == "vendor_twin"
            }
            if twins:
                rows = (
                    release_task_rows(resolved.version, resolved.split)
                    if any(not t.router_platform for t in twins.values())
                    else {}
                )
                require_licensed_images(
                    [
                        {
                            "scenario": t.scenario,
                            "device_profile": t.router_platform,
                        }
                        if t.router_platform
                        else rows[t.task_id]
                        for t in twins.values()
                    ]
                )

    return all_trials, planned
