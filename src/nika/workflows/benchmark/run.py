"""Plan, schedule, resume and finalize benchmark batches."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property, partial
from pathlib import Path
from typing import Any

from nika.config import resolve_results_root
from nika.firecracker import firecracker_enabled
from nika.firecracker.schedule import clean_after_run, prebuild_images
from nika.firecracker.trial import reap_orphan_trials
from nika.metrics.run_progress import (
    run_display_name,
    update_progress,
    write_progress,
)
from nika.release.catalog import (
    RUN_CONFIG_FILENAME,
    SCORING,
    BenchmarkRelease,
    SplitName,
    load_run_record,
    releases_dir,
    use_local_engine_release,
)
from nika.release.load_config import load_benchmark_input, pinned_split
from nika.release.official import approved_engine_commits
from nika.release.provenance import merge_run_config, pinned_run_engine
from nika.run_config.loader import get_run_config
from nika.task import Task
from nika.task_identity import parse_task_selector, task_grid_sha256
from nika.utils.session_artifacts import write_json_atomic
from nika.workflows.benchmark import batch_scheduler, trial_execution
from nika.workflows.benchmark.display import (
    BenchmarkProgress,
    OutputMode,
    RunPlan,
    confirm_run,
    print_dashboard_link,
    print_deferred_warnings,
    print_inspect_hint,
    print_run_plan,
    quiet_third_party_logging,
)
from nika.workflows.benchmark.engine_lifecycle import release_engine
from nika.workflows.benchmark.release_plan import (
    check_release_plan,
    plan_release_trials,
    resolve_run_release,
    verified_release_tasks,
)
from nika.workflows.benchmark.run_settings import (
    build_job_metadata,
    build_run_identity,
    write_job_metadata,
)
from nika.workflows.benchmark.run_settings import (
    resolve_benchmark_options as resolve_benchmark_options,
)
from nika.workflows.benchmark.trials import (
    Trial,
    TrialScan,
    expand_trials,
    scan_trials,
    select_trials,
)
from nika.workflows.benchmark.worker_pool import (
    cleanup_benchmark_interrupt as cleanup_benchmark_interrupt,
)


def _maybe_start_inspect(
    results_root: Path, *, output_mode: OutputMode = "human"
) -> str | None:
    """Best-effort background inspect for interactive human (TTY) runs."""
    import sys

    if output_mode != "human" or not sys.stdout.isatty():
        return None
    try:
        from nika.inspect.serve import start_inspect_background

        return start_inspect_background(result_dir=results_root)
    except Exception as exc:  # noqa: BLE001 - advisory; never fail the run
        print(f"WARNING: could not start nika inspect: {exc}")
        return None


def _start_progress_monitoring() -> bool:
    """Export this run's progress to Prometheus when observability is on."""
    from nika.metrics.stack import start_monitoring

    try:
        return start_monitoring()
    except Exception as exc:  # noqa: BLE001 - monitoring is optional
        print(f"WARNING: benchmark progress monitoring unavailable: {exc}")
        return False


def _share_dashboard(
    run_id: str,
    results_root: Path,
    *,
    run_name: str,
    monitoring: bool,
    output_mode: OutputMode,
) -> str | None:
    """Open the run's public dashboard link when ``nika.metrics.share`` is on."""

    if not get_run_config().nika.metrics.share.enabled:
        return None
    if not monitoring:
        print(
            "WARNING: nika.metrics.share is enabled but observability is off; "
            "run `nika observability on` to get a dashboard link."
        )
        return None
    from nika.metrics.share import share_run

    try:
        record = share_run(
            run_id,
            results_root,
            started_at=datetime.now(UTC),
            run_name=run_name,
        )
    except Exception as exc:  # noqa: BLE001 - the link is optional
        print(f"WARNING: could not open the dashboard link: {exc}")
        return None
    if record is None:
        return None
    print_dashboard_link(record, output_mode=output_mode)
    return str(record["url"])


def select_trials_rows(
    rows: list[dict[str, Any]], task_ids: list[str] | None
) -> list[dict[str, Any]]:
    """Rows this launch runs (``--task-id`` narrows them)."""
    if not task_ids:
        return rows
    from nika.task_identity import task_id_for_row

    wanted = {parse_task_selector(selector)[0] for selector in task_ids}
    return [row for row in rows if task_id_for_row(row) in wanted]


def _ad_hoc_rows(
    benchmark_file: str | None,
    tasks: list[Task] | None,
    *,
    skip_licensed: bool,
    device_profiles: list[str] | None,
    check_images: bool,
    task_ids: list[str] | None,
) -> list[dict[str, Any]]:
    if tasks is not None:
        if not tasks:
            raise ValueError("A benchmark requires at least one task")
        rows = [task.to_row() for task in tasks]
    else:
        assert benchmark_file is not None
        if pin := pinned_split(Path(benchmark_file)):
            raise ValueError(
                f"Frozen tasks require --release {pin[0]} --split {pin[1]}"
            )
        rows = load_benchmark_input(benchmark_file)
    if skip_licensed or device_profiles:
        from nika.workflows.benchmark.licensed import select_rows

        rows = select_rows(
            rows, skip_licensed=skip_licensed, device_profiles=device_profiles
        )
    if not rows:
        print(f"No benchmark rows found in {benchmark_file}")
        return []
    if check_images:
        from nika.remote.config import is_remote_enabled

        if not is_remote_enabled():
            from nika.workflows.benchmark.licensed import require_licensed_images

            require_licensed_images(select_trials_rows(rows, task_ids))
    return rows


@dataclass
class _BenchmarkRun:
    """One launch and its full job. Only selected slots may be retried."""

    root: Path
    grid: list[Trial]
    trials: list[Trial]
    job: dict[str, Any]
    release_meta: dict[str, Any]
    is_release: bool
    verbose: bool
    output_mode: OutputMode
    inspect_url: str | None = None
    dashboard_url: str | None = None
    progress_started: bool = False
    explained_slots: set[str] = field(default_factory=set)

    @cached_property
    def run_id(self) -> str | None:
        value = self.release_meta.get("run_id") or self.job.get("run_id")
        return str(value) if value else None

    def scan(
        self,
        *,
        mutate: bool,
        resume: bool = True,
        completed_indices: set[int] | None = None,
    ) -> TrialScan:
        return scan_trials(
            trials=self.trials,
            result_dir=self.root,
            resume=resume,
            verbose=self.verbose,
            announce=False,
            mutate=mutate,
            completed_indices=completed_indices,
            explained=self.explained_slots,
        )

    @cached_property
    def unselected_pending(self) -> int:
        # These slots never change during this launch. Avoid indexing the grid
        # at all on the common path where the user selected the whole job.
        if len(self.grid) == len(self.trials):
            return 0
        selected = {trial.trial_id for trial in self.trials}
        return scan_trials(
            trials=[t for t in self.grid if t.trial_id not in selected],
            result_dir=self.root,
            resume=True,
            announce=False,
            mutate=False,
            explained=self.explained_slots,
        ).pending_count

    def refresh(self, selected_pending: int, *, status: str = "running") -> None:
        if not self.run_id:
            return
        total = len(self.grid)
        remaining = selected_pending + self.unselected_pending
        update_progress(
            self.run_id,
            result_dir=self.root,
            total_trials=total,
            completed_trials=max(0, total - remaining),
            pending_trials=remaining,
            status=status,
            release_meta=self.release_meta,
        )

    def prepare(self, plan: RunPlan, *, check_images: bool) -> None:
        """Persist a confirmed job and prepare shared resources before any trial starts."""
        results_root, job, agent_type = self.root, self.job, plan.agent_type
        from nika.agents.registry import get_agent_spec

        if get_agent_spec(agent_type).template is not None:
            from nika.agents.sandbox.backend import get_backend
            from nika.agents.sandbox.config import resolve_sandbox_config

            get_backend(resolve_sandbox_config()).preflight()

        if self.is_release:
            write_job_metadata(results_root, job)
        else:
            write_json_atomic(results_root / RUN_CONFIG_FILENAME, job, sort_keys=True)
        if self.run_id:
            # Named after the run's creation, which a resume keeps.
            run_name = run_display_name(
                job.get("model"), job.get("agent_type"), job.get("created_at")
            )
            remaining = plan.pending_count + self.unselected_pending
            write_progress(
                self.run_id,
                result_dir=results_root,
                status="running",
                total_trials=len(self.grid),
                completed_trials=len(self.grid) - remaining,
                pending_trials=remaining,
                benchmark_id=job.get("benchmark_id"),
                version=job.get("version"),
                agent_type=job.get("agent_type"),
                model=job.get("model"),
                run_name=run_name,
            )
            self.progress_started = True
            self.dashboard_url = _share_dashboard(
                self.run_id,
                results_root,
                run_name=run_name,
                monitoring=_start_progress_monitoring(),
                output_mode=self.output_mode,
            )
        if check_images:
            from nika.agents.sandbox.backend import prepare_sandbox_templates

            images = prepare_sandbox_templates([agent_type])
            from nika.net_env.utils.kathara.docker_files.docker_images import (
                ensure_nika_docker_images,
            )

            ensure_nika_docker_images(images)

        if firecracker_enabled():
            # VM copies left by a crashed earlier launch on this result dir.
            for orphan in reap_orphan_trials(str(results_root)):
                print(f"[firecracker] released VM copy left by trial {orphan}")

    def run_passes(
        self,
        scan: TrialScan,
        progress: BenchmarkProgress,
        run_batch: Callable[..., list[str]],
        retry_passes: int,
    ) -> tuple[int, list[str]]:
        """Rescan artifacts after each pass and clean only when retrying."""

        def finished(counted: bool) -> None:
            nonlocal remaining
            if counted:
                remaining -= 1
            self.refresh(remaining)

        failures: list[str] = []
        for attempt in range(retry_passes + 1):
            if attempt:
                scan = self.scan(mutate=True)
                progress.set_completed(len(self.trials) - scan.pending_count)
                self.refresh(scan.pending_count)
                if not scan.runnable:
                    if not scan.pending_count:
                        failures = []
                        print("\nAll trials completed after retries.")
                    break
                print(
                    f"\n[retry {attempt}/{retry_passes}] retrying "
                    f"{len(scan.runnable)} incomplete trial(s)"
                )
            before_pending = remaining = scan.pending_count
            failures = run_batch(
                [self.trials[i] for i in scan.runnable],
                progress=progress,
                on_trial_finished=finished if self.run_id else None,
            )
            scan = self.scan(mutate=False)
            self.refresh(scan.pending_count)
            if not scan.pending_count:
                if attempt:
                    print("\nAll trials completed after retries.")
                break
            if not failures:
                failures = [
                    f"incomplete trial {self.trials[i].trial_id}" for i in scan.runnable
                ]
            if attempt and scan.pending_count >= before_pending:
                print(
                    f"\nRetry made no progress ({scan.pending_count} trial(s) still "
                    "incomplete); stopping retries."
                )
                break
        return scan.pending_count, failures

    def execute(
        self,
        plan: RunPlan,
        scan: TrialScan,
        run_batch: Callable[..., list[str]],
        retry_passes: int,
    ) -> None:
        self.refresh(scan.pending_count)
        if firecracker_enabled():
            # Builds must finish before the case timeout starts.
            prebuild_images(
                [self.trials[i] for i in scan.runnable], max_parallel=plan.batch_size
            )
        self.inspect_url = _maybe_start_inspect(self.root, output_mode=self.output_mode)
        with BenchmarkProgress(
            len(self.trials),
            initial_completed=len(self.trials) - scan.pending_count,
            primary_metric=(self.job.get("scoring") or SCORING)["leaderboard_primary"],
            agent_type=plan.agent_type,
            model=plan.model,
            case_count=plan.case_count,
            n_trials=plan.n_trials,
            inspect_url=self.inspect_url,
            dashboard_url=self.dashboard_url,
            output_mode=self.output_mode,
        ) as progress:
            pending, failures = self.run_passes(scan, progress, run_batch, retry_passes)
        self.refresh(pending, status="finished")
        if firecracker_enabled():
            clean_after_run(self.trials)
        if failures:
            print(
                f"\n{len(failures)} trial(s) still FAILED "
                "(re-run the same command with --resume to retry only incomplete trials):"
            )
            for message in failures:
                print(f"  - {message.splitlines()[0]}")

    def report(self) -> None:
        """Keep completed trials intact even when rendering the final report fails."""
        try:
            from rich.console import Console

            from nika.utils.session_artifacts import iter_session_dirs
            from nika.workflows.eval.render import render_summary_report
            from nika.workflows.eval.report import build_summary_report

            report = build_summary_report(
                iter_session_dirs(str(self.root)),
                result_dir=self.root,
                n_trials_expected=None if self.is_release else len(self.grid),
                trial_grid=self.grid if self.is_release else None,
            )
            if report.n_trials_present:
                summary_console = (
                    Console(force_terminal=False, no_color=True)
                    if self.output_mode == "agent"
                    else None
                )
                render_summary_report(
                    report,
                    metric=report.primary_metric,
                    console=summary_console,
                )
        except Exception as report_error:  # noqa: BLE001 - reporting is advisory
            print(f"WARNING: could not render run summary: {report_error}")
        print_inspect_hint(
            self.root, url=self.inspect_url, output_mode=self.output_mode
        )
        if self.dashboard_url:
            print_dashboard_link(
                {"url": self.dashboard_url}, output_mode=self.output_mode
            )
        print_deferred_warnings(output_mode=self.output_mode)


def run_benchmark_trials(
    benchmark_file: str | None,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    *,
    n_trials: int = 1,
    batch_size: int = 1,
    heavy_batch_size: int = 1,
    result_dir: str | None = None,
    resume: bool = True,
    session_tag: str | None = None,
    case_timeout: int = 0,
    continue_on_error: bool = False,
    retry_passes: int = 0,
    release_meta: dict | None = None,
    task_ids: list[str] | None = None,
    yes: bool = False,
    verbose: bool = False,
    output_mode: OutputMode = "human",
    plan_header: str | None = None,
    job: dict[str, Any] | None = None,
    check_images: bool = True,
    skip_licensed: bool = False,
    device_profiles: list[str] | None = None,
    all_trials: list[Trial] | None = None,
    tasks: list[Task] | None = None,
) -> None:
    """Plan and confirm one launch. Release jobs supply a checked grid and identity.

    Local files and Python tasks must pass the same resume identity checks
    before this launch can change the existing job or its trial slots.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    if heavy_batch_size < 1:
        raise ValueError("heavy_batch_size must be >= 1")
    if n_trials < 1:
        raise ValueError("n_trials must be >= 1")
    if retry_passes < 0:
        raise ValueError("retry_passes must be >= 0")

    # Quiet MCP/httpx before lab deploy and agent work (default CLI UX).
    quiet_third_party_logging()
    from nika.agents.sandbox.backend import ensure_sandbox_hooks_registered
    from nika.metrics.stack import ensure_monitoring_hooks_registered

    ensure_sandbox_hooks_registered()
    ensure_monitoring_hooks_registered()

    if sum(source is not None for source in (benchmark_file, tasks, all_trials)) != 1:
        raise ValueError("Provide exactly one benchmark file, task list or trial grid")
    if (job is None) != (all_trials is None):
        raise ValueError("A release job and its trial grid must be supplied together")
    if all_trials is None:
        rows = _ad_hoc_rows(
            benchmark_file,
            tasks,
            skip_licensed=skip_licensed,
            device_profiles=device_profiles,
            check_images=check_images,
            task_ids=task_ids,
        )
        if not rows:
            return
        all_trials = expand_trials(rows, n_trials)
    else:
        rows = []
    release_meta = dict(release_meta or {})

    # ``all_trials`` is the job's full grid; ``trials`` is what this launch
    # runs. ``--task-id`` only narrows the launch, never the job's scope.
    trials = select_trials(all_trials, task_ids) if task_ids else all_trials

    results_root = resolve_results_root(result_dir)
    is_release = job is not None
    if job is None:
        job = merge_run_config(
            existing=load_run_record(results_root),
            proposed={
                "benchmark_id": None,
                "version": None,
                "split": None,
                "task_grid_sha256": task_grid_sha256(rows),
                "benchmark_ref": str(benchmark_file) if tasks is None else "python",
                **build_run_identity(
                    agent_type=agent_type,
                    model=model,
                    llm_provider=llm_provider,
                    max_steps=max_steps,
                    n_trials=n_trials,
                    case_timeout_sec=case_timeout,
                    official=False,
                ),
            },
        )
        job["case_count"] = len(rows)
        release_meta = {**job, **release_meta}
    launch = _BenchmarkRun(
        root=results_root,
        grid=all_trials,
        trials=trials,
        job=job,
        release_meta=release_meta,
        is_release=is_release,
        verbose=verbose,
        output_mode=output_mode,
    )
    options = trial_execution.WorkerOptions(
        agent_type=agent_type,
        llm_provider=llm_provider,
        model=model,
        max_steps=max_steps,
        result_dir=str(results_root),
        session_tag=session_tag,
        release_meta=release_meta,
    )
    run_batch = partial(
        batch_scheduler.run_trials_batch,
        **options,
        continue_on_error=continue_on_error or retry_passes > 0,
        case_timeout=case_timeout,
        max_workers=batch_size,
        heavy_batch_size=heavy_batch_size,
        verbose=verbose,
        endpoint_guard=batch_scheduler.make_endpoint_guard(options),
    )

    completed: set[int] = set()
    scan = launch.scan(mutate=False, resume=resume, completed_indices=completed)
    plan = RunPlan(
        total_trials=len(trials),
        pending_count=scan.pending_count,
        skipped_count=len(completed),
        agent_type=agent_type,
        model=model,
        result_dir=str(results_root),
        pending_labels=[t.label for i, t in enumerate(trials) if i not in completed],
        skipped_labels=[t.label for i, t in enumerate(trials) if i in completed],
        header=plan_header,
        batch_size=batch_size,
        heavy_batch_size=heavy_batch_size,
        case_count=len({trial.case_key for trial in trials}),
        n_trials=n_trials,
    )
    print_run_plan(
        plan, output_mode=output_mode, **({"max_labels": 10_000} if verbose else {})
    )
    if scan.runnable and not confirm_run(yes=yes):
        print("Aborted.")
        return
    try:
        if scan.runnable:
            launch.prepare(plan, check_images=check_images)
            scan = launch.scan(mutate=True, resume=resume)
        if scan.runnable:
            launch.execute(plan, scan, run_batch, retry_passes)
        else:
            launch.refresh(scan.pending_count, status="finished")
    except BaseException as error:
        if launch.progress_started:
            try:
                launch.refresh(
                    launch.scan(mutate=False).pending_count, status="aborted"
                )
            except Exception as progress_error:  # noqa: BLE001 - preserve original error
                error.add_note(f"Could not mark benchmark aborted: {progress_error}")
        raise
    launch.report()


def run_benchmark_from_release(
    release_ref: str,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    *,
    split: SplitName | str = "test",
    batch_size: int = 1,
    heavy_batch_size: int = 1,
    result_dir: str | None = None,
    resume: bool = True,
    session_tag: str | None = None,
    case_timeout: int | None = None,
    continue_on_error: bool = True,
    retry_passes: int = 0,
    check_images: bool = True,
    release: BenchmarkRelease | None = None,
    task_ids: list[str] | None = None,
    yes: bool = False,
    verbose: bool = False,
    output_mode: OutputMode = "human",
) -> None:
    """Run a frozen ``nika-bench`` release split after preflight validation.

    Official release runs default to ``continue_on_error=True`` so a single
    trial failure does not abort the job; pass False (CLI ``--abort-on-error``)
    to stop on the first error.
    """
    resolved = resolve_run_release(release_ref, split, release)
    results_root = resolve_results_root(result_dir)
    proceed, reference = check_release_plan(
        resolved, release_ref, agent_type, task_ids, yes=yes
    )
    if not proceed:
        return
    n_trials = resolved.n_trials
    existing = load_run_record(results_root)
    from nika.remote.config import is_remote_enabled

    # A pinned engine on NIKA Remote deploys labs there, so they need images there.
    lab_host_images = (
        check_images
        and is_remote_enabled()
        and resolved.manifest.get("engine") is not None
    )
    firecracker = firecracker_enabled()
    vm_engine = firecracker and resolved.manifest.get("engine") is not None
    images = list(resolved.images.get("required") or [])
    with ExitStack() as stack:
        pinned_engine = stack.enter_context(
            release_engine(
                resolved.manifest.get("engine"),
                results_root=results_root,
                name=resolved.version,
                split=resolved.split,
                recorded=pinned_run_engine(existing or {}),
                images=images if lab_host_images or vm_engine else None,
            )
        )
        external = (
            pinned_engine is None and resolved.root != releases_dir() / resolved.version
        )
        if external:
            stack.enter_context(
                use_local_engine_release((resolved.version, resolved.root.resolve()))
            )
        description, task_list = verified_release_tasks(resolved)
        if vm_engine:
            # Release the preflight VM before admitting disposable trial VMs.
            stack.close()
        resolved = replace(resolved, case_count=len(task_list.tasks))
        all_trials, planned = plan_release_trials(
            resolved,
            task_list,
            task_ids,
            pinned_engine=pinned_engine,
            images=images,
            firecracker=firecracker,
            check_images=check_images,
            lab_host_images=lab_host_images,
        )

        # Timeout is operational (run config / CLI), not a release pin.
        if case_timeout is None:
            from nika.run_config.schema import BenchmarkSettings

            case_timeout = int(
                BenchmarkSettings.model_fields["case_timeout_sec"].default
            )
        effective_timeout = int(case_timeout)
        official = reference is not None
        if pinned_engine is not None:
            official = (
                reference is not None
                and not description.engine_dirty
                and description.engine_commit
                in approved_engine_commits(resolved, reference)
            )

        proposed = build_job_metadata(
            resolved,
            agent_type=agent_type,
            model=model,
            llm_provider=llm_provider,
            max_steps=max_steps,
            n_trials=n_trials,
            case_timeout_sec=effective_timeout,
            official=official,
            engine=description,
            pinned_engine=pinned_engine,
        )
        job = merge_run_config(existing=existing, proposed=proposed)
        # The offline report may have no access to an external directory.
        # Keep the full catalog out of each worker's payload.
        if external and resolved.scoring.get("aggregation") == "task":
            job["local_task_list"] = task_list.model_dump(mode="json")
        release_meta = {k: v for k, v in job.items() if k != "local_task_list"}
        release_meta[trial_execution.RELEASE_ACCESS_KEY] = resolved.access.model_dump()
        if planned is not None:
            case_count = len({trial.case_key for trial in planned})
            scope = f"{case_count} cases, {len(planned)} trials"
        else:
            scope = f"{resolved.case_count} cases × {n_trials} trials"
        job_path = results_root / RUN_CONFIG_FILENAME
        plan_header = (
            f"Release {resolved.ref} split={resolved.split} "
            f"({scope}, "
            f"official={official}, continue_on_error={continue_on_error}) → {job_path}"
        )

        run_benchmark_trials(
            benchmark_file=None,
            all_trials=all_trials,
            agent_type=agent_type,
            llm_provider=llm_provider,
            model=model,
            max_steps=max_steps,
            n_trials=n_trials,
            batch_size=batch_size,
            heavy_batch_size=heavy_batch_size,
            result_dir=str(results_root),
            resume=resume,
            session_tag=session_tag,
            case_timeout=effective_timeout,
            continue_on_error=continue_on_error,
            retry_passes=retry_passes,
            # Trials pass the release's access policy to the engine's gateway.
            release_meta=release_meta,
            task_ids=task_ids,
            yes=yes,
            verbose=verbose,
            output_mode=output_mode,
            plan_header=plan_header,
            job=job,
            check_images=check_images,
        )
