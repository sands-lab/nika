"""Benchmark engine: the half of a benchmark release that stays pinned (contract B)."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path
from typing import Any

from nika.benchmark_engine.client import EngineClient
from nika.benchmark_engine.container import ENV_ENGINE_TOKEN
from nika.benchmark_engine.protocol import LifecycleProtocol

_active: LifecycleProtocol | None = None
# How spawned trial workers of a run reach its benchmark engine container.
ENV_ENGINE_URL = "NIKA_ENGINE_URL"
# Set with ENV_ENGINE_URL when the engine runs on a NIKA Remote lab host.
ENV_ENGINE_LAB_HOST_ID = "NIKA_ENGINE_LAB_HOST_ID"
# Set by ``nika engine serve``: the process runs environments, never agents.
ENV_ENGINE_SERVER = "NIKA_ENGINE_SERVER"


def is_engine_server() -> bool:
    """True inside a benchmark engine container's service."""
    return os.environ.get(ENV_ENGINE_SERVER) == "1"


@cache
def _in_process() -> LifecycleProtocol:
    from nika.benchmark_engine.engine import BenchmarkEngine

    return BenchmarkEngine()


def benchmark_engine() -> LifecycleProtocol:
    """Return the lifecycle protocol that runs trials.

    That is the run's benchmark engine container when its release pins one,
    and otherwise the current NIKA's engine, called in process.
    """
    if _active is not None:
        return _active
    url = os.environ.get(ENV_ENGINE_URL)
    if url:
        return _client(
            url,
            os.environ.get(ENV_ENGINE_TOKEN, ""),
            os.environ.get(ENV_ENGINE_LAB_HOST_ID, ""),
        )
    return _in_process()


@cache
def _client(url: str, token: str, lab_host_id: str = "") -> LifecycleProtocol:
    if lab_host_id:
        from nika.benchmark_engine.lab_host import LabHostEngineClient
        from nika.remote.client import RemoteClient

        return LabHostEngineClient(RemoteClient(), lab_host_id, token=token)
    return EngineClient(url, token=token)


@cache
def engine_checks_fault_presence(
    engine: LifecycleProtocol, release: str | None = None
) -> bool:
    """True when *engine* logs its trials' fault-presence reads itself.

    The in-process engine always does. The frontend reads the fault through
    ``fault_check`` for an engine container whose ``describe`` omits it.
    """
    if not isinstance(engine, EngineClient):
        return True
    return engine.describe(release).presence_checks


@contextmanager
def use_engine(engine: LifecycleProtocol) -> Iterator[LifecycleProtocol]:
    """Make *engine* the one ``benchmark_engine`` returns, for one run."""
    global _active
    previous, _active = _active, engine
    try:
        yield engine
    finally:
        _active = previous


class EngineUnsupported(RuntimeError):
    """This run's execution settings cannot use a benchmark engine container."""


@contextmanager
def release_engine_client(
    pinned: dict[str, Any], *, results_root: Path, name: str
) -> Iterator[tuple[EngineClient, str]]:
    """Connect to the pinned engine for a release operation."""
    from nika.benchmark_engine.container import engine_container, resolve_engine_image

    image = resolve_engine_image(pinned)
    with engine_container(image, run_id=name, results_root=results_root) as container:
        yield (
            EngineClient(container.base_url, token=container.token),
            container.image_id,
        )


@contextmanager
def release_engine(
    pinned: dict[str, Any] | None,
    *,
    results_root: Path,
    name: str,
    images: list[str] | None = None,
    split: str = "test",
) -> Iterator[dict[str, Any] | None]:
    """Run a release on the benchmark engine its manifest pins, if any.

    *pinned* is the manifest's ``engine`` block. While the context is open, a
    container built from ``engine.tag`` serves the run, on the NIKA Remote lab
    host when remote mode is on, which also gets the lab *images*. Yields the
    engine's ``tag`` and ``image`` (and the lab host's ``remote`` URL) for the
    run's provenance, or ``None`` when the current NIKA's engine runs the
    release in process. Firecracker uses this context only for preflight.
    """
    if pinned is None:
        yield None
        return
    from nika.firecracker.config import firecracker_enabled
    from nika.remote.config import is_remote_enabled, load_remote_config

    if firecracker_enabled():
        from nika.firecracker.config import firecracker_settings

        if is_remote_enabled():
            raise EngineUnsupported(
                "Choose either Firecracker or a NIKA Remote lab host."
            )
        if firecracker_settings().case_images:
            raise EngineUnsupported(
                "Pinned engines deploy each trial. Set nika.execution.firecracker.case_images to false."
            )
        from nika.firecracker.engine import preflight_vm

        with preflight_vm(pinned, name, split, images or [], results_root) as lab:
            yield {
                "tag": pinned.get("tag"),
                "image": lab.params["engine"]["image"],
                "firecracker": True,
            }
        return
    exported: dict[str, str] = {}
    recorded: dict[str, Any] = {"tag": pinned.get("tag")}
    with ExitStack() as stack:
        if is_remote_enabled():
            from nika.benchmark_engine.lab_host import lab_host_engine

            client, image = stack.enter_context(
                lab_host_engine(
                    pinned,
                    release=name,
                    results_root=results_root,
                    images=images or [],
                )
            )
            exported[ENV_ENGINE_LAB_HOST_ID] = client.engine_id
            recorded["remote"] = load_remote_config().base_url
        else:
            client, image = stack.enter_context(
                release_engine_client(pinned, results_root=results_root, name=name)
            )
        recorded["image"] = image
        exported |= {ENV_ENGINE_URL: client.base_url, ENV_ENGINE_TOKEN: client.token}
        previous = {key: os.environ.get(key) for key in exported}
        os.environ.update(exported)
        try:
            with use_engine(client):
                yield recorded
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def recorded_engine(trial_dir: str | Path) -> dict[str, Any] | None:
    """The pinned benchmark engine that ran the trial in *trial_dir*, if any.

    A run records the engine's ``tag`` and ``image`` in the provenance of the
    ``run.json`` next to its ``trials`` directory.
    """
    path = Path(trial_dir)
    if path.parent.name != "trials":
        return None
    for filename in ("run.json", "benchmark_job.json"):
        try:
            run = json.loads((path.parent.parent / filename).read_text("utf-8"))
        except FileNotFoundError:
            continue
        except ValueError as exc:
            raise EngineUnsupported(
                f"Cannot read engine provenance in {filename}: {exc}"
            ) from exc
        if not isinstance(run, dict):
            raise EngineUnsupported(f"Invalid run record in {filename}")
        if "provenance" in run or "provenance_history" in run:
            from nika.workflows.benchmark.provenance import pinned_run_engine

            try:
                return pinned_run_engine(run)
            except ValueError as exc:
                raise EngineUnsupported(f"{filename}: {exc}") from exc
    return None


@contextmanager
def recorded_trial_engine(
    engine: dict[str, Any], trial_dir: Path
) -> Iterator[LifecycleProtocol]:
    """Open the exact engine image recorded by the run."""
    from nika.benchmark_engine.container import (
        COMMIT_LABEL,
        _image_label,
        engine_container,
        image_id,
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
            f"Cannot access recorded engine image {image!r}: {exc}"
        ) from exc
    if not resolved:
        raise EngineUnsupported(
            f"Recorded benchmark engine image {image!r} is unavailable"
        )
    # Run records may come from another host. An unlabeled image must be an
    # explicit image override in a trusted local release before starting it.
    if not _image_label(resolved, COMMIT_LABEL):
        from nika.workflows.benchmark.release import list_releases, load_release

        version = engine.get("release")
        pinned = {}
        if version in list_releases():
            pinned = (
                load_release(version, read_tasks=False).manifest.get("engine") or {}
            )
        if not pinned.get("image") or image_id(pinned["image"]) != resolved:
            raise EngineUnsupported(
                f"Image {image} has no NIKA engine commit label and is not the "
                f"configured engine image for release {version!r}"
            )
    with engine_container(
        resolved, run_id="recorded", results_root=trial_dir.resolve().parent.parent
    ) as container:
        yield EngineClient(container.base_url, token=container.token)


def stop_recorded_trial(
    session_id: str, trial_dir: str | Path | None, *, status: str = "finished"
) -> bool:
    """Tear a trial down through the pinned benchmark engine that ran it.

    The engine container exits with its run, so this starts it again from
    the image the run recorded. Returns False when no pinned engine ran the
    trial, so the caller closes it in this process.
    """
    from nika.benchmark_engine.protocol import TrialHandle

    engine = recorded_engine(trial_dir) if trial_dir else None
    if engine is None:
        return False
    if engine.get("firecracker"):
        # The VM, including all engine sessions, is discarded by the worker
        # or reaped by the runner on resume. There is no host lab to close.
        from nika.benchmark_engine.client import _cleanup_sandbox
        from nika.workflows.benchmark.trial_record import stamp_trial_status

        _cleanup_sandbox(TrialHandle(session_id=session_id, trial_dir=str(trial_dir)))
        stamp_trial_status(str(trial_dir), status)
        return True
    from nika.workflows.benchmark.trial_record import stop_trial

    path = Path(str(trial_dir)).resolve()
    with ExitStack() as stack:
        if engine.get("remote"):
            from nika.benchmark_engine.lab_host import lab_host_engine
            from nika.remote.client import RemoteClient
            from nika.remote.config import RemoteConfig, remote_token

            # The run's lab host keeps the image the run recorded.
            client, _ = stack.enter_context(
                lab_host_engine(
                    {"image": engine["image"]},
                    release=str(engine.get("release") or "recorded"),
                    results_root=path.parent.parent,
                    remote=RemoteClient(
                        RemoteConfig(
                            enabled=True,
                            url=str(engine["remote"]),
                            artifact_root="",
                            token=remote_token(),
                        )
                    ),
                )
            )
        else:
            client = stack.enter_context(recorded_trial_engine(engine, path))
        try:
            stop_trial(
                client,
                TrialHandle(session_id=session_id, trial_dir=str(path)),
                status=status,
            )
        except FileNotFoundError:
            pass  # Already removed by the engine.

    return True
