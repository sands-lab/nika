"""Benchmark engine containers that NIKA Remote runs for agent hosts.

A release that pins a benchmark engine runs it on the lab host, next to its
environments. The agent host starts the engine through this daemon, drives it
through the lifecycle protocol, which the daemon forwards to the engine, and
fetches the files the engine writes for each trial. When the agent host sends
no request for longer than the lease, the daemon aborts the trials the engine
still runs and stops it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
import urllib.error
import urllib.request
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from nika.benchmark_engine.client import EngineClient
from nika.benchmark_engine.container import (
    COMMIT_LABEL,
    EngineContainer,
    EngineContainerError,
    _image_label,
    engine_container,
    resolve_engine_image,
)
from nika.benchmark_engine.protocol import ENGINE_TOKEN_HEADER, TrialHandle
from nika.remote.protocol import EngineStartRequest, EngineStartResponse

logger = logging.getLogger("nika.remote")

# The agent host renews the lease every 30 seconds; a lease outlives a
# restarted frontend process and short network outages.
LEASE_SEC = 300.0
_SWEEP_SEC = 10.0
_FORWARD_TIMEOUT_SEC = 600.0
# The engine container gets host folders at their own paths, and its image
# lives under /opt. A results folder must not shadow any of them.
_RESERVED = (
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/lib64",
    "/opt",
    "/proc",
    "/run",
    "/sbin",
    "/sys",
    "/usr",
    "/var",
)


class EngineNotFound(LookupError):
    """No running engine has this ID on this lab host."""


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def agent_results_root(raw: str) -> Path:
    """Validate the agent host's results folder that the engine sees."""
    from nika.config import CACHE_DIR, RUNTIME_DIR, clab_runtime_root

    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or path == Path("/"):
        raise ValueError(f"results_root must be an absolute folder, got {raw!r}")
    path = Path(os.path.normpath(path))
    mounted = [RUNTIME_DIR, CACHE_DIR, clab_runtime_root() or Path("/tmp/labs")]
    if any(_overlaps(path, Path(r)) for r in _RESERVED) or any(
        _overlaps(path, m) for m in mounted
    ):
        raise ValueError(
            f"results_root {path} overlaps a folder the engine container needs"
        )
    return path


def engine_image(engine: dict) -> str:
    """The lab host's image of a manifest's ``engine`` block.

    Only images built from a NIKA commit run here, since the container gets
    the host's Docker socket and full privileges.
    """
    image = resolve_engine_image(engine)
    if not _image_label(image, COMMIT_LABEL):
        raise EngineContainerError(
            f"Image {image} has no NIKA engine commit label ({COMMIT_LABEL}); "
            "NIKA Remote runs only engine images built from a NIKA commit."
        )
    return image


@dataclass
class HostedEngine:
    engine_id: str
    container: EngineContainer
    # The run's results folder: the agent host's path and this host's copy.
    results_root: Path
    staging: Path
    stack: ExitStack
    deadline: float
    # Trials started through this daemon and not seen stopped: session ID →
    # trial folder.
    trials: dict[str, str] = field(default_factory=dict)

    def client(self) -> EngineClient:
        return EngineClient(self.container.base_url, token=self.container.token)

    def local_path(self, trial_dir: str) -> Path:
        """This host's copy of the agent host's *trial_dir*."""
        path = Path(os.path.normpath(trial_dir))
        if ".." in Path(trial_dir).parts:
            raise ValueError(f"Invalid trial folder {trial_dir!r}")
        try:
            relative = path.relative_to(self.results_root)
        except ValueError:
            raise ValueError(
                f"{trial_dir} is outside the run's results folder {self.results_root}"
            ) from None
        return self.staging / relative


class EngineHost:
    """The benchmark engine containers this daemon runs, by engine ID."""

    def __init__(
        self, *, lease_sec: float = LEASE_SEC, staging_root: Path | None = None
    ) -> None:
        self.lease_sec = lease_sec
        self._staging_root = staging_root
        self._engines: dict[str, HostedEngine] = {}
        self._lock = threading.Lock()
        self._sweeper: threading.Thread | None = None

    def staging_root(self) -> Path:
        if self._staging_root is None:
            from nika.config import resolve_results_root

            self._staging_root = resolve_results_root() / "remote-engines"
        return self._staging_root

    def start(self, request: EngineStartRequest) -> EngineStartResponse:
        results_root = agent_results_root(request.results_root)
        image = engine_image(request.engine)
        if request.images:
            from nika.net_env.utils.kathara.docker_files.docker_images import (
                ensure_nika_docker_images,
            )

            ensure_nika_docker_images(list(request.images))
        # A resumed run gets the same folder, with the trials it already has.
        digest = hashlib.sha256(str(results_root).encode()).hexdigest()[:16]
        staging = self.staging_root() / digest
        staging.mkdir(parents=True, exist_ok=True)
        stack = ExitStack()
        try:
            container = stack.enter_context(
                engine_container(
                    image,
                    run_id=re.sub(r"[^A-Za-z0-9_.-]", "-", request.release)[:64],
                    results_root=staging,
                    results_path=results_root,
                )
            )
        except BaseException:
            stack.close()
            raise
        hosted = HostedEngine(
            engine_id=secrets.token_hex(8),
            container=container,
            results_root=results_root,
            staging=staging,
            stack=stack,
            deadline=time.monotonic() + self.lease_sec,
        )
        with self._lock:
            self._engines[hosted.engine_id] = hosted
            if self._sweeper is None:
                self._sweeper = threading.Thread(
                    target=self._sweep_forever, name="engine-leases", daemon=True
                )
                self._sweeper.start()
        logger.info(
            "engine started engine_id=%s release=%s image=%s results=%s",
            hosted.engine_id,
            request.release,
            container.image_id,
            staging,
        )
        return EngineStartResponse(
            engine_id=hosted.engine_id,
            token=container.token,
            image_id=container.image_id,
            lease_sec=self.lease_sec,
        )

    def get(self, engine_id: str) -> HostedEngine:
        """The engine *engine_id*; every request from the agent host renews its lease."""
        with self._lock:
            hosted = self._engines.get(engine_id)
            if hosted is None:
                raise EngineNotFound(f"Benchmark engine {engine_id!r} is not running")
            hosted.deadline = time.monotonic() + self.lease_sec
            return hosted

    def forward(
        self, engine_id: str, path: str, body: bytes, engine_token: str
    ) -> tuple[int, bytes]:
        """Send one lifecycle request to the engine; return its status and body."""
        hosted = self.get(engine_id)
        operation = path.rsplit("/", 1)[-1]
        if operation == "start_trial":
            busy = self._track(hosted, body)
            if busy is not None:
                return 409, json.dumps({"error": busy}).encode()
        request = urllib.request.Request(
            f"{hosted.container.base_url}/{path}",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                ENGINE_TOKEN_HEADER: engine_token,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=_FORWARD_TIMEOUT_SEC) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except (urllib.error.URLError, OSError) as exc:
            # 502 tells the client the engine did not answer, so it may resend.
            return 502, json.dumps(
                {"error": f"benchmark engine unreachable: {exc}"}
            ).encode()
        if status == 200 and operation in ("start_trial", "trial_status", "stop_trial"):
            self._settle(hosted, raw)
        return status, raw

    def _track(self, hosted: HostedEngine, body: bytes) -> str | None:
        """Record a trial that starts; return why it cannot start, if so."""
        try:
            request = json.loads(body or b"{}").get("request") or {}
        except (ValueError, AttributeError):
            return None
        session_id, trial_dir = request.get("session_id"), request.get("trial_dir")
        if not (isinstance(session_id, str) and isinstance(trial_dir, str)):
            return None
        with self._lock:
            if hosted.trials.get(session_id) == trial_dir:
                return None  # The agent host resent this start.
            try:
                staged = hosted.local_path(trial_dir)
            except ValueError:
                staged = None  # Outside the run; the engine rejects the request.
            if staged is not None:
                for other in self._engines.values():
                    for open_dir in other.trials.values():
                        try:
                            if other.local_path(open_dir) == staged:
                                return (
                                    f"Trial folder {trial_dir} still belongs to an "
                                    "open trial on this lab host, for example of a "
                                    "run that has not stopped yet. Wait until that "
                                    "trial stops, then retry."
                                )
                        except ValueError:
                            continue
                # A new attempt starts in an empty folder, as on the agent host,
                # where a rerun removes the previous attempt's folder. Otherwise
                # its old files would be copied back with this one.
                try:
                    shutil.rmtree(staged)
                except FileNotFoundError:
                    pass
            hosted.trials[session_id] = trial_dir
        return None

    def _settle(self, hosted: HostedEngine, raw: bytes) -> None:
        try:
            status = json.loads(raw).get("result") or {}
        except (ValueError, AttributeError):
            return
        if status.get("state") == "stopped":
            with self._lock:
                hosted.trials.pop(str(status.get("session_id")), None)

    def stop(
        self, engine_id: str, *, reason: str = "stopped by the agent host"
    ) -> None:
        """Abort the engine's open trials, then stop its container."""
        with self._lock:
            hosted = self._engines.pop(engine_id, None)
        if hosted is None:
            raise EngineNotFound(f"Benchmark engine {engine_id!r} is not running")
        self._shut_down(hosted, reason=reason)

    def stop_all(self) -> None:
        with self._lock:
            engines, self._engines = list(self._engines.values()), {}
        for hosted in engines:
            self._shut_down(hosted, reason="NIKA Remote is shutting down")

    def sweep(self, now: float | None = None) -> list[str]:
        """Stop the engines whose lease ran out; return their IDs."""
        now = time.monotonic() if now is None else now
        with self._lock:
            expired = [e for e in self._engines.values() if e.deadline <= now]
            for hosted in expired:
                del self._engines[hosted.engine_id]
        for hosted in expired:
            threading.Thread(
                target=self._shut_down,
                args=(hosted,),
                kwargs={"reason": "the agent host's lease expired"},
                name=f"engine-stop-{hosted.engine_id}",
                daemon=True,
            ).start()
        return [hosted.engine_id for hosted in expired]

    def _sweep_forever(self) -> None:
        while True:
            time.sleep(_SWEEP_SEC)
            try:
                self.sweep()
            except Exception:  # noqa: BLE001 - keep sweeping
                logger.exception("engine lease sweep failed")

    def _shut_down(self, hosted: HostedEngine, *, reason: str) -> None:
        with self._lock:
            trials = dict(hosted.trials)
        logger.warning(
            "stopping engine %s (%s); aborting %d open trial(s)",
            hosted.engine_id,
            reason,
            len(trials),
        )
        client = hosted.client()
        try:
            for session_id, trial_dir in trials.items():
                try:
                    client.stop_engine_trial(
                        TrialHandle(session_id=session_id, trial_dir=trial_dir),
                        status="aborted",
                    )
                except FileNotFoundError:
                    pass  # Already removed.
                except Exception:  # noqa: BLE001 - abort the others too
                    logger.exception(
                        "could not abort trial %s on engine %s",
                        session_id,
                        hosted.engine_id,
                    )
        finally:
            hosted.stack.close()
