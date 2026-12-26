"""Commands for fault injection."""

import json

import typer

from nika.cli.utils import parse_set_options, require_running_session_id
from nika.utils.session_artifacts import FAILURE_NAME_KEY

failure_app = typer.Typer(help="Inject faults into the running lab.")


@failure_app.command("list")
def failure_list() -> None:
    """Print injectable failure ids."""
    from nika.failures.registry import failure_names

    for name in sorted(failure_names()):
        typer.echo(name)


@failure_app.command("inject")
def failure_inject(
    failures: list[str] = typer.Argument(
        ...,
        metavar="FAILURE",
        help="One or more failure ids (see `nika failure list`).",
    ),
    session_id: str | None = typer.Option(
        None, "--session_id", help="Target session id."
    ),
    sets: list[str] | None = typer.Option(
        None,
        "--set",
        help=(
            "Override injection parameters as key=value. For multiple failures use "
            "failure.field=value (e.g. mtu_mismatch.host_name=leaf1)."
        ),
    ),
) -> None:
    """Inject one or more faults for the current session."""
    from nika.execution.fault_inject import inject_failure

    if not failures:
        raise typer.BadParameter("Provide at least one failure name.")
    overrides = parse_set_options(sets)
    try:
        inject_failure(failures, session_id=session_id, param_overrides=overrides)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        raise typer.BadParameter(str(exc)) from exc


@failure_app.command("describe")
def failure_describe(
    failure: str = typer.Argument(
        ..., metavar="FAILURE", help="Failure id to inspect."
    ),
) -> None:
    """Describe supported parameters for one failure type."""
    from nika.failures.registry import get_failure_class

    cls = get_failure_class(failure)
    if cls is None:
        typer.echo(f"Unknown failure: {failure}", err=True)
        raise typer.Exit(1)

    typer.echo(f"Failure: {failure}")
    for key, value in cls.taxonomy_metadata().items():
        typer.echo(f"{key}: {value}")

    ParamsClass = getattr(cls, "Params", None)
    if ParamsClass is None:
        typer.echo(f"{failure}: no typed parameter schema yet.")
        typer.echo("Injection does not accept --set for this failure yet.")
        return

    schema = ParamsClass.model_json_schema()
    if schema.get("description"):
        typer.echo(schema["description"])
    typer.echo("\nParameter schema (JSON Schema):")
    typer.echo(json.dumps(schema, indent=2))
    params_hint = " ".join(
        f"--set {name}=<value>" for name in schema.get("properties", {})
    )
    typer.echo(f"\nUsage example:\n  nika failure inject {failure} {params_hint}")


@failure_app.command("ps")
def failure_ps(
    session_id: str | None = typer.Option(
        None, "--session_id", help="Target session id."
    ),
) -> None:
    """List persisted failure injection states for one session."""
    from nika.utils.session_store import SessionStore

    target_session_id = require_running_session_id(session_id)
    rows = SessionStore().list_failure_injections(session_id=target_session_id)
    if not rows:
        typer.echo(f"No failure records for session {target_session_id}.")
        return

    for item in rows:
        typer.echo(
            " | ".join(
                [
                    f"id={item.get('id')}",
                    f"session_id={item.get('session_id')}",
                    f"failure={item.get(FAILURE_NAME_KEY)}",
                    f"status={item.get('status')}",
                    f"start={item.get('start_time')}",
                    f"end={item.get('end_time')}",
                    f"params={item.get('injection_params')}",
                ]
            )
        )
