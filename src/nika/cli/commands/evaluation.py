"""Commands for offline evaluation (metrics, judge, summary)."""

import json
from pathlib import Path

import typer

from nika.agents.config import apply_custom_provider_env
from nika.config import ENV_RESULT_DIR
from nika.run_config.loader import (
    export_run_config_env,
    load_run_config,
    merge_cli,
    set_run_config,
)
from nika.workflows.leaderboard.schema import PRIMARY_METRIC

eval_app = typer.Typer(help="Evaluate a completed agent session.")


@eval_app.command("metrics")
def eval_metrics(
    session_id: str | None = typer.Option(
        None, "--session_id", help="Target session id."
    ),
    result_dir: str | None = typer.Option(
        None,
        "--result_dir",
        help="Results parent directory (default: nika.result_dir in run config).",
    ),
    run_config: str | None = typer.Option(
        None,
        "--run-config",
        help="Path to config/nika.yaml (default: $NIKA_RUN_CONFIG or config/nika.yaml).",
    ),
) -> None:
    """Compute rule-based scores and trace stats on closed session(s); write eval_metrics.json."""
    cfg = merge_cli(load_run_config(run_config), result_dir=result_dir)
    export_run_config_env(run_config)
    set_run_config(cfg)

    from nika.benchmark_engine import EngineUnsupported
    from nika.benchmark_engine.container import EngineContainerError
    from nika.engine_protocol import EngineError
    from nika.workflows.eval.session import run_eval_metrics

    try:
        run_eval_metrics(session_id=session_id, result_dir=result_dir)
    except (EngineUnsupported, EngineContainerError, EngineError) as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    except (FileNotFoundError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc


@eval_app.command("judge")
def eval_judge(
    judge_provider: str | None = typer.Option(
        None,
        "-p",
        "--provider",
        help="LLM provider for the judge (openai, deepseek, custom).",
    ),
    judge_model: str | None = typer.Option(
        None,
        "-m",
        "--model",
        help="Judge model id.",
    ),
    session_id: str | None = typer.Option(
        None, "--session_id", help="Target session id."
    ),
    result_dir: str | None = typer.Option(
        None,
        "--result_dir",
        help="Results parent directory (default: nika.result_dir in run config).",
    ),
    run_config: str | None = typer.Option(
        None,
        "--run-config",
        help="Path to config/nika.yaml (default: $NIKA_RUN_CONFIG or config/nika.yaml).",
    ),
) -> None:
    """Run LLM-as-judge on closed session(s); write llm_judge.json."""
    cfg = merge_cli(
        load_run_config(run_config),
        result_dir=result_dir,
        judge_provider=judge_provider,
        judge_model=judge_model,
    )
    export_run_config_env(run_config)
    set_run_config(cfg)
    apply_custom_provider_env(cfg)

    from nika.agents.config import resolve_judge_model, resolve_judge_provider
    from nika.workflows.eval.session import run_llm_judge

    judge_provider = resolve_judge_provider(judge_provider, config=cfg)
    judge_model = resolve_judge_model(judge_model, config=cfg)

    try:
        run_llm_judge(
            judge_provider, judge_model, session_id=session_id, result_dir=result_dir
        )
    except (FileNotFoundError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc


@eval_app.command("summary")
def eval_summary(
    output: str | None = typer.Option(
        None,
        "-o",
        "--output",
        help="Output CSV path (default: results/0_summary/evaluation_summary.csv).",
    ),
    failure: list[str] | None = typer.Option(
        None,
        "-p",
        "--problem",
        help="Include only sessions with this root-cause / failure id (repeatable).",
    ),
    env: list[str] | None = typer.Option(
        None,
        "-e",
        "--env",
        help="Include only sessions from this scenario / net env (repeatable).",
    ),
    failure_domain: list[str] | None = typer.Option(
        None,
        "-d",
        "--failure-domain",
        help="Include only sessions in this failure domain (repeatable).",
    ),
    session_id: list[str] | None = typer.Option(
        None,
        "--session_id",
        help="Include only these session ids (repeatable).",
    ),
    agent: list[str] | None = typer.Option(
        None,
        "-a",
        "--agent",
        help="Include only sessions run with this agent type (repeatable).",
    ),
    model: list[str] | None = typer.Option(
        None,
        "--model",
        help="Include only sessions run with this model id (repeatable).",
    ),
    result_dir: str | None = typer.Option(
        None,
        "--result_dir",
        envvar=ENV_RESULT_DIR,
        help="Results parent directory (default: results/). Session output goes to {result_dir}/{session_id}.",
    ),
    report: bool = typer.Option(
        True,
        "--report/--no-report",
        help="Print a visual summary to the terminal after writing the CSV.",
    ),
    group_by: list[str] | None = typer.Option(
        None,
        "-g",
        "--group-by",
        help="Report breakdown dimension: domain, env, problem, size (repeatable).",
    ),
    metric: str = typer.Option(
        PRIMARY_METRIC,
        "--metric",
        help="Sort report rows by rca_f1, localization_f1, detection_score, "
        "or the release's primary metric.",
    ),
    top: int = typer.Option(
        15,
        "--top",
        help="Max rows per report breakdown table; 0 shows all.",
    ),
    json_out: str | None = typer.Option(
        None,
        "--json",
        help="Also write the report aggregates to this JSON path.",
    ),
) -> None:
    """Aggregate finished sessions under the results directory into one CSV file."""
    from nika.workflows.eval.report import GROUP_DIMENSIONS, build_summary_report
    from nika.workflows.eval.summary import collect_eval_summary

    dimensions = tuple(group_by) if group_by else GROUP_DIMENSIONS

    try:
        outcome = collect_eval_summary(
            output_path=output,
            failures=failure,
            envs=env,
            failure_domains=failure_domain,
            session_ids=session_id,
            agent_types=agent,
            models=model,
            results_dir=result_dir,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    typer.echo(f"Wrote summary CSV: {outcome.csv_path}")

    if not report and json_out is None:
        return

    try:
        summary_report = build_summary_report(
            outcome.session_dirs,
            result_dir=outcome.results_root,
            metric=metric,
            dimensions=dimensions,
            # A filtered selection is a subset of the run, so the run-wide
            # expected count would understate the scores.
            n_trials_expected=(len(outcome.session_dirs) if outcome.filtered else None),
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    if json_out is not None:
        json_path = Path(json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(summary_report.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        typer.echo(f"Wrote summary report JSON: {json_path}")

    if report:
        from nika.workflows.eval.render import render_summary_report

        render_summary_report(
            summary_report,
            metric=metric,
            top=None if top <= 0 else top,
        )


@eval_app.command("clean")
def eval_clean(
    yes: bool = typer.Option(
        False, "-y", "--yes", help="Skip the confirmation prompt."
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Skip running sessions and remove only finished results.",
    ),
) -> None:
    """Remove finished session results, their runtime records and the summary CSV."""
    from nika.workflows.eval.clean import clean_target, run_eval_clean

    try:
        results_root = clean_target()
        if not yes and not typer.confirm(
            f"Delete finished sessions under {results_root}, their runtime and index records, and the summary CSV?",
            default=False,
        ):
            raise typer.Abort()
        report = run_eval_clean(confirmed_root=results_root, force=force)
    except (ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    typer.echo(
        f"Removed {report.results_entries_removed} result entries under {results_root} "
        f"and {report.session_files_removed} runtime session file(s)."
    )
