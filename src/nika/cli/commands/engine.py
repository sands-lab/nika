"""Commands for benchmark engine images and containers (contract B)."""

from __future__ import annotations

import os

import typer

from nika.release.catalog import DEFAULT_RELEASE_VERSION

engine_app = typer.Typer(help="Benchmark engines of published releases.")


@engine_app.command("build")
def engine_build(
    ref: str = typer.Argument(
        ..., help=f"Git tag or commit to build, e.g. v{DEFAULT_RELEASE_VERSION}."
    ),
) -> None:
    """Build the benchmark engine image of a release tag or commit."""
    from nika.benchmark_engine.container import EngineContainerError, build_engine_image

    try:
        image = build_engine_image(ref)
    except EngineContainerError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(image)


# Started by an engine image's entrypoint, never by users.
@engine_app.command("serve", hidden=True)
def engine_serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address."),
    port: int = typer.Option(8710, "--port", "-p", help="TCP port."),
    parent_pid: int | None = typer.Option(
        None, "--parent-pid", help="Exit when this frontend process ends."
    ),
) -> None:
    """Serve this NIKA's benchmark engine; the frontend starts it in a container."""
    from nika.agents.sandbox.backend import ensure_sandbox_hooks_registered
    from nika.benchmark_engine.container import ENV_ENGINE_TOKEN
    from nika.benchmark_engine.server import serve_engine
    from nika.metrics.stack import ensure_monitoring_hooks_registered

    token = os.environ.get(ENV_ENGINE_TOKEN, "")
    if not token:
        typer.secho(f"{ENV_ENGINE_TOKEN} is not set.", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    ensure_sandbox_hooks_registered()
    ensure_monitoring_hooks_registered()
    serve_engine(host=host, port=port, token=token, parent_pid=parent_pid)
