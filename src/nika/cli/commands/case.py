"""Interactive discovery and manual experiments from existing case catalogs."""

import json
import shlex
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import typer
import yaml
from rich.console import Console

from nika.net_env.net_env_pool import list_all_net_envs, scenario_requires_topo_size
from nika.workflows.case import DEPLOY_KEYS, discover_case_failures, index_example_cases
from nika.workflows.benchmark.load_config import normalize_benchmark_row
from nika.workflows.benchmark.task_label import format_task_label
from nika.workflows.benchmark.trials import describe_task_payload

case_app = typer.Typer(
    help="Browse example cases and start manual troubleshooting labs."
)


def _deployment(row: dict[str, Any]) -> str:
    return (
        " / ".join(
            f"{key}={row[key]}" for key in DEPLOY_KEYS if row.get(key) not in (None, "")
        )
        or "Scenario defaults"
    )


def _preview(row: dict[str, Any]) -> str:
    label = format_task_label(
        row["scenario"],
        row["problem"],
        row.get("topo_size") if scenario_requires_topo_size(row["scenario"]) else None,
    )
    return (
        f"Environment: {row['scenario']}\n"
        f"Deployment:  {_deployment(row)}\n"
        f"Failure:     {row['problem']}\n"
        f"Injection:   {', '.join(f'{k}={v}' for k, v in row['inject'].items())}\n"
        f"Task ID:     {row['task_id']}\n"
        f"Task label:  {label}\n"
        f"Source:      {row.get('case_source', 'catalog')}\n"
        "Status:      experimental (E2E verification is not recorded)"
    )


def _start(row: dict[str, Any], result_dir: str | None) -> None:
    from nika.workflows.case import start_example_case

    session_id = start_example_case(row, result_dir=result_dir)
    typer.echo(f"session_id={session_id}")
    typer.echo("The lab is running with the selected failure. No agent was started.")
    typer.echo(shlex.join(["nika", "agent", "run", "--session_id", session_id]))
    host = row["inject"].get("host_name")
    if host:
        typer.echo(
            shlex.join(
                [
                    "nika",
                    "exec",
                    "--session_id",
                    session_id,
                    host,
                    "ip link show",
                ]
            )
        )
    typer.echo(shlex.join(["nika", "session", "close", "--session_id", session_id]))


def _load_rows(
    catalog: Path | None = None,
    *,
    env: str | None = None,
    failure: str | None = None,
    task_id: str | None = None,
) -> list[dict[str, Any]]:
    indexed = index_example_cases(catalog, env=env, failure=failure, task_id=task_id)
    for identifier, row in indexed.items():
        row["task_id"] = identifier
    return list(indexed.values())


def _browse(
    rows: list[dict[str, Any]] | None,
    output: Path | None,
    *,
    env: str | None = None,
    failure: str | None = None,
) -> tuple[dict[str, Any], str] | None:
    from nika.cli.prompts import choose
    from nika.problems.registry import get_problem_class

    if rows is None and env is None and failure is None:
        # Defer compatibility checks until the operator picks an environment.
        menu = dict.fromkeys(list_all_net_envs())
    elif rows is None:
        menu = discover_case_failures(env=env, failure=failure)
    else:
        menu = {}
        for row in rows:
            menu.setdefault(row["scenario"], set()).add(row["problem"])
    if not menu:
        raise ValueError("No matching single-fault presets in this catalog.")

    selections: list[str | None] = [None] * 5
    loaded_pair = None
    presets = []
    step = 0
    direction = 1
    while 0 <= step < 5:
        if step == 2:
            pair = tuple(selections[:2])
            if pair != loaded_pair:
                if rows is None:
                    with Console(stderr=True).status("Loading injection presets..."):
                        presets = _load_rows(env=pair[0], failure=pair[1])
                else:
                    presets = [r for r in rows if (r["scenario"], r["problem"]) == pair]
                loaded_pair = pair
            if not presets:
                typer.echo(f"No valid presets for {pair[0]}/{pair[1]}.")
                direction = -1
                step -= 1
                continue
        candidates = presets
        if step > 2:
            candidates = [
                row for row in candidates if _deployment(row) == selections[2]
            ]
        if step > 3:
            candidates = [row for row in candidates if row["task_id"] == selections[3]]

        context = " > ".join(value for value in selections[: min(step, 3)] if value)
        if step == 0:
            choices = [(name, name) for name in sorted(menu)]
            title = "Choose an environment"
        elif step == 1:
            choices = []
            scenario = selections[0]
            if menu[scenario] is None:
                menu[scenario] = discover_case_failures(
                    env=scenario, failure=failure
                ).get(scenario, set())
            if not menu[scenario]:
                typer.echo(f"No valid presets for {scenario}.")
                direction = -1
                step -= 1
                continue
            for problem in sorted(menu[scenario]):
                cls = get_problem_class(problem, scenario)
                description = " ".join(
                    str(getattr(cls, "description", "") or "").split()
                )
                choices.append(
                    (problem, f"{problem}  [experimental] {description[:120]}")
                )
            title = "Choose a failure"
        elif step == 2:
            # Catalog order puts smaller topologies first. Keep full profiles intact.
            profiles = list(dict.fromkeys(_deployment(row) for row in candidates))
            choices = [
                (
                    profile,
                    profile + "  [experimental]" + ("  (default)" if i == 0 else ""),
                )
                for i, profile in enumerate(profiles)
            ]
            title = "Choose a deployment"
        elif step == 3:
            choices = [
                (
                    row["task_id"],
                    ", ".join(f"{k}={v}" for k, v in row["inject"].items())
                    + "  [experimental]",
                )
                for row in candidates
            ]
            title = "Choose an injection preset"
        else:
            title = _preview(candidates[0]) + "\n\nChoose an action"
            choices = (
                [("export", f"Export case YAML to {output}")]
                if output
                else [
                    ("start", "Start lab and inject failure"),
                    ("export", "Export case YAML"),
                    ("commands", "Show reproduction command"),
                ]
            )

        # Skip unnecessary questions, but keep Back usable across skipped steps.
        if len(choices) == 1 and step < 4:
            value = choices[0][0]
            if selections[step] != value:
                selections[step + 1 :] = [None] * (4 - step)
            selections[step] = value
            step += direction
            continue
        value = choose(
            f"{context}\n{title}" if context else title,
            choices,
            default=selections[step],
        )
        if value is None:
            direction = -1
            step -= 1
            continue
        if selections[step] != value:
            selections[step + 1 :] = [None] * (4 - step)
        selections[step] = value
        direction = 1
        if step == 4:
            return candidates[0], value
        step += 1
    return None


@case_app.command("browse")
def case_browse(
    env: str | None = typer.Option(None, "--env", help="Preselect an environment."),
    failure: str | None = typer.Option(None, "--failure", help="Preselect a failure."),
    catalog: Path | None = typer.Option(
        None,
        "--catalog",
        help="Restrict discovery to this pool or YAML. Default: working pool plus compatible registered cases.",
    ),
    task_id: str | None = typer.Option(
        None, "--task-id", help="Select a complete preset by task ID."
    ),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Export the selected case to a new YAML file."
    ),
    as_json: bool = typer.Option(
        False, "--json", help="List matching presets as JSON without prompting."
    ),
    result_dir: str | None = typer.Option(
        None, "--result-dir", help="Results parent directory when starting a lab."
    ),
) -> None:
    """Search environments, failures, deployment profiles, and injection presets."""
    try:
        if as_json and output is not None:
            raise ValueError("Use either --json or --output.")
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
        lazy = interactive and not as_json and catalog is None and task_id is None
        rows = None
        if not lazy:
            with (
                Console(stderr=True).status("Loading example cases...")
                if interactive
                else nullcontext()
            ):
                rows = _load_rows(catalog, env=env, failure=failure, task_id=task_id)
            if not rows:
                raise ValueError("No matching single-fault presets in this catalog.")
        if as_json:
            typer.echo(
                json.dumps(
                    [
                        {
                            "e2e_verification": "not_recorded",
                            "experimental": row["experimental"],
                            "case_source": row["case_source"],
                            "task_label": format_task_label(
                                row["scenario"],
                                row["problem"],
                                row.get("topo_size")
                                if scenario_requires_topo_size(row["scenario"])
                                else None,
                            ),
                            **describe_task_payload(row, task_id=row["task_id"]),
                        }
                        for row in rows
                    ],
                    indent=2,
                )
            )
            return
        if not interactive:
            if len(rows) != 1:
                raise ValueError(
                    "Interactive browsing requires a terminal. Use --json to list presets, then --task-id to select one."
                )
            row = rows[0]
            action = "export" if output else "commands"
        else:
            selected = _browse(rows, output, env=env, failure=failure)
            if selected is None:
                typer.echo("Cancelled.")
                return
            row, action = selected
        typer.echo(_preview(row))
        if action == "start":
            _start(row, result_dir)
        elif action == "export":
            path = output or Path(
                typer.prompt("Output YAML path", default=f"{row['task_id']}.yaml")
            )
            data = yaml.safe_dump(
                {"cases": [normalize_benchmark_row(row)]}, sort_keys=False
            )
            # Serialize before creating the file; preserve existing user files.
            with path.open("x", encoding="utf-8") as destination:
                destination.write(data)
            typer.echo(f"Saved {path}")
            typer.echo(shlex.join(["nika", "benchmark", "run", "--config", str(path)]))
        else:
            typer.echo(
                shlex.join(
                    [
                        "nika",
                        "case",
                        "run",
                        row["task_id"],
                        *(["--catalog", str(catalog)] if catalog else []),
                    ]
                )
            )
    except KeyboardInterrupt:
        typer.echo("Cancelled.")
        raise typer.Exit(130) from None
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as exc:
        raise typer.BadParameter(str(exc)) from exc


@case_app.command("run")
def case_run(
    task_id: str = typer.Argument(..., help="Task ID from `nika case browse`."),
    catalog: Path | None = typer.Option(
        None,
        "--catalog",
        help="Restrict lookup to a pool or YAML. Default: full registered case matrix.",
    ),
    result_dir: str | None = typer.Option(
        None, "--result-dir", help="Results parent directory."
    ),
) -> None:
    """Start an isolated lab and inject one catalog preset, without running an agent."""
    try:
        row = _load_rows(catalog, task_id=task_id)[0]
        typer.echo(_preview(row))
        _start(row, result_dir)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as exc:
        raise typer.BadParameter(str(exc)) from exc
