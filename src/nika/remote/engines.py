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
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from nika.benchmark_engine.client import EngineClient
from nika.benchmark_engine.container import (
    COMMIT_LABEL,
    EngineContainer,
    EngineContainerError,
    engine_image_commit,
    prepare_engine_images,
    remove_engine_container,
    resolve_engine_image,
    starting_engine_container,
    wait_engine_ready,
)
from nika.benchmark_engine.fence import EngineFence
from nika.benchmark_engine.fence import (
    TrialReservation as _TrialReservation,
)
from nika.engine_protocol import API_VERSION
from nika.remote.protocol import EngineStartRequest, EngineStartResponse
from nika.utils.errors import NikaEngineError

logger = logging.getLogger("nika.remote")

# The agent host renews the lease every 30 seconds; a lease outlives a
# restarted frontend process and short network outages.
LEASE_SEC = 300.0
_SWEEP_SEC = 10.0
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


class EngineNotFound(NikaEngineError, LookupError):
    """No running engine has this ID on this lab host."""

    http_status = 404


class EngineConflictError(NikaEngineError, RuntimeError):
    """A staging directory is still draining from another stopping engine."""

    http_status = 409


def _normalize_path(path: Path) -> Path:
    return Path(os.path.normpath(path.resolve(strict=False)))


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def agent_results_root(raw: str) -> Path:
    """Validate the agent host's results folder that the engine sees."""
    from nika.config import cache_dir, clab_runtime_root, runtime_dir

    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or path == Path("/"):
        raise ValueError(f"results_root must be an absolute folder, got {raw!r}")
    path = Path(os.path.normpath(path))
    mounted = [runtime_dir(), cache_dir(), clab_runtime_root() or Path("/tmp/labs")]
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
    if not engine_image_commit(image):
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
    # Finalized per-trial artifact snapshots served after settle so a delayed
    # final pull never reads a path wiped or reused by a later attempt.
    _final_snapshots: dict[str, Path] = field(default_factory=dict, repr=False)

    snapshots: dict[tuple[str, str], Path] = field(default_factory=dict)
    retry_drain: bool = False
    retry_abort: bool = False
    fence: EngineFence | None = None
    shutdown_lock: threading.Lock = field(default_factory=threading.Lock)
    api_version: int | None = None

    def client(self) -> EngineClient:
        return EngineClient(
            self.container.base_url,
            token=self.container.token,
            api_version=self.fence.api_version
            if self.fence
            else self.api_version or API_VERSION,
        )

    def _staging_path(self, trial_dir: str) -> Path:
        """This host's live staging copy of the agent host's *trial_dir*."""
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

    def local_path(self, trial_dir: str) -> Path:
        """This host's copy of the agent host's *trial_dir* (or its final snapshot)."""
        live = self._staging_path(trial_dir)
        norm_dir = str(Path(os.path.normpath(trial_dir)))
        snapshot = self._final_snapshots.get(norm_dir)
        if snapshot is not None:
            return snapshot
        return live


class EngineHost:
    """The benchmark engine containers this daemon runs, by engine ID."""

    def __init__(
        self, *, lease_sec: float = LEASE_SEC, staging_root: Path | None = None
    ) -> None:
        self.lease_sec = lease_sec
        self._staging_root = staging_root
        self._engines: dict[str, HostedEngine] = {}
        # Engines removed from _engines whose shutdown/cleanup has not settled.
        self._draining: dict[str, HostedEngine] = {}
        # Normalized trial staging paths reserved independently of _engines.
        self._reserved_trials: dict[Path, _TrialReservation] = {}
        self._lock = threading.RLock()
        self._sweeper: threading.Thread | None = None

    def staging_root(self) -> Path:
        if self._staging_root is None:
            from nika.config import resolve_results_root

            self._staging_root = resolve_results_root() / "remote-engines"
        return self._staging_root

    def _draining_conflict_locked(
        self, norm_staging: Path, results_root: Path
    ) -> str | None:
        for other in self._draining.values():
            if _overlaps(_normalize_path(other.staging), norm_staging):
                return (
                    f"Staging directory for {results_root} is still draining from "
                    f"stopping engine {other.engine_id}. Wait until shutdown "
                    "settles, then retry."
                )
        for reserved_path, res in self._reserved_trials.items():
            if res.draining and _overlaps(reserved_path, norm_staging):
                return (
                    f"Staging directory for {results_root} is still draining from "
                    f"stopping engine {res.engine_id}. Wait until shutdown "
                    "settles, then retry."
                )
        return None

    def start(self, request: EngineStartRequest) -> EngineStartResponse:
        from nika.release.provenance import engine_api_version

        api_version = (
            engine_api_version(request.engine) if "api" in request.engine else None
        )
        results_root = agent_results_root(request.results_root)
        # A resumed run gets the same folder, with the trials it already has.
        digest = hashlib.sha256(str(results_root).encode()).hexdigest()[:16]
        staging = self.staging_root() / digest
        norm_staging = _normalize_path(staging)
        with self._lock:
            # A previous startup may have failed to launch its cleanup thread.
            if self._sweeper is None and any(
                h.retry_drain for h in self._draining.values()
            ):
                self._ensure_sweeper_locked()
            conflict = self._draining_conflict_locked(norm_staging, results_root)
            if conflict is not None:
                raise EngineConflictError(conflict)
        image = engine_image(request.engine)
        staging.mkdir(parents=True, exist_ok=True)
        stack = ExitStack()
        hosted = None
        try:
            container = stack.enter_context(
                starting_engine_container(
                    image,
                    run_id=re.sub(r"[^A-Za-z0-9_.-]", "-", request.release)[:64],
                    results_root=staging,
                    results_path=results_root,
                )
            )
            hosted = HostedEngine(
                engine_id=secrets.token_hex(8),
                api_version=api_version,
                container=container,
                results_root=results_root,
                staging=staging,
                stack=stack,
                deadline=0,  # The lease starts after image preparation.
            )
            wait_engine_ready(container)
            if request.images:
                # Only an explicit current checkout may use the daemon's recipes.
                if request.engine == {"tag": "HEAD"}:
                    from nika.release.catalog import read_git_commit

                    commit, dirty = read_git_commit()
                else:
                    commit, dirty = None, False
                if (
                    commit
                    and not dirty
                    and commit == engine_image_commit(container.image_id)
                ):
                    from nika.net_env.utils.kathara.docker_files.docker_images import (
                        ensure_nika_docker_images,
                    )

                    ensure_nika_docker_images(list(request.images))
                else:
                    prepare_engine_images(container, list(request.images))
            with self._lock:
                conflict = self._draining_conflict_locked(norm_staging, results_root)
                if conflict is not None:
                    raise EngineConflictError(conflict)
                self._ensure_sweeper_locked()
                hosted.deadline = time.monotonic() + self.lease_sec
                self._engines[hosted.engine_id] = hosted
        except BaseException as startup_error:
            if hosted is None:
                stack.close()
                raise
            with self._lock:
                self._engines.pop(hosted.engine_id, None)
                self._begin_drain_locked(hosted)
            try:
                self._shut_down(hosted, reason="engine startup failed")
            except Exception as cleanup_error:
                try:
                    with self._lock:
                        self._ensure_sweeper_locked()
                except RuntimeError as error:
                    startup_error.add_note(
                        f"Could not schedule engine cleanup: {error}"
                    )
                raise startup_error from cleanup_error
            raise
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

    @staticmethod
    def _parse_start_trial(body: bytes) -> tuple[str, str] | None:
        try:
            request = json.loads(body or b"{}").get("request") or {}
        except (ValueError, AttributeError):
            return None
        session_id, trial_dir = request.get("session_id"), request.get("trial_dir")
        if not (isinstance(session_id, str) and isinstance(trial_dir, str)):
            return None
        return session_id, trial_dir

    def forward(
        self, engine_id: str, path: str, body: bytes, engine_token: str
    ) -> tuple[int, bytes]:
        """Send one lifecycle request to the engine; return its status and body."""
        with self._lock:
            fence = self._fence(self.get(engine_id))
        return fence.forward(path, body, engine_token)

    def _fence(self, hosted: HostedEngine) -> EngineFence:
        if hosted.fence is None:
            hosted.fence = EngineFence(
                hosted.container.base_url,
                token=hosted.container.token,
                api_version=hosted.api_version or API_VERSION,
                lock=self._lock,
                reserve=lambda body: self._track(hosted, body),
                settle=lambda raw, generation: self._settle(hosted, raw, generation),
                release=lambda sid, directory: self._release_unstarted(
                    hosted, sid, directory
                ),
            )
            # Restored VM clients supply only the image at startup. Bind once
            # under the fence lock on their first authenticated request.
            hosted.fence._select_version = hosted.api_version is None
        return hosted.fence

    def _reservation(
        self, hosted: HostedEngine, sid: str | None
    ) -> _TrialReservation | None:
        return self._fence(hosted).trials.get(sid) if sid else None

    def read_trial(self, engine_id: str, directory: str, agent: str | None, reader):
        """Read a trial without holding up the host's other trials."""
        source = self._trial_source(engine_id, directory, agent)
        while True:
            try:
                result = reader(source)
            except OSError:
                current = self._trial_source(engine_id, directory, agent)
                if current == source:
                    raise
            else:
                current = self._trial_source(engine_id, directory, agent)
                if current == source:
                    return result
            # The trial moved to its snapshot during the read.
            source = current

    def _trial_source(self, engine_id: str, directory: str, agent: str | None) -> Path:
        with self._lock:
            hosted = self.get(engine_id)
            if agent:
                snapshot = hosted.snapshots.get((directory, agent))
                if snapshot:
                    return snapshot
                if not any(
                    res.engine_id == engine_id
                    and res.trial_dir == directory
                    and res.agent == agent
                    for res in self._reserved_trials.values()
                ):
                    raise FileNotFoundError("Trial generation unavailable")
            return hosted.local_path(directory)

    def _release_unstarted(
        self, hosted: HostedEngine, session_id: str, trial_dir: str
    ) -> None:
        with self._lock:
            if hosted.trials.get(session_id) != trial_dir:
                return
            hosted.trials.pop(session_id, None)
            try:
                norm_staged = _normalize_path(hosted._staging_path(trial_dir))
            except ValueError:
                return
            existing = self._reserved_trials.get(norm_staged)
            if (
                existing is not None
                and existing.engine_id == hosted.engine_id
                and existing.session_id == session_id
                and not existing.draining
            ):
                self._reserved_trials.pop(norm_staged, None)

    def _track(self, hosted: HostedEngine, body: bytes) -> str | None:
        """Record a trial that starts; return why it cannot start, if so."""
        parsed = self._parse_start_trial(body)
        if parsed is None:
            return None
        session_id, trial_dir = parsed
        stale_snapshot: Path | None = None
        with self._lock:
            if self._engines.get(hosted.engine_id) is not hosted:
                raise EngineNotFound(
                    f"Benchmark engine {hosted.engine_id!r} is not running"
                )
            existing = self._reservation(hosted, session_id)
            if existing and (
                existing.settling
                or existing.draining
                or existing.stopping
                or existing.trial_dir != trial_dir
            ):
                return "Trial is settling or still draining"
            if hosted.trials.get(session_id) == trial_dir:
                return None  # The agent host resent this start.
            try:
                staged = hosted._staging_path(trial_dir)
            except ValueError:
                return "Invalid staging directory"
            norm_staged = _normalize_path(staged)
            norm_root = _normalize_path(hosted.staging)
            for draining in self._draining.values():
                draining_root = _normalize_path(draining.staging)
                if _overlaps(draining_root, norm_staged) or _overlaps(
                    draining_root, norm_root
                ):
                    return (
                        f"Trial folder {trial_dir} is still draining from "
                        f"stopping engine {draining.engine_id} on this lab host. "
                        "Wait until shutdown settles, then retry."
                    )
            for reserved_path, res in self._reserved_trials.items():
                if not _overlaps(reserved_path, norm_staged):
                    continue
                if (
                    res.engine_id == hosted.engine_id
                    and res.session_id == session_id
                    and not res.draining
                ):
                    continue
                if res.draining:
                    return (
                        f"Trial folder {trial_dir} is still draining from "
                        f"stopping engine {res.engine_id} on this lab host. "
                        "Wait until shutdown settles, then retry."
                    )
                return (
                    f"Trial folder {trial_dir} still belongs to an "
                    "open trial on this lab host, for example of a "
                    "run that has not stopped yet. Wait until that "
                    "trial stops, then retry."
                )
            graders_to_evict: list[tuple[EngineFence, str]] = []
            for other in (*self._engines.values(), *self._draining.values()):
                if other.fence:
                    for grader in tuple(other.fence.graders.values()):
                        graded = _normalize_path(other._staging_path(grader.trial_dir))
                        if _overlaps(graded, norm_staged):
                            if grader.in_flight_ops:
                                return "Grading in progress"
                            graders_to_evict.append((other.fence, grader.session_id))
                for other_sid, open_dir in other.trials.items():
                    if other.engine_id == hosted.engine_id and other_sid == session_id:
                        continue
                    try:
                        other_staged = _normalize_path(other._staging_path(open_dir))
                    except ValueError:
                        continue
                    if _overlaps(other_staged, norm_staged):
                        if other.engine_id in self._draining:
                            return (
                                f"Trial folder {trial_dir} is still draining from "
                                f"stopping engine {other.engine_id} on this lab host. "
                                "Wait until shutdown settles, then retry."
                            )
                        return (
                            f"Trial folder {trial_dir} still belongs to an "
                            "open trial on this lab host, for example of a "
                            "run that has not stopped yet. Wait until that "
                            "trial stops, then retry."
                        )
            reservation = _TrialReservation(
                engine_id=hosted.engine_id,
                session_id=session_id,
                trial_dir=trial_dir,
            )
            self._reserved_trials[norm_staged] = reservation
            # A new attempt starts in an empty folder, as on the agent host,
            # where a rerun removes the previous attempt's folder. Otherwise
            # its old files would be copied back with this one.
            try:
                shutil.rmtree(staged)
            except FileNotFoundError:
                pass
            except BaseException:
                self._reserved_trials.pop(norm_staged, None)
                raise
            for fence, grader_sid in graders_to_evict:
                fence.graders.pop(grader_sid, None)
            norm_dir = str(Path(os.path.normpath(trial_dir)))
            stale_snapshot = hosted._final_snapshots.pop(norm_dir, None)
            self._fence(hosted).trials[session_id] = reservation
            hosted.trials[session_id] = trial_dir
        if (
            stale_snapshot is not None
            and stale_snapshot not in hosted.snapshots.values()
        ):
            shutil.rmtree(stale_snapshot, ignore_errors=True)
        return None

    def _snapshot_final_dir(self, hosted: HostedEngine, staged: Path) -> Path | None:
        if not staged.is_dir():
            return None
        root = self.staging_root() / ".finalized"
        root.mkdir(parents=True, exist_ok=True)
        snapshot_dir = root / f"{hosted.engine_id}-{secrets.token_hex(6)}"
        try:
            shutil.copytree(staged, snapshot_dir, symlinks=True)
        except BaseException:
            shutil.rmtree(snapshot_dir, ignore_errors=True)
            raise
        return snapshot_dir

    def _settle(
        self,
        hosted: HostedEngine,
        raw: bytes,
        generation: _TrialReservation | None = None,
    ) -> None:
        try:
            status = json.loads(raw).get("result") or {}
        except (ValueError, AttributeError):
            return
        if generation is not None:
            with self._lock:
                if (
                    self._reservation(hosted, status.get("session_id"))
                    is not generation
                ):
                    return
                generation.agent = (status.get("handle") or {}).get(
                    "agent_session_id"
                ) or generation.agent
        if status.get("state") != "stopped":
            return
        session_id = str(status.get("session_id"))
        staged: Path | None = None
        norm_staged: Path | None = None
        trial_dir: str | None = None
        with self._lock:
            if (
                generation is not None
                and self._reservation(hosted, session_id) is not generation
            ):
                return
            if generation and generation.busy:
                generation.stopped = raw
                return
            trial_dir = hosted.trials.get(session_id)
            if trial_dir is None:
                return
            try:
                staged = hosted._staging_path(trial_dir)
                norm_staged = _normalize_path(staged)
            except ValueError:
                staged = None
                norm_staged = None
            if norm_staged is not None:
                res = self._reserved_trials.get(norm_staged)
                if res is not None and res.settling:
                    return
                if res is None:
                    res = _TrialReservation(
                        engine_id=hosted.engine_id,
                        session_id=session_id,
                        trial_dir=trial_dir,
                    )
                    self._reserved_trials[norm_staged] = res
                res.draining = True
                res.settling = True
        snapshot_dir: Path | None = None
        old_snapshot: Path | None = None
        discard_new = False
        try:
            if staged is not None:
                snapshot_dir = self._snapshot_final_dir(hosted, staged)
        except BaseException:
            with self._lock:
                if (
                    norm_staged
                    and (pending := self._reserved_trials.get(norm_staged))
                    and (generation is None or pending is generation)
                ):
                    pending.settling = False
            raise
        else:
            with self._lock:
                if (
                    generation is not None
                    and self._reservation(hosted, session_id) is not generation
                ):
                    if snapshot_dir:
                        shutil.rmtree(snapshot_dir, ignore_errors=True)
                    return
                if hosted.trials.get(session_id) == trial_dir:
                    hosted.trials.pop(session_id, None)
                    if current := self._reservation(hosted, session_id):
                        self._fence(hosted).retire(current)
                if snapshot_dir is not None and trial_dir is not None:
                    if self._engines.get(hosted.engine_id) is hosted:
                        norm_dir = str(Path(os.path.normpath(trial_dir)))
                        old_snapshot = hosted._final_snapshots.get(norm_dir)
                        hosted._final_snapshots[norm_dir] = snapshot_dir
                        if generation and generation.agent:
                            hosted.snapshots[trial_dir, generation.agent] = snapshot_dir
                    else:
                        discard_new = True
                if norm_staged is not None:
                    res = self._reserved_trials.get(norm_staged)
                    if (
                        res is not None
                        and res.engine_id == hosted.engine_id
                        and res.session_id == session_id
                        and hosted.engine_id not in self._draining
                    ):
                        self._reserved_trials.pop(norm_staged, None)
        if old_snapshot is not None and old_snapshot not in hosted.snapshots.values():
            shutil.rmtree(old_snapshot, ignore_errors=True)
        if discard_new and snapshot_dir is not None:
            shutil.rmtree(snapshot_dir, ignore_errors=True)

    def _begin_drain_locked(self, hosted: HostedEngine) -> None:
        self._draining[hosted.engine_id] = hosted
        if hosted.fence:
            for grader in hosted.fence.graders.values():
                grader.draining = True
        for session_id, trial_dir in hosted.trials.items():
            try:
                norm_staged = _normalize_path(hosted._staging_path(trial_dir))
            except ValueError:
                continue
            existing = self._reserved_trials.get(norm_staged)
            if (
                existing is not None
                and existing.engine_id == hosted.engine_id
                and existing.session_id == session_id
            ):
                existing.draining = True
            elif existing is None:
                reservation = _TrialReservation(
                    engine_id=hosted.engine_id,
                    session_id=session_id,
                    trial_dir=trial_dir,
                    draining=True,
                )
                self._reserved_trials[norm_staged] = reservation
                self._fence(hosted).trials[session_id] = reservation

    def stop(
        self, engine_id: str, *, reason: str = "stopped by the agent host"
    ) -> None:
        """Abort the engine's open trials, then stop its container."""
        with self._lock:
            hosted = self._engines.pop(engine_id, None)
            if hosted is not None:
                self._begin_drain_locked(hosted)
            elif engine_id in self._draining and (
                self._draining[engine_id].retry_drain
                or self._draining[engine_id].retry_abort
            ):
                hosted = self._draining[engine_id]
        if hosted is None:
            raise EngineNotFound(f"Benchmark engine {engine_id!r} is not running")
        self._shut_down(hosted, reason=reason)

    def stop_all(self) -> None:
        with self._lock:
            for hosted in self._engines.values():
                self._begin_drain_locked(hosted)
            self._engines.clear()
            engines = list(self._draining.values())
        errors = []
        for hosted in engines:
            try:
                self._shut_down(hosted, reason="NIKA Remote is shutting down")
            except Exception as exc:  # noqa: BLE001 - Drain siblings before reporting failures.
                errors.append(exc)
        if errors:
            raise ExceptionGroup("Engine shutdown failures", errors)

    def sweep(self, now: float | None = None) -> list[str]:
        """Expire leases and retry failed drains. Return the selected engine IDs."""
        now = time.monotonic() if now is None else now
        with self._lock:
            expired = [e for e in self._engines.values() if e.deadline <= now]
            for hosted in expired:
                del self._engines[hosted.engine_id]
                self._begin_drain_locked(hosted)
            expired.extend(
                h
                for h in self._draining.values()
                if (h.retry_abort or h.retry_drain) and not h.shutdown_lock.locked()
            )
        errors = []
        for hosted in expired:
            worker = threading.Thread(
                target=self._shut_down,
                args=(hosted,),
                kwargs={"reason": "the agent host's lease expired"},
                name=f"engine-stop-{hosted.engine_id}",
                daemon=True,
            )
            try:
                worker.start()
            except RuntimeError:
                try:
                    self._shut_down(hosted, reason="Lease worker unavailable")
                except Exception as exc:  # noqa: BLE001 - Drain every expired sibling.
                    errors.append(exc)
        if errors:
            raise ExceptionGroup("Expired engine shutdown failures", errors)
        return [hosted.engine_id for hosted in expired]

    def _ensure_sweeper_locked(self) -> None:
        if self._sweeper is None:
            sweeper = threading.Thread(
                target=self._sweep_leases, name="engine-leases", daemon=True
            )
            sweeper.start()
            self._sweeper = sweeper

    def _sweep_leases(self) -> None:
        while True:
            time.sleep(_SWEEP_SEC)
            with self._lock:
                if not self._engines and not self._draining:
                    self._sweeper = None
                    return
            try:
                self.sweep()
            except Exception:
                logger.exception("engine lease sweep failed")

    def _shut_down(self, hosted: HostedEngine, *, reason: str) -> None:
        with hosted.shutdown_lock:
            with self._lock:
                if self._draining.get(hosted.engine_id) is not hosted:
                    return
            if hosted.retry_drain:
                remove_engine_container(hosted.container.container_id)
            else:
                self._abort(hosted, reason)
            with self._lock:
                snapshots = set(hosted._final_snapshots.values()) | set(
                    hosted.snapshots.values()
                )
                hosted.snapshots.clear()
                hosted._final_snapshots.clear()
                hosted.trials.clear()
                self._fence(hosted).trials.clear()
                self._draining.pop(hosted.engine_id, None)
                for path in [
                    path
                    for path, res in self._reserved_trials.items()
                    if res.engine_id == hosted.engine_id
                ]:
                    self._reserved_trials.pop(path, None)
            for snapshot in snapshots:
                shutil.rmtree(snapshot, ignore_errors=True)

    def _abort(self, hosted: HostedEngine, reason: str):
        with self._lock:
            trials = dict(hosted.trials)
            fence = self._fence(hosted)
            recovery_in_flight = bool(fence.unreserved_stops)
            grading = any(g.in_flight_ops for g in fence.graders.values())
        logger.warning(
            "stopping engine %s (%s); aborting %d open trial(s)",
            hosted.engine_id,
            reason,
            len(trials),
        )
        client = hosted.client()
        errors = []
        if grading:
            errors.append(RuntimeError("Grading in progress"))
        if recovery_in_flight:
            errors.append(RuntimeError("Recovery stop unresolved"))
        for session_id in trials:
            try:
                with self._lock:
                    reservation = self._reservation(hosted, session_id)
                    if not reservation or reservation.busy:
                        raise RuntimeError("Lifecycle request unresolved")
                handle = reservation.resolve_handle(client)
                if handle is not None:
                    client.stop_engine_trial(handle, status="aborted")
            except Exception as error:  # noqa: BLE001 - retain the engine for recovery
                errors.append(error)
        if errors:
            hosted.retry_abort = True
            raise ExceptionGroup("Trial abort unresolved", errors)
        hosted.retry_abort = False
        try:
            hosted.stack.close()
        except BaseException:
            hosted.retry_drain = True
            raise
