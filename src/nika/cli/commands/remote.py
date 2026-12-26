"""Commands for the optional NIKA Remote lab-host daemon."""

from __future__ import annotations

import typer

remote_app = typer.Typer(help="NIKA Remote lab-host control plane.")


@remote_app.command("serve")
def remote_serve(
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Bind address. Set this host's private address to serve other machines.",
    ),
    port: int = typer.Option(
        8700,
        "--port",
        "-p",
        help="TCP port for the remote daemon.",
    ),
) -> None:
    """Run the lab-host remote daemon (env/failure/session/MCP)."""
    from nika.agents.sandbox.backend import ensure_sandbox_hooks_registered
    from nika.metrics.stack import ensure_monitoring_hooks_registered
    from nika.remote.server import serve_remote

    ensure_sandbox_hooks_registered()
    ensure_monitoring_hooks_registered()
    typer.echo(f"Starting NIKA Remote on http://{host}:{port}")
    serve_remote(host=host, port=port)


@remote_app.command("health")
def remote_health(
    url: str | None = typer.Option(
        None,
        "--url",
        help="Remote daemon base URL (default: nika.remote.url in run config).",
    ),
) -> None:
    """Probe a remote daemon ``/health`` endpoint."""
    from nika.remote.client import RemoteClient, RemoteError
    from nika.remote.config import RemoteConfig, remote_token

    if url:
        client = RemoteClient(
            RemoteConfig(enabled=True, url=url, artifact_root="", token=remote_token())
        )
    else:
        client = RemoteClient()
    try:
        resp = client.health()
    except RemoteError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"{resp.status} ({resp.role}) @ {client.config.base_url}")
