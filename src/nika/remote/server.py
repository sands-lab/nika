"""Run the NIKA Remote lab-host daemon."""

from __future__ import annotations

import logging
import os

import uvicorn

from nika.remote.api import create_remote_app
from nika.remote.config import ENV_REMOTE_SERVER
from nika.utils.session_store import SessionStore

_CONSOLE_MARKER = "_nika_remote_console"


def configure_host_logging() -> None:
    """Show workflow + remote-op logs on the daemon console (not only events.jsonl)."""
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s [remote] %(message)s",
        datefmt="%H:%M:%S",
    )

    def _attach(logger: logging.Logger, *, propagate: bool | None = None) -> None:
        if any(getattr(h, _CONSOLE_MARKER, False) for h in logger.handlers):
            return
        handler = logging.StreamHandler()
        handler.setFormatter(fmt)
        setattr(handler, _CONSOLE_MARKER, True)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        if propagate is not None:
            logger.propagate = propagate

    # Workflows write via SystemLogger with propagate=False; attach a console sink.
    _attach(logging.getLogger("SystemLogger"), propagate=False)
    # Handler-level op logs (env start / inject / MCP / close).
    _attach(logging.getLogger("nika.remote"), propagate=False)


def serve_remote(
    *,
    host: str = "127.0.0.1",
    port: int = 8700,
) -> None:
    """Start the remote control-plane HTTP server (blocking)."""
    from nika.config import bootstrap_environment

    bootstrap_environment()
    os.environ[ENV_REMOTE_SERVER] = "1"
    configure_host_logging()
    # Prepare the index before concurrent requests create their first sessions.
    SessionStore()
    # Import the MCP submission path up front: the first phase advance otherwise
    # pays for it, which is slow on a lab host restored from a VM snapshot.
    import nika.execution.fault_inject
    import nika.mcp.submission  # noqa: F401
    from nika.config import state_dir
    from nika.execution.monitoring_hooks import is_monitoring_hook_registered
    from nika.remote.config import ENV_REMOTE_TOKEN, daemon_token, remote_token

    app = create_remote_app(token=daemon_token())
    log = logging.getLogger("nika.remote")
    if not is_monitoring_hook_registered():
        log.warning(
            "resource monitoring hook is not registered; call "
            "ensure_monitoring_hooks_registered() before serve_remote() to "
            "enable resource_metrics"
        )
    log.info("daemon listening on http://%s:%s", host, port)
    if not remote_token():
        log.info(
            "every request except /health needs this lab host's token: set %s "
            "on agent hosts to the contents of %s",
            ENV_REMOTE_TOKEN,
            state_dir() / "remote_token",
        )
    uvicorn.run(app, host=host, port=port, log_level="info")
