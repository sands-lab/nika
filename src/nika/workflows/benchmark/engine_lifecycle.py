"""Frontend lifecycle helpers for pinned benchmark engines (contract B)."""

from __future__ import annotations

import io
import json
import os
import re
import selectors
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, TypeAdapter, ValidationError

from nika.benchmark_engine import EngineUnsupported, use_engine
from nika.benchmark_engine.container import ENV_ENGINE_TOKEN
from nika.engine_protocol import (
    API_VERSION,
    AgentAccess,
    EngineError,
    FailureOutcome,
    LifecycleProtocol,
    TrialHandle,
    TrialStopStatus,
)
from nika.release.provenance import engine_api_version
from nika.utils.session_resolve import TrialAbsent

if TYPE_CHECKING:
    from nika.benchmark_engine.client import EngineClient
    from nika.benchmark_engine.container import EngineContainer

_ORACLE_EXIT_TIMEOUT_SEC = 5.0
_ORACLE_HANDSHAKE_TIMEOUT_SEC = 60.0
_ORACLE_REPLY_GRACE_SEC = 30.0


def _send_frame(stream: Any, data: bytes, timeout: float | None) -> float | None:
    try:
        fd = stream.fileno()
    except (AttributeError, io.UnsupportedOperation):
        stream.write(data)
        stream.flush()
        return timeout
    deadline = None if timeout is None else time.monotonic() + timeout
    os.set_blocking(fd, False)
    pending = memoryview(data)
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_WRITE)
        while pending:
            wait = None if deadline is None else deadline - time.monotonic()
            if (wait is not None and wait <= 0) or not selector.select(wait):
                raise EngineError("Timed out writing Oracle worker request")
            try:
                pending = pending[os.write(fd, pending) :]
            except BlockingIOError:
                continue
    return None if deadline is None else max(0.0, deadline - time.monotonic())


class _BoundedLineReader:
    """Read newline-delimited frames from a pipe without blocking past a deadline."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._fd: int | None = None
        try:
            self._fd = stream.fileno()
        except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
            self._fd = None
        self._buf = bytearray()

    def readline(self, timeout: float | None, *, phase: str) -> bytes:
        if self._fd is None:
            return self._stream.readline()
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with selectors.DefaultSelector() as selector:
            selector.register(self._fd, selectors.EVENT_READ)
            while True:
                nl = self._buf.find(b"\n")
                if (len(self._buf) if nl < 0 else nl) > 8 * 1024 * 1024:
                    raise EngineError("Oracle worker frame too large")
                if nl != -1:
                    line = bytes(self._buf[: nl + 1])
                    del self._buf[: nl + 1]
                    return line
                wait: float | None = None
                if deadline is not None:
                    wait = deadline - time.monotonic()
                    if wait <= 0:
                        raise EngineError(
                            f"Timed out waiting for Oracle worker {phase}"
                        )
                if not selector.select(wait):
                    raise EngineError(f"Timed out waiting for Oracle worker {phase}")
                chunk = os.read(self._fd, 4096)
                if not chunk:
                    line = bytes(self._buf)
                    self._buf.clear()
                    return line
                self._buf.extend(chunk)


class _OracleFailure(BaseModel):
    error_type: str
    message: str
    outcome: FailureOutcome | None


_ORACLE_REPLY = TypeAdapter(_OracleFailure | None)


@contextmanager
def release_engine_client(
    pinned: dict[str, Any],
    *,
    results_root: Path,
    name: str,
    recorded: bool = False,
    grading_only: bool = False,
) -> Iterator[tuple[EngineClient, str]]:
    """Connect to the pinned engine for a release operation."""
    from nika.benchmark_engine.client import EngineClient
    from nika.benchmark_engine.container import engine_container, resolve_engine_image

    api_version = engine_api_version(pinned)
    image = _recorded_image(pinned) if recorded else resolve_engine_image(pinned)
    # An isolated offline scorer never hosts deployments or reuses slots.
    options: dict[str, Any] = {"fenced": False} if grading_only else {}
    with engine_container(
        image, run_id=name, results_root=results_root, **options
    ) as container:
        yield (
            EngineClient(
                container.base_url,
                token=container.token,
                container=container,
                api_version=api_version,
            ),
            container.image_id,
        )


@contextmanager
def release_engine(
    pinned: dict[str, Any] | None,
    *,
    results_root: Path,
    name: str,
    recorded: dict[str, Any] | None = None,
    images: list[str] | None = None,
    split: str = "test",
) -> Iterator[dict[str, Any] | None]:
    """Run a release on the benchmark engine its manifest pins, if any.

    New runs take the manifest's pin. A resumed run can only use its recorded
    immutable image, even when the tag has moved. Yields the engine's
    ``tag`` and ``image`` for the run's provenance, or ``None`` when the
    current NIKA's engine runs the release in process.
    """
    if recorded is not None:
        if recorded.get("release") not in (None, name):
            raise EngineUnsupported("The recorded engine belongs to another release")
        if pinned and "api" in pinned:
            if "api" in recorded and engine_api_version(recorded) != engine_api_version(
                pinned
            ):
                raise EngineUnsupported(
                    "The recorded engine API differs from the release pin"
                )
            recorded = {**recorded, "api": engine_api_version(pinned)}
        pinned = recorded
    if pinned is None:
        yield None
        return
    from nika.firecracker.config import firecracker_enabled
    from nika.remote.config import is_remote_enabled

    api_version = engine_api_version(pinned)
    use_vm = firecracker_enabled()
    if recorded and bool(recorded.get("firecracker")) != use_vm:
        raise EngineUnsupported("Resume with the original Firecracker execution mode")
    if use_vm:
        from nika.firecracker.config import firecracker_settings

        if is_remote_enabled():
            raise EngineUnsupported(
                "Choose either Firecracker or a NIKA Remote lab host."
            )
        if firecracker_settings().case_images:
            raise EngineUnsupported(
                "Pinned engines deploy each trial. Set nika.execution.firecracker.case_images to false."
            )
        from nika.benchmark_engine.container import image_id, resolve_engine_image
        from nika.firecracker.engine import preflight_vm

        image = (
            _recorded_image(recorded)
            if recorded
            else image_id(resolve_engine_image(pinned))
        )
        if not image:
            raise EngineUnsupported("Cannot resolve the pinned engine image")
        with preflight_vm(
            image, name, split, images or [], results_root, api_version=api_version
        ):
            yield {
                "tag": pinned.get("tag"),
                "image": image,
                "firecracker": True,
                "api": api_version,
            }
        return
    with ExitStack() as stack:
        identity = {"tag": pinned.get("tag")}
        if "api" in pinned:
            identity["api"] = api_version
        if is_remote_enabled():
            from nika.benchmark_engine.lab_host import lab_host_engine
            from nika.remote.config import load_remote_config

            remote = load_remote_config().base_url
            if recorded and recorded.get("remote") != remote:
                raise EngineUnsupported("Resume on the original NIKA Remote lab host")
            client, image = stack.enter_context(
                lab_host_engine(
                    {"image": recorded["image"], "api": {"version": api_version}}
                    if recorded
                    else pinned,
                    release=name,
                    results_root=results_root,
                    images=images or [],
                )
            )
            client.api_version = api_version
            if recorded and image != recorded["image"]:
                raise EngineUnsupported("Remote engine differs from the recorded image")
            identity["remote"] = remote
        else:
            if recorded and recorded.get("remote"):
                raise EngineUnsupported("Resume on the original NIKA Remote lab host")
            client, image = stack.enter_context(
                release_engine_client(
                    pinned,
                    results_root=results_root,
                    name=name,
                    recorded=recorded is not None,
                )
            )
        with use_engine(client):
            yield {**identity, "image": image}


def _recorded_run(
    trial_dir: str | Path,
) -> tuple[str | None, dict[str, Any] | None, bool]:
    """Return the version, pinned image record and evidence of local execution."""
    path = Path(trial_dir)
    if path.parent.name != "trials":
        return None, None, False
    from nika.release.catalog import load_run_record
    from nika.release.provenance import pinned_run_engine

    try:
        run = load_run_record(path.parent.parent) or {}
        engine = pinned_run_engine(run)
        version = run.get("version") or (engine or {}).get("release")
        source = run.get("provenance", {}).get("engine", {})
        local = bool(
            version
            and source.get("release") == version
            and "image" in source
            and source["image"] is None
        )
        return version, engine, local
    except ValueError as exc:
        raise EngineUnsupported(str(exc)) from exc


def recorded_engine(trial_dir: str | Path) -> dict[str, Any] | None:
    """The pinned benchmark engine that ran the trial, if any."""
    return _recorded_run(trial_dir)[1]


def recorded_release(trial_dir: Path) -> str | None:
    """The benchmark version in the run record or its engine provenance."""
    return _recorded_run(trial_dir)[0]


def _recorded_image(engine: dict[str, Any]) -> str:
    """Resolve a recorded image locally without pulling or rebuilding a tag."""
    from nika.benchmark_engine.container import (
        COMMIT_LABEL,
        image_id,
        image_label,
    )

    image = engine["image"]
    if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise EngineUnsupported(
            f"Recorded engine image {image!r} is not an immutable image ID"
        )
    try:
        resolved = image_id(image)
    except OSError as exc:
        raise EngineUnsupported(
            f"Cannot access recorded engine image {image!r}: {exc}. Restore the exact image in local Docker to resume grading."
        ) from exc
    if not resolved:
        raise EngineUnsupported(
            f"Recorded benchmark engine image {image!r} is unavailable locally. "
            "Load the exact image from the original lab host into local Docker and resume grading."
        )
    # Run records may come from another host. An unlabeled image must be an
    # explicit image override in a trusted local release before starting it.
    commit = image_label(resolved, COMMIT_LABEL)
    if commit and engine.get("commit") and commit != engine["commit"]:
        raise EngineUnsupported(
            "Recorded benchmark engine commit does not match its image"
        )
    if not commit:
        from nika.release.catalog import list_releases, load_release

        version = engine.get("release")
        pinned = {}
        if version in list_releases():
            trusted = load_release(version, split=None, read_tasks=False)
            pinned = trusted.manifest.get("engine") or {}
        if not pinned.get("image") or image_id(pinned["image"]) != resolved:
            raise EngineUnsupported(
                f"Image {image} has no NIKA engine commit label and is not the "
                f"configured engine image for release {version!r}"
            )
    return resolved


@contextmanager
def recorded_trial_engine(
    engine: dict[str, Any], trial_dir: Path
) -> Iterator[LifecycleProtocol]:
    """Open the exact engine image recorded by the run."""
    with release_engine_client(
        engine,
        results_root=trial_dir.resolve().parent.parent,
        name="recorded",
        recorded=True,
    ) as (client, _):
        yield client


@contextmanager
def trial_scorer(
    trial_dir: Path,
    engine: LifecycleProtocol,
    *,
    release: str | None,
    audit_root: Path | None = None,
    handle: TrialHandle | None = None,
    recovery_source: Path | None = None,
) -> Iterator[LifecycleProtocol]:
    """Use the run's immutable scorer, or a local manifest for a detached trial.

    An audit stages only the answer and ground truth in a private directory.
    A downloaded package cannot authorize a Docker image by itself.
    """
    from nika.benchmark_engine.client import EngineClient
    from nika.benchmark_engine.engine import BenchmarkEngine
    from nika.release.catalog import list_releases, load_release

    original = None
    if recovery_source is not None:
        original = _recorded_run(recovery_source)
        recorded = original[1]
        if recorded:
            with release_engine_client(
                recorded,
                results_root=trial_dir.resolve().parent.parent,
                name="regrade",
                recorded=True,
                grading_only=True,
            ) as (client, _):
                yield client
            return
        if isinstance(engine, EngineClient):
            raise EngineUnsupported(
                "Cannot recover a closed trial without its recorded engine image"
            )
    # An agentless handle has no valid identity after teardown. Regrade
    # the verified closed files in an isolated copy of the same image.
    if (
        handle
        and not handle.agent_session_id
        and isinstance(engine, EngineClient)
        and engine.container
    ):
        from nika.benchmark_engine.container import engine_container

        root = trial_dir.resolve().parent
        with engine_container(
            engine.container.image_id,
            run_id="regrade",
            results_root=root.parent if root.name == "trials" else root,
            fenced=False,
        ) as container:
            yield EngineClient(
                container.base_url,
                token=container.token,
                api_version=engine.api_version,
            )
        return
    if not isinstance(engine, BenchmarkEngine):
        yield engine
        return
    version, recorded, local = original or _recorded_run(trial_dir)
    release = release or version
    if local and audit_root is None:
        if release != version:
            raise EngineUnsupported("Trial and run identify different local releases")
        yield engine
        return
    if recorded and audit_root is None:
        with release_engine_client(
            recorded,
            results_root=trial_dir.resolve().parent.parent,
            name="regrade",
            recorded=True,
            grading_only=True,
        ) as (client, _):
            yield client
        return
    root = trial_dir.resolve().parent
    if root.name == "trials":
        root = root.parent
    if recorded:
        if not release or recorded.get("release") not in (None, release):
            raise EngineUnsupported("Cannot identify the recorded engine's release")
    if not release:
        if audit_root is not None and any(
            (root / path).is_file()
            for path in ("identity.yaml", "results/identity.yaml")
        ):
            raise EngineUnsupported("Missing benchmark release in audit package")
        yield engine
        return
    if release not in list_releases():
        raise EngineUnsupported(f"No trusted benchmark release for {release!r}")
    pin = load_release(release, split=None, read_tasks=False).manifest.get("engine")
    if recorded:
        from nika.benchmark_engine.container import git_commit, image_id

        if not pin:
            raise EngineUnsupported("Recorded engine has no trusted release pin")
        if pin.get("image"):
            if image_id(pin["image"]) != recorded["image"]:
                raise EngineUnsupported("Recorded image differs from the release image")
        else:
            commit = git_commit(pin["tag"])
            if recorded.get("commit") not in (None, commit):
                raise EngineUnsupported(
                    "Recorded commit differs from the release commit"
                )
            recorded = {**recorded, "commit": commit}
        pin = {**recorded, "release": release, "api": engine_api_version(pin)}
    if not pin:
        yield engine
        return
    with release_engine_client(
        pin,
        results_root=audit_root or root,
        name="regrade",
        recorded=bool(recorded),
        grading_only=True,
    ) as (client, _):
        yield client


def stop_recorded_trial(
    session_id: str,
    trial_dir: str | Path | None,
    *,
    status: TrialStopStatus = "finished",
    agent_session_id: str | None = None,
    created_at: str | None = None,
) -> bool:
    """Tear a trial down through the pinned benchmark engine that ran it.

    The engine container exits with its run, so this starts it again from
    the image the run recorded. Returns False when no pinned engine ran the
    trial, so the caller closes it in this process.
    """
    engine = recorded_engine(trial_dir) if trial_dir else None
    if engine is None:
        return False
    if engine.get("firecracker"):
        # A recorded image alone cannot attest to a killed worker's disposal.
        # The worker or the orphan reaper must remove its copy first.
        from nika.benchmark_engine.client import cleanup_sandbox
        from nika.firecracker.trial import require_trial_disposed
        from nika.workflows.benchmark.trial_record import stamp_trial_status

        require_trial_disposed(session_id)
        cleanup_sandbox(
            TrialHandle(
                session_id=session_id,
                trial_dir=str(trial_dir),
                agent_session_id=agent_session_id,
            )
        )
        stamp_trial_status(
            str(trial_dir),
            status,
            expected_session_id=session_id,
            expected_agent_session_id=agent_session_id,
            expected_created_at=created_at,
        )
        return True
    from nika.workflows.benchmark.trial_record import stop_trial

    path = Path(str(trial_dir)).resolve()
    with ExitStack() as stack:
        if engine.get("remote"):
            from nika.benchmark_engine.lab_host import lab_host_engine
            from nika.remote.config import load_remote_config

            # Never send the configured lab token to a URL chosen by a run file.
            if engine["remote"] != load_remote_config().base_url:
                raise EngineUnsupported(
                    "Close the trial on the original NIKA Remote lab host"
                )
            client, _ = stack.enter_context(
                lab_host_engine(
                    {
                        "image": engine["image"],
                        "api": {"version": engine_api_version(engine)},
                    },
                    release=str(engine.get("release") or "recorded"),
                    results_root=path.parent.parent,
                )
            )
            client.api_version = engine_api_version(engine)
        else:
            client = stack.enter_context(recorded_trial_engine(engine, path))
        try:
            stop_trial(
                client,
                TrialHandle(
                    session_id=session_id,
                    trial_dir=str(path),
                    agent_session_id=agent_session_id,
                ),
                status=status,
                created_at=created_at,
            )
        except TrialAbsent:
            pass  # Already removed by the engine.

    return True


def run_oracle(
    container: EngineContainer,
    *,
    handle: TrialHandle,
    attempt: str | None = None,
    api_version: int = API_VERSION,
    diagnosis_ready: Callable[[], None] | None,
    task_description: str,
    access: AgentAccess | None,
    check_fault_presence: bool,
    model: str,
    max_steps: int,
    reasoning_effort: str | None,
    stream_output: bool,
    timeout_sec: int,
    tool_call_limits: Mapping[str, int] | None,
) -> None:
    """Run this release's trusted reference solver against its own gateway."""
    from nika.run_config.loader import get_run_config
    from nika.utils.errors import AgentTimeoutError

    scheduled = diagnosis_ready is not None
    settings: dict[str, Any] = {"type": "oracle", "timeout_sec": timeout_sec}
    if tool_call_limits:
        settings["tool_call_limits"] = dict(tool_call_limits)
    request = {
        "base_url": container.base_url,
        "api_version": api_version,
        "token": container.token,
        "attempt": attempt,
        "config": {
            "agent": settings,
            "nika": {
                "mcp": {"read_timeout_sec": get_run_config().nika.mcp.read_timeout_sec}
            },
        },
        "session_id": handle.session_id,
        "schedule": handle.model_dump(mode="json") if scheduled else None,
        "task_description": task_description,
        "access": access.model_dump(mode="json") if access is not None else None,
        "check_fault_presence": check_fault_presence,
        "model": model,
        "max_steps": max_steps,
        "reasoning_effort": reasoning_effort,
        "stream_output": stream_output,
    }
    # docker exec bypasses the entrypoint that sets up the service user.
    # Keep the same identity for shared state, logs and submission files.
    worker = Path(__file__).with_name("_oracle_worker.py").read_text(encoding="utf-8")
    command = [
        "docker",
        "exec",
        "--interactive",
        "--user",
        str(os.getuid()),
        "--env",
        f"{ENV_ENGINE_TOKEN}=",
        container.container_id,
        "python",
        "-I",
        "-u",
        "-c",
        worker,
    ]
    reply_timeout: float | None = (
        float(timeout_sec) + _ORACLE_REPLY_GRACE_SEC if timeout_sec > 0 else None
    )
    handshake_timeout: float | None = (
        min(_ORACLE_HANDSHAKE_TIMEOUT_SEC, reply_timeout)
        if scheduled and reply_timeout is not None
        else (_ORACLE_HANDSHAKE_TIMEOUT_SEC if scheduled else reply_timeout)
    )
    failure: _OracleFailure | None = None
    try:
        with subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            start_new_session=True,
        ) as process:
            assert process.stdin is not None and process.stdout is not None
            reader = _BoundedLineReader(process.stdout)
            try:
                # Send secrets and task data only on stdin. Keeping it open
                # lets the worker detect an interrupted or killed frontend.
                handshake_timeout = _send_frame(
                    process.stdin,
                    json.dumps(request).encode() + b"\n",
                    handshake_timeout,
                )
                response = reader.readline(
                    handshake_timeout,
                    phase="readiness" if scheduled else "reply",
                )
                ready = response == b"ready\n"
                if diagnosis_ready is not None and ready:
                    # Start the timeline only when the gateway and solver
                    # are ready. The worker observes progress on the engine.
                    diagnosis_ready()
                    reply_timeout = _send_frame(process.stdin, b"1", reply_timeout)
                    response = reader.readline(reply_timeout, phase="reply")
                # Parse first. A worker that sent a bad frame can still
                # be blocked waiting for a release from the frontend.
                if response:
                    try:
                        failure = _ORACLE_REPLY.validate_json(response)
                    except ValidationError:
                        raise EngineError("Invalid Oracle worker reply") from None
                    if scheduled and not ready and failure is None:
                        raise EngineError("Oracle completed before diagnosis release")
                # Closing stdin early interrupts a healthy worker. Give it
                # time to exit, but never wait indefinitely for EOF.
                try:
                    status = process.wait(timeout=_ORACLE_EXIT_TIMEOUT_SEC)
                except subprocess.TimeoutExpired:
                    raise EngineError(
                        "Oracle worker did not exit after replying"
                    ) from None
            finally:
                with suppress(BrokenPipeError, OSError):
                    process.stdin.close()
                # Extra output after the final reply can fill the pipe.
                with suppress(OSError):
                    process.stdout.close()
                if process.poll() is None:
                    try:
                        process.wait(timeout=_ORACLE_EXIT_TIMEOUT_SEC)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
    except OSError as exc:
        raise EngineError(f"Cannot run the engine's Oracle worker: {exc}") from exc
    if status:
        raise EngineError(f"Engine Oracle worker exited with status {status}")
    if not response:
        raise EngineError("Missing engine Oracle worker reply")
    if failure is None:
        return
    if failure.error_type == "AgentTimeoutError":
        raise AgentTimeoutError(failure.message)
    if failure.error_type == "TimeoutError":
        raise TimeoutError(failure.message)
    if failure.outcome:
        raise EngineError(failure.message, outcome=failure.outcome)
    raise RuntimeError(failure.message)
