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
from nika.release.candidate_context import row_to_case
from nika.task_identity import describe_task_payload
from nika.workflows.benchmark.task_label import format_task_label
from nika.workflows.case import DEPLOY_KEYS, discover_case_failures, load_example_cases

case_app = typer.Typer(
    help="Browse example cases and start manual troubleshooting labs."
)


type _CaseRow = dict[str, Any]


def _deployment(row: _CaseRow) -> str:
    return (
        " / ".join(
            f"{key}={row[key]}" for key in DEPLOY_KEYS if row.get(key) not in (None, "")
        )
        or "Scenario defaults"
    )


def _task_label(row: _CaseRow) -> str:
    return format_task_label(
        row["scenario"],
        row["failure"],
        row.get("topo_size") if scenario_requires_topo_size(row["scenario"]) else None,
    )


def _preview(row: _CaseRow) -> str:
    return (
        f"Environment: {row['scenario']}\n"
        f"Deployment:  {_deployment(row)}\n"
        f"Failure:     {row['failure']}\n"
        f"Injection:   {', '.join(f'{k}={v}' for k, v in row['inject'].items())}\n"
        f"Task ID:     {row['task_id']}\n"
        f"Task label:  {_task_label(row)}\n"
        f"Source:      {row.get('case_source', 'catalog')}\n"
        "Status:      experimental (E2E verification is not recorded)"
    )


def _start(row: _CaseRow, result_dir: str | None) -> None:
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


class _CaseMenu:
    """Keep catalog order and defer compatibility and preset discovery until needed."""

    def __init__(
        self, rows: list[_CaseRow] | None, env: str | None, failure: str | None
    ):
        self.rows = rows
        self.failure = failure
        self.failures: dict[str, set[str]] = {}
        if rows is not None:
            for row in rows:
                self.failures.setdefault(row["scenario"], set()).add(row["failure"])
            self.scenarios = sorted(self.failures)
        elif env is None and failure is None:
            self.scenarios = sorted(set(list_all_net_envs()))
        else:
            self.failures = discover_case_failures(env=env, failure=failure)
            self.scenarios = sorted(self.failures)
        if not self.scenarios:
            raise ValueError("No matching single-fault presets in this catalog.")
        self.pair: tuple[str, str] | None = None
        self.presets: list[_CaseRow] = []

    def _failure_choices(self, scenario: str) -> list[tuple[str, str]]:
        from nika.failures.registry import get_failure_class

        if scenario not in self.failures:
            self.failures[scenario] = discover_case_failures(
                env=scenario, failure=self.failure
            ).get(scenario, set())
        choices = []
        for failure_id in sorted(self.failures[scenario]):
            cls = get_failure_class(failure_id)
            description = " ".join(str(getattr(cls, "description", "") or "").split())
            choices.append(
                (failure_id, f"{failure_id}  [experimental] {description[:120]}")
            )
        return choices

    def _load(self, scenario: str, failure: str) -> None:
        if self.pair == (scenario, failure):
            return
        if self.rows is None:
            with Console(stderr=True).status("Loading injection presets..."):
                self.presets = load_example_cases(env=scenario, failure=failure)
        else:
            self.presets = [
                row
                for row in self.rows
                if row["scenario"] == scenario and row["failure"] == failure
            ]
        self.pair = scenario, failure

    def choices(self, path: list[str]) -> tuple[str, list[tuple[str, str]]]:
        if not path:
            return "Choose an environment", [(name, name) for name in self.scenarios]
        if len(path) == 1:
            return "Choose a failure", self._failure_choices(path[0])
        self._load(path[0], path[1])
        if len(path) == 2:
            # Catalog order puts smaller topologies first.
            profiles = dict.fromkeys(_deployment(row) for row in self.presets)
            return "Choose a deployment", [
                (
                    profile,
                    profile + "  [experimental]" + ("  (default)" if i == 0 else ""),
                )
                for i, profile in enumerate(profiles)
            ]
        return "Choose an injection preset", [
            (
                row["task_id"],
                ", ".join(f"{k}={v}" for k, v in row["inject"].items())
                + "  [experimental]",
            )
            for row in self.presets
            if _deployment(row) == path[2]
        ]


def _browse(
    rows: list[_CaseRow] | None,
    output: Path | None,
    *,
    env: str | None = None,
    failure: str | None = None,
) -> tuple[_CaseRow, str] | None:
    from nika.cli.prompts import choose

    menu = _CaseMenu(rows, env, failure)
    selections: list[str] = []
    step, direction = 0, 1
    while step >= 0:
        path = selections[:step]
        context = " > ".join(value for value in path[:3] if value)
        if step == 4:
            row = next(
                row
                for row in menu.presets
                if _deployment(row) == path[2] and row["task_id"] == path[3]
            )
            action = choose(
                f"{context}\n{_preview(row)}\n\nChoose an action",
                [("export", f"Export case YAML to {output}")]
                if output
                else [
                    ("start", "Start lab and inject failure"),
                    ("export", "Export case YAML"),
                    ("commands", "Show reproduction command"),
                ],
            )
            if action is not None:
                return row, action
            direction = -1
        else:
            title, choices = menu.choices(path)
            default = selections[step] if step < len(selections) else None
            if not choices:
                typer.echo(f"No valid presets for {'/'.join(path)}.")
                direction = -1
            elif len(choices) == 1:
                # Moving back skips the same singleton menus as moving forward.
                if choices[0][0] != default:
                    selections[step:] = [choices[0][0]]
            else:
                value = choose(
                    f"{context}\n{title}" if context else title,
                    choices,
                    default=default,
                )
                direction = -1 if value is None else 1
                if value is not None and value != default:
                    selections[step:] = [value]
        step += direction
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
        rows = []
        if not lazy:
            with (
                Console(stderr=True).status("Loading example cases...")
                if interactive
                else nullcontext()
            ):
                rows = load_example_cases(
                    catalog, env=env, failure=failure, task_id=task_id
                )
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
                            "task_label": _task_label(row),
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
            selected = _browse(None if lazy else rows, output, env=env, failure=failure)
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
            data = yaml.safe_dump({"cases": [row_to_case(row)]}, sort_keys=False)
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
        row = load_example_cases(catalog, task_id=task_id)[0]
        typer.echo(_preview(row))
        _start(row, result_dir)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as exc:
        raise typer.BadParameter(str(exc)) from exc
