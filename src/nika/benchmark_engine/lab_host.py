"""A release's benchmark engine on a NIKA Remote lab host.

The engine container runs on the lab host, next to the environments it
deploys. The frontend speaks the same lifecycle protocol to it, through the
lab host's daemon, and copies the files the engine writes for each trial into
its own trial folder. See ``docs/operations/remote.md``.
"""

from __future__ import annotations

import logging
import threading
import urllib.request
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from nika.benchmark_engine.client import EngineClient
from nika.engine_protocol import (
    AgentEndpoints,
    EngineError,
    GatewayRequest,
    TrialHandle,
    TrialRequest,
    TrialStopStatus,
)
from nika.remote.client import LAB_HOST_OPENER, RemoteClient, RemoteError
from nika.remote.config import REMOTE_TOKEN_HEADER
from nika.remote.workflows import RemoteLogFollower

logger = logging.getLogger(__name__)

# Trial files the frontend writes itself; copies from the lab host never
# replace them.
FRONTEND_FILES = frozenset({"run.json", "eval_metrics.json"})


class LabHostEngineClient(EngineClient):
    """Lifecycle protocol of an engine that NIKA Remote runs for this host.

    Besides the lifecycle calls, it reaches the trial's MCP gateway at the lab
    host and copies the engine's trial files here after the agent's run and
    after teardown.
    """

    def __init__(self, remote: RemoteClient, engine_id: str, *, token: str) -> None:
        super().__init__(
            f"{remote.config.base_url}/v1/engines/{engine_id}",
            token=token,
            headers={REMOTE_TOKEN_HEADER: remote.config.token},
        )
        self.remote = remote
        self.engine_id = engine_id

    def _open(self, request: urllib.request.Request, *, timeout: float) -> Any:
        return LAB_HOST_OPENER.open(request, timeout=timeout)

    def start_trial(self, request: TrialRequest) -> TrialHandle:
        handle = super().start_trial(request)
        if handle.agent_session_id is None:
            # Only the lab host's session document holds the agent's ID.
            self.stop_trial(handle, status="aborted")
            raise EngineError(
                "This release's benchmark engine does not return the agent "
                "session ID with its trials, so it cannot run on a NIKA Remote "
                "lab host."
            )
        return handle

    def pull_trial_files(self, handle: TrialHandle) -> None:
        """Copy the engine's files of *handle*'s trial into its local folder."""
        try:
            self.remote.pull_trial_files(
                self.engine_id,
                handle.trial_dir,
                skip=FRONTEND_FILES,
                session_id=handle.session_id,
                agent_session_id=handle.agent_session_id,
            )
        except RemoteError as exc:
            if exc.status == 404:
                raise FileNotFoundError(str(exc)) from exc
            raise

    def follow_logs(self, handle: TrialHandle) -> RemoteLogFollower:
        """Copy new lines of the trial's lab-host logs here while the agent runs."""
        engine = self

        class _TrialLogs:
            def read_log(self, _session_id: str, name: str, offset: int):
                return engine.remote.read_trial_log(
                    engine.engine_id,
                    handle.trial_dir,
                    name,
                    offset,
                    agent_session_id=handle.agent_session_id,
                )

        return RemoteLogFollower(_TrialLogs(), handle.session_id, handle.trial_dir)

    def agent_endpoints(
        self, handle: TrialHandle, request: GatewayRequest
    ) -> AgentEndpoints:
        # The agent dials the lab host, from a sandbox or from this host.
        config = self.remote.config
        endpoints = super().agent_endpoints(
            handle,
            request.model_copy(
                update={
                    "bind_host": "0.0.0.0",
                    "agent_host": config.gateway_host or config.host,
                }
            ),
        )
        port = (
            urlparse(endpoints.agent_url).port or urlparse(endpoints.gateway_url).port
        )
        url = config.gateway_url(int(port or 0))
        return endpoints.model_copy(update={"gateway_url": url, "agent_url": url})

    def close_agent_endpoints(self, handle: TrialHandle) -> None:
        try:
            super().close_agent_endpoints(handle)
        finally:
            # The submission and tool calls, before the frontend checks them.
            self.pull_trial_files(handle)

    def stop_engine_trial(
        self, handle: TrialHandle, *, status: TrialStopStatus = "finished"
    ) -> None:
        super().stop_engine_trial(handle, status=status)
        try:
            self.pull_trial_files(handle)
        except FileNotFoundError:
            pass  # The trial never got a folder on the lab host.


@contextmanager
def lab_host_engine(
    pinned: dict[str, Any],
    *,
    release: str,
    results_root: Path,
    images: Sequence[str] = (),
    remote: RemoteClient | None = None,
) -> Iterator[tuple[LabHostEngineClient, str]]:
    """Start *pinned* on the NIKA Remote lab host (*remote*) for one run.

    Yields the engine's client and image ID. A background thread renews the
    engine's lease; without it, the lab host aborts the run's trials and
    stops the engine.
    """
    from nika.remote.protocol import EngineStartRequest

    remote = remote or RemoteClient()
    started = remote.start_engine(
        EngineStartRequest(
            release=release,
            engine=dict(pinned),
            results_root=str(results_root.resolve()),
            images=list(images),
        )
    )
    done = threading.Event()
    heartbeat: threading.Thread | None = None
    try:
        client = LabHostEngineClient(remote, started.engine_id, token=started.token)

        def renew() -> None:
            interval = max(1.0, min(30.0, started.lease_sec / 4))
            while not done.wait(interval):
                try:
                    remote.renew_engine(started.engine_id)
                except Exception:  # noqa: BLE001 - the next renewal may succeed
                    logger.warning(
                        "could not renew the lab host engine lease", exc_info=True
                    )

        heartbeat = threading.Thread(target=renew, name="engine-lease", daemon=True)
        heartbeat.start()
        yield client, started.image_id
    finally:
        done.set()
        try:
            if heartbeat is not None and heartbeat.ident is not None:
                heartbeat.join(timeout=5.0)
        finally:
            remote.stop_engine(started.engine_id)
