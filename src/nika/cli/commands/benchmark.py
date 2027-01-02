"""Benchmark runner: env → fault → agent → close + metrics."""

from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn

import typer
import yaml

from nika.agents.config import activate_run_config
from nika.agents.provider_env import agent_providers
from nika.cli import run_options
from nika.cli.utils import fmt_table, parse_set_options
from nika.config import BENCHMARK_POOL_DIR
from nika.net_env.deploy_options import PROTOCOL_KEYS
from nika.net_env.net_env_pool import resolve_scenario_topo_size
from nika.release.catalog import (
    DEFAULT_RELEASE_VERSION,
    RELEASE_MANIFEST_FILE,
    BenchmarkRelease,
    ReleaseError,
    list_releases,
    load_release,
    load_release_from_dir,
    releases_dir,
)
from nika.release.freeze import freeze_split_release
from nika.run_config.loader import (
    export_run_config_env,
    load_run_config,
    merge_cli,
)
from nika.utils.logger import set_console_events
from nika.utils.warning_capture import install_warning_capture
from nika.workflows.benchmark.run_settings import preflight_release

benchmark_app = typer.Typer(
    help="Run curated benchmark cases (env → fault → agent → close + metrics)."
)


def _exit_release_error(exc: Exception) -> NoReturn:
    typer.secho(str(exc), fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1) from exc


def _deploy_label(entry: dict[str, Any]) -> str:
    size = str(entry.get("topo_size") or "-")
    extra: list[str] = []
    backend = entry.get("backend")
    profile = entry.get("device_profile")
    if backend and profile:
        extra.append(f"{backend}/{profile}")
    elif backend:
        extra.append(str(backend))
    for key in PROTOCOL_KEYS:
        if entry.get(key):
            extra.append("rpki" if key == "rpki" else str(entry[key]))
    if extra:
        return f"{size}; " + "; ".join(extra)
    return size


def _legacy_task_id(row: dict[str, Any]) -> str:
    """Reproduce 0.1.0's case key from its four frozen identity fields."""
    import hashlib
    import json

    from nika.task_identity import sanitize_token

    identity = {
        "scenario": row["scenario"],
        "problem": row["failure"],
        "topo_size": row.get("topo_size") or "",
        "inject": {str(k): str(v) for k, v in (row.get("inject") or {}).items()},
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(encoded).hexdigest()[:8]
    return (
        f"{sanitize_token(row['scenario'])}__{sanitize_token(row['failure'])}__{digest}"
    )


def _bundled_split(config: Path) -> tuple[str, str] | None:
    """Only a split bundled with this checkout may select a release engine."""
    path = config.resolve()
    if (
        path.parent.parent != releases_dir().resolve()
        or not (path.parent / RELEASE_MANIFEST_FILE).is_file()
    ):
        return None
    try:
        release = load_release_from_dir(
            path.parent, expected_version=path.parent.name, split=None, read_tasks=False
        )
    except ReleaseError as exc:
        _exit_release_error(exc)
    for split, meta in release.splits.items():
        if path.name == meta["cases_file"]:
            return release.version, split
    return None


def _load_catalog(
    *,
    config: Path | None,
    release: str | None,
    split: str | None,
    run_config: str | None,
) -> tuple[dict[str, dict[str, Any]], BenchmarkRelease | None]:
    from nika.benchmark_engine import is_engine_server
    from nika.task_identity import index_rows_by_task_id, task_id_for_row
    from nika.workflows.benchmark.run_settings import pinned_release_tasks

    if config is not None and release is not None:
        raise typer.BadParameter("Use either --config or --release, not both.")
    if config is not None and split is None and (pin := _bundled_split(config)):
        release, split = pin
        config = None
    cfg = load_run_config(run_config)
    export_run_config_env(run_config)
    resolved_release = release if release is not None else cfg.benchmark.release
    if config is not None or resolved_release is None:
        if config is None:
            config = BENCHMARK_POOL_DIR
        if split is not None:
            raise typer.BadParameter("--split applies to --release mode only.")
        from nika.release.load_config import load_benchmark_input

        rows = load_benchmark_input(config)
        if not rows:
            raise typer.BadParameter(f"No benchmark cases found in {config}")
        try:
            return index_rows_by_task_id(rows), None
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    try:
        override = split if split is not None else cfg.benchmark.split
        loaded = load_release(resolved_release, split=override or None)
        if loaded.manifest.get("engine") and not is_engine_server():
            ids = [task.task_id for task in pinned_release_tasks(loaded).tasks]
            derive_id = (
                _legacy_task_id if loaded.version == "0.1.0" else task_id_for_row
            )
            indexed = {}
            for row in loaded.cases:
                key = row["task_id"] if "task_id" in row else derive_id(row)
                if not isinstance(key, str) or not key or key in indexed:
                    raise ReleaseError(f"Invalid or duplicate catalog task ID {key!r}")
                indexed[key] = row
            if len(ids) != len(indexed) or set(ids) != indexed.keys():
                raise ReleaseError(
                    f"Engine task IDs for {loaded.ref} {loaded.split} do not match the local catalog."
                )
            return {key: indexed[key] for key in ids}, loaded
        return index_rows_by_task_id(loaded.cases), loaded
    except (ReleaseError, ValueError) as exc:
        _exit_release_error(exc)
    raise AssertionError("unreachable")


@benchmark_app.command("releases")
def benchmark_releases(
    all_releases: bool = typer.Option(
        False,
        "--all",
        help=f"Preflight every release (default: only {DEFAULT_RELEASE_VERSION}).",
    ),
) -> None:
    """List frozen releases and run preflight verification on the latest one."""
    versions = list_releases()
    if not versions:
        typer.echo("No releases found under benchmark/releases/")
        return
    failures = 0
    for version in versions:
        if not all_releases and version != DEFAULT_RELEASE_VERSION:
            typer.echo(f"SKIP {version}: pass --all to preflight")
            continue
        try:
            release = load_release(version, split=None, read_tasks=None)
            case_count = preflight_release(release, check_images=True)
            typer.echo(
                f"OK {release.ref}  cases={case_count}  n_trials={release.n_trials}"
            )
        except ReleaseError as exc:
            failures += 1
            typer.secho(f"FAIL {version}: {exc}", fg=typer.colors.RED, err=True)
    if failures:
        raise typer.Exit(code=1)


def _echo_release_summary(*, as_json: bool) -> None:
    """Print one row per frozen release from its ``RELEASE.yaml`` manifest."""
    summaries: list[dict[str, Any]] = []
    for version in list_releases():
        release = load_release(version, split=None, read_tasks=False)
        data = release.manifest
        summaries.append(
            {
                "ref": release.ref,
                "version": version,
                "default_split": release.split,
                "splits": {
                    name: (spec or {}).get("case_count")
                    for name, spec in data["splits"].items()
                },
                "n_trials": (data.get("defaults") or {}).get("n_trials", 1),
                "status": ["default"] if version == DEFAULT_RELEASE_VERSION else [],
            }
        )
    if as_json:
        import json

        typer.echo(json.dumps(summaries, indent=2))
        return
    if not summaries:
        typer.echo("No releases found under benchmark/releases/")
        return
    table_rows = [
        [
            str(item["version"]),
            str(item["default_split"]),
            " ".join(f"{name}={count}" for name, count in item["splits"].items()),
            str(item["n_trials"]),
            ", ".join(item["status"]) or "-",
        ]
        for item in summaries
    ]
    typer.echo(
        fmt_table(
            ["VERSION", "DEFAULT_SPLIT", "CASES", "N_TRIALS", "STATUS"], table_rows
        )
    )
    typer.echo(
        "\nList task ids with: nika benchmark list --release <VERSION> [--split dev|test]"
    )


CatalogConfig = Annotated[
    Path | None,
    typer.Option(
        "--config",
        help="Benchmark YAML, pool directory or bundled release split. Excludes --release.",
    ),
]
CatalogRelease = Annotated[
    str | None,
    typer.Option(
        "--release",
        "-d",
        help=(
            f"Benchmark release version or ref (e.g. {DEFAULT_RELEASE_VERSION}). "
            "Mutually exclusive with --config."
        ),
    ),
]
CatalogSplit = Annotated[
    str | None,
    typer.Option("--split", help="Release split: dev or test. Release mode only."),
]


@benchmark_app.command("list")
def benchmark_list(
    config: CatalogConfig = None,
    release: CatalogRelease = None,
    split: CatalogSplit = None,
    run_config: run_options.RunConfigPath = None,
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Print catalog entries as JSON.",
    ),
) -> None:
    """List frozen releases, or the task ids of one release split or YAML matrix."""
    from nika.task_identity import task_catalog_entry

    if config is None and release is None:
        if split is not None:
            raise typer.BadParameter("--split requires --release.")
        if run_config is not None:
            load_run_config(run_config)
        try:
            _echo_release_summary(as_json=as_json)
        except ReleaseError as exc:
            _exit_release_error(exc)
        return
    rows, _ = _load_catalog(
        config=config, release=release, split=split, run_config=run_config
    )
    entries = [task_catalog_entry(row, task_id=key) for key, row in rows.items()]
    if as_json:
        import json

        typer.echo(json.dumps(entries, indent=2, default=str))
        return
    table_rows = [
        [
            str(entry["scenario"]),
            str(entry["problem"]),
            _deploy_label(entry),
            str(entry["task_id"]),
        ]
        for entry in entries
    ]
    typer.echo(fmt_table(["SCENARIO", "FAILURE", "DEPLOY", "TASK_ID"], table_rows))


@benchmark_app.command("describe")
def benchmark_describe(
    task_id: str = typer.Argument(
        ..., metavar="TASK_ID", help="Task id or trial dirname ({task_id}__tNN)."
    ),
    config: CatalogConfig = None,
    release: CatalogRelease = None,
    split: CatalogSplit = None,
    run_config: run_options.RunConfigPath = None,
    oracle: bool = typer.Option(
        False,
        "--oracle",
        help="Also print the task's reference diagnosis path (the oracle playbook).",
    ),
) -> None:
    """Print the decomposed fields for one task id."""
    from nika.task_identity import (
        describe_task_payload,
        parse_task_selector,
    )

    rows, loaded = _load_catalog(
        config=config, release=release, split=split, run_config=run_config
    )
    try:
        key, _ = parse_task_selector(task_id)
        if key not in rows:
            raise ValueError(f"Unknown task id {task_id!r}")
        row = rows[key]
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    payload = describe_task_payload(row, task_id=key)
    if oracle:
        from nika.benchmark_engine import is_engine_server
        from nika.benchmark_engine.container import (
            EngineContainerError,
            describe_release_task,
        )

        try:
            if (
                loaded
                and not is_engine_server()
                and (pin := loaded.manifest.get("engine"))
            ):
                typer.echo(
                    describe_release_task(pin, loaded.version, loaded.split, key)
                )
                return

            from nika.agents.oracle.plan import describe_plans, row_plans
            from nika.telemetry import PINGMESH

            payload["oracle"] = describe_plans(
                row_plans(row), pingmesh=PINGMESH in (row.get("telemetry") or ())
            )
        except EngineContainerError:
            if loaded is None:
                raise
            # Older pinned engines may have no offline oracle command.
            payload["oracle"] = f"unavailable offline for release {loaded.version}"
        except Exception as exc:  # noqa: BLE001 - some plans need a running lab
            payload["oracle"] = (
                f"unavailable offline ({type(exc).__name__}: {exc}); run "
                "`nika agent run --agent oracle` on a live session instead."
            )
    typer.echo(yaml.dump(payload, sort_keys=False, allow_unicode=True).rstrip())


@benchmark_app.command("run")
def benchmark_run(
    scenario: str | None = typer.Argument(
        default=None,
        metavar="SCENARIO",
        help="Scenario id for a single case (omit for --release / --config batch mode).",
    ),
    config: CatalogConfig = None,
    release: str | None = typer.Option(
        None,
        "--release",
        "-d",
        help=(
            f"Benchmark release version or ref (e.g. {DEFAULT_RELEASE_VERSION}, "
            f"nika@{DEFAULT_RELEASE_VERSION}, nika-bench@{DEFAULT_RELEASE_VERSION}). "
            "Uses RELEASE.yaml default_split_for_release unless --split is set. "
            "Mutually exclusive with --config."
        ),
    ),
    split: str | None = typer.Option(
        None,
        "--split",
        help=(
            "Release split: dev or test. Overrides config/nika.yaml benchmark.split "
            "and RELEASE.yaml default_split_for_release. Release mode only."
        ),
    ),
    task_ids: list[str] | None = typer.Option(
        None,
        "--task-id",
        help=(
            "Batch mode: run only these task ids. Repeatable. "
            "Accepts a case task_id or a trial dirname ({task_id}__tNN)."
        ),
    ),
    skip_licensed: bool = typer.Option(
        False,
        "--skip-licensed",
        help=(
            "Ad hoc batches only: leave out rows that need licensed vendor images "
            "(IOS XR, RouterOS device profiles; iosxr_simple_bgp, "
            "routeros_simple_bgp)."
        ),
    ),
    device_profiles: list[str] | None = typer.Option(
        None,
        "--device-profile",
        help=(
            "Ad hoc batches only: keep rows matching any listed router platform (frr, "
            "nokia_srlinux, sonic, iosxr, routeros). Repeat for more platforms. "
            "Rows without device_profile use the backend or environment default "
            "(nokia_srlinux for Containerlab), falling back to frr."
        ),
    ),
    failure: str | None = typer.Option(
        None,
        "--problem",
        help="Failure id for a single case (required with SCENARIO).",
    ),
    size: str | None = typer.Option(
        None,
        "-s",
        "--size",
        help="Topology size s, m, or l (required only for scalable scenarios).",
    ),
    sets: list[str] | None = typer.Option(
        None,
        "--set",
        help="Inject parameters as key=value (required in single-case mode).",
    ),
    agent_type: str | None = typer.Option(
        None,
        "-a",
        "--agent",
        help="Agent implementation (default: agent.type in run config).",
    ),
    llm_provider: run_options.Provider = None,
    model: run_options.Model = None,
    max_steps: run_options.MaxSteps = None,
    reasoning_effort: run_options.ReasoningEffort = None,
    access_role: run_options.AccessRole = None,
    base_url: run_options.BaseUrl = None,
    run_config: run_options.RunConfigPath = None,
    batch_size: int | None = typer.Option(
        None,
        "--batch-size",
        help=(
            "Batch mode: max concurrent light cases/trials (sliding window; a "
            "finished slot is filled by the next pending trial). "
            "Default: benchmark.batch_size in run config."
        ),
    ),
    heavy_batch_size: int | None = typer.Option(
        None,
        "--heavy-batch-size",
        help=(
            "Batch mode: max concurrent heavy trials (Containerlab, "
            "k8s/llmd/XRd/RouterOS, topo_size l). Heavy and light trials never overlap; "
            "1 runs each heavy trial alone. "
            "Default: benchmark.heavy_batch_size in run config (1)."
        ),
    ),
    result_dir: str | None = typer.Option(
        None,
        "--result_dir",
        help=(
            "Results parent directory (default: nika.result_dir in run config). "
            "Release/batch run: this directory is one run "
            "({result_dir}/run.json + trials/). "
            "Single-case CLI: session output goes to {result_dir}/{session_id}."
        ),
    ),
    session_tag: str | None = typer.Option(
        None,
        "--session-tag",
        help="Optional tag embedded in each session id (YYYYMMDD-HHMMSS-tag-{hex}).",
    ),
    resume: bool | None = typer.Option(
        None,
        "--resume/--no-resume",
        help=(
            "Batch mode: scan all rows, skip completed cases/trials, "
            "run the rest (default from run config). Use --no-resume to re-run every case."
        ),
    ),
    case_timeout: int | None = typer.Option(
        None,
        "--case-timeout",
        help=(
            "Batch mode: hard per-case watchdog in seconds. "
            "Defaults from run config when omitted."
        ),
    ),
    continue_on_error: bool | None = typer.Option(
        None,
        "--continue-on-error/--abort-on-error",
        help=(
            "Batch mode: keep running past failed cases and summarize them "
            "at the end. Official --release runs default to continuing; "
            "ad-hoc --config defaults come from run config. "
            "Use --abort-on-error to stop on the first failure."
        ),
    ),
    retry_passes: int | None = typer.Option(
        None,
        "--retry-passes",
        help=(
            "Batch mode: after the first pass, automatically re-scan and "
            "retry failed/incomplete cases up to this many extra passes."
        ),
    ),
    yes: bool = typer.Option(
        False,
        "-y",
        "--yes",
        help="Skip the pre-run confirmation prompt (also skipped when stdin is not a TTY).",
    ),
    verbose: bool = typer.Option(
        False,
        "-v",
        "--verbose",
        help="Print per-trial operational lines (skip/clean/running/benchmark_done).",
    ),
    output_mode: Literal["human", "agent"] = typer.Option(
        "human",
        "--output-mode",
        help=(
            "Console output style: 'human' opens the Live dashboard on a TTY; "
            "'agent' prints plain key logs (start/phase/done) with no alt-screen UI."
        ),
        case_sensitive=False,
    ),
) -> None:
    """Run a frozen release, an ad-hoc YAML batch, or a single case.

    With no explicit mode or configured release, batch mode runs the generated
    benchmark candidate catalog.
    """
    from nika.incident import is_healthy_case
    from nika.task import validate_inject_params
    from nika.workflows.benchmark.run import (
        resolve_benchmark_options,
        run_benchmark_from_release,
        run_benchmark_trials,
    )
    from nika.workflows.benchmark.trial_execution import run_single_case

    # Capture warnings into a post-run panel (also quiet noisy loggers).
    install_warning_capture()

    run_options.validate_reasoning_effort(reasoning_effort)

    if config is not None and scenario is None and release is None and split is None:
        if pin := _bundled_split(config):
            release, split = pin
            config = None

    base_cfg = load_run_config(run_config)
    export_run_config_env(run_config)
    cfg = merge_cli(
        base_cfg,
        provider_lookup=agent_providers,
        agent_type=agent_type,
        llm_provider=llm_provider,
        model=model,
        max_steps=max_steps,
        reasoning_effort=reasoning_effort,
        access_role=access_role,
        base_url=base_url,
        result_dir=result_dir,
        batch_size=batch_size,
        heavy_batch_size=heavy_batch_size,
        case_timeout_sec=case_timeout,
        continue_on_error=continue_on_error,
        retry_passes=retry_passes,
        resume=resume,
        session_tag=session_tag,
        release=release,
        split=split,
    )
    activate_run_config(cfg)
    try:
        options = resolve_benchmark_options(cfg, provider=llm_provider, model=model)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    bench = cfg.benchmark
    # Prefer CLI --release; else YAML benchmark.release
    resolved_release = release if release is not None else bench.release

    if scenario is not None and (config is not None or release is not None):
        raise typer.BadParameter(
            "Use either SCENARIO (single-case), --config (ad-hoc YAML), or "
            "--release (frozen suite), not a combination."
        )
    if config is not None and release is not None:
        raise typer.BadParameter("Use either --config or --release, not both.")

    if (skip_licensed or device_profiles) and (
        scenario is not None or (config is None and resolved_release is not None)
    ):
        raise typer.BadParameter(
            "--skip-licensed and --device-profile apply only to ad hoc batches."
        )

    if scenario is not None:
        for flag, invalid in (
            ("--batch-size", batch_size not in (None, 1)),
            ("--heavy-batch-size", heavy_batch_size not in (None, 1)),
            ("--case-timeout", case_timeout),
            ("--continue-on-error", continue_on_error),
            ("--retry-passes", retry_passes),
            ("--task-id", task_ids),
        ):
            if invalid:
                raise typer.BadParameter(
                    f"{flag} applies to batch mode only; omit it for a single case."
                )
        if not failure:
            raise typer.BadParameter("--problem is required when SCENARIO is given.")
        try:
            resolve_scenario_topo_size(scenario, size)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        topo = size or ""
        inject_params = parse_set_options(sets)
        if not inject_params and not is_healthy_case(failure):
            raise typer.BadParameter(
                "Single-case mode requires complete inject parameters via --set key=value. "
                "Use --release for a frozen suite, or --config for ad-hoc YAML."
            )
        try:
            validate_inject_params(failure, scenario, inject_params)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        run_single_case(
            row={
                "failure": failure,
                "scenario": scenario,
                "topo_size": topo,
                "inject": inject_params,
            },
            agent_type=options["agent_type"],
            llm_provider=options["llm_provider"],
            model=options["model"],
            max_steps=options["max_steps"],
            result_dir=options["result_dir"],
            session_tag=options["session_tag"],
        )
        return

    if failure is not None:
        raise typer.BadParameter(
            "--problem without SCENARIO is invalid; pass SCENARIO or use "
            "--release / --config batch mode."
        )

    # Batch trials report through the progress panel and per-trial nika.jsonl.
    set_console_events(False)

    if config is not None or resolved_release is None:
        if config is None:
            config = BENCHMARK_POOL_DIR
        if split is not None:
            raise typer.BadParameter("--split applies to --release mode only.")
        try:
            run_benchmark_trials(
                benchmark_file=str(config),
                **options,
                task_ids=task_ids,
                yes=yes,
                verbose=verbose,
                output_mode=output_mode,
                skip_licensed=skip_licensed,
                device_profiles=device_profiles,
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        return

    # Release path: continue past trial failures unless --abort-on-error.
    options["continue_on_error"] = (
        continue_on_error if continue_on_error is not None else True
    )
    from nika.utils.errors import NikaEngineError

    try:
        loaded = load_release(
            resolved_release, split=bench.split or None, read_tasks=False
        )
        run_benchmark_from_release(
            release_ref=resolved_release,
            split=loaded.split,
            release=loaded,
            **options,
            task_ids=task_ids,
            yes=yes,
            verbose=verbose,
            output_mode=output_mode,
        )
    except (ReleaseError, ValueError, NikaEngineError) as exc:
        _exit_release_error(exc)


@benchmark_app.command("generate")
def benchmark_generate(
    output: Path | None = typer.Option(
        None,
        "--output",
        help="Pool directory (default: benchmark/working/pool).",
    ),
    validated_only: bool = typer.Option(
        False,
        "--validated-only",
        help="Keep IOS XR, RouterOS and SONiC cases only for cells that "
        "`nika benchmark validate-profiles` recorded as validated.",
    ),
) -> None:
    """Generate the executable candidate pool under ``benchmark/working/pool``."""
    from nika.workflows.benchmark.generate import generate_candidate_catalog

    try:
        catalog_dir, report = generate_candidate_catalog(
            out_path=output, validated_only=validated_only
        )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        _exit_release_error(exc)
    typer.echo(
        f"Generated {report['summary']['candidate_files']} candidate files "
        f"({report['summary']['concrete_inject_options']} inject options) → {catalog_dir}"
    )


@benchmark_app.command("validate-profiles")
def benchmark_validate_profiles(
    environment: str | None = typer.Option(
        None, "--environment", help="Only this environment (scenario, or isp)."
    ),
    device_profile: str | None = typer.Option(
        None,
        "--device-profile",
        help="Only this router platform (iosxr, routeros, sonic).",
    ),
    failure: str | None = typer.Option(None, "--failure", help="Only this failure."),
    native_only: bool = typer.Option(
        False,
        "--native-only",
        help="Only cells whose representative case targets a native router.",
    ),
    limit: int | None = typer.Option(None, "--limit", help="Run at most N cells."),
    rerun: bool = typer.Option(False, "--rerun", help="Repeat recorded cells."),
    list_only: bool = typer.Option(
        False, "--list", help="List cells and their last result without running."
    ),
) -> None:
    """Run one case per IOS XR, RouterOS or SONiC cell end to end and record it.

    Writes ``benchmark/working/validation/device_profiles.yaml``. Heavy: cells
    run one at a time under ``/tmp/nika-heavy-lab.lock``; run on demand or
    nightly. Recorded cells are skipped, so a rerun resumes.
    """
    from nika.workflows.benchmark.profile_validation import (
        declared_cells,
        load_results,
        prune_results,
        validate_cells,
    )

    declared = declared_cells()
    if not list_only:
        for key in prune_results(declared):
            typer.echo(f"drop {key}: no longer declared by the pool")
    cells = [
        cell
        for cell in declared
        if (environment is None or cell.environment == environment)
        and (device_profile is None or cell.device_profile == device_profile)
        and (failure is None or cell.failure == failure)
        and (cell.native_target or not native_only)
    ]
    if list_only:
        from nika.task_identity import task_id_for_row

        results = load_results()
        for cell in cells:
            record = results.get(cell.key, {})
            status = (
                record.get("status", "-")
                if record.get("task_id") == task_id_for_row(cell.row)
                else "-"
            )
            target = "native" if cell.native_target else "frr/linux"
            typer.echo(f"{cell.key}\t{target}\t{status}")
        return
    validate_cells(cells, rerun=rerun, limit=limit, echo=typer.echo)


@benchmark_app.command("select")
def benchmark_select(
    pool: Path | None = typer.Option(
        None,
        "--pool",
        help="Candidate pool directory (default: benchmark/working/pool).",
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        help="Selected cases path (default: benchmark/working/cases.yaml).",
    ),
    seed: int = typer.Option(42, "--seed", help="Selection random seed."),
    skip_audit: bool = typer.Option(
        False,
        "--skip-audit",
        help="Skip pool audit gate (not recommended).",
    ),
) -> None:
    """Select a compact subset from the audited candidate pool."""
    from nika.workflows.benchmark.select_catalog import write_selected_catalog

    try:
        coverage = write_selected_catalog(
            pool=pool,
            output=output,
            seed=seed,
            skip_audit=skip_audit,
        )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        _exit_release_error(exc)
    summary = coverage["summary"]
    typer.echo("selected benchmark")
    for key, value in summary.items():
        typer.echo(f"  {key}: {value}")
    typer.echo(f"Wrote {coverage['output']}")


@benchmark_app.command("freeze")
def benchmark_freeze(
    version: str = typer.Option(..., "--version", help="Immutable release version."),
    source: Path = typer.Option(
        ...,
        "--source",
        help="Validated directory containing dev.yaml and test.yaml.",
    ),
    engine_tag: Annotated[
        str | None,
        typer.Option("--engine-tag", help="Pin the engine Git tag or commit."),
    ] = None,
    engine_image: Annotated[
        str | None,
        typer.Option("--engine-image", help="Pin the engine container image."),
    ] = None,
    admission: Path | None = typer.Option(
        None,
        "--admission",
        help="Admission receipt to check. Defaults to admission.json in --source.",
    ),
) -> None:
    """Freeze a validated Dev/Test candidate as a benchmark release."""
    try:
        engine = {
            key: value
            for key, value in (("tag", engine_tag), ("image", engine_image))
            if value is not None
        }
        release = freeze_split_release(
            version=version,
            source_dir=source,
            admission_path=admission,
            engine=engine or None,
        )
        preflight_release(release, check_images=False)
    except (ValueError, OSError, yaml.YAMLError) as exc:
        _exit_release_error(exc)
    typer.echo(f"Frozen {release.ref} under {release.root}")


@benchmark_app.command("migrate")
def benchmark_migrate(
    input_path: Path = typer.Option(..., "--input", help="Benchmark YAML to read."),
    output_path: Path = typer.Option(
        ..., "--output", help="Destination YAML with materialized root_causes."
    ),
    report_path: Path = typer.Option(
        ..., "--report", help="YAML report of unresolved cases."
    ),
    allow_unresolved: bool = typer.Option(
        False,
        "--allow-unresolved",
        help="Write output even when some cases cannot be mapped.",
    ),
) -> None:
    """Materialize structured root-cause ground truth for every case."""
    from nika.workflows.benchmark.migrate import migrate_benchmark_yaml

    try:
        report = migrate_benchmark_yaml(
            input_path=input_path,
            output_path=output_path,
            report_path=report_path,
            allow_unresolved=allow_unresolved,
        )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        _exit_release_error(exc)
    typer.echo(
        f"Migrated {report['resolved']}/{report['case_count']} cases to {output_path}. "
        f"Unresolved: {report['unresolved_count']} (see {report_path})."
    )
