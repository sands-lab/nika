"""Local workflow implementations that forward lab ops to a remote daemon."""

from __future__ import annotations

import json
import logging
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from nika.config import resolve_results_root
from nika.remote.artifacts import (
    LogProgress,
    append_missing_lines,
    artifact_owner,
    publish_files,
    unpack_session_dir,
)
from nika.remote.client import RemoteClient
from nika.remote.protocol import (
    FOLLOWED_LOGS,
    EnvStartRequest,
    FailureInjectRequest,
    SessionLogResponse,
)
from nika.utils.agent_session_id import make_agent_session_id
from nika.utils.logger import bind_session_dir, log_event
from nika.utils.session import (
    FRONTEND_TRIAL_RECORD,
    TRIAL_RECORD_KEY,
    Session,
    creating_frontend_trial,
    frontend_writes_record,
)
from nika.utils.session_artifacts import (
    SessionStatus,
    update_run_json,
    write_json_atomic,
)
from nika.utils.session_id import make_session_id
from nika.utils.session_store import SessionStore

logger = logging.getLogger("nika.remote")


# Session fields only the agent host knows; remote copies of the session must
# not drop them.
LOCAL_ONLY_KEYS = (
    "agent_type",
    "model",
    "llm_provider",
    "reasoning_effort",
    "max_tokens",
    "sampling",
    # The agent's sandbox runs on this host; session close removes it.
    "sandbox_backend",
    "sandbox_url",
    "sandbox_domain",
    "remote_clock_offset_sec",
    "firecracker",
    "benchmark_id",
    "benchmark_version",
    "benchmark_split",
    "benchmark_run_id",
    "benchmark_official",
    "benchmark_n_trials",
    "benchmark_fingerprint",
    "scoring_id",
    "nika_git_commit",
    "candidate_option_id",
    "trial_id",
    "trial_index",
    "case_key",
    TRIAL_RECORD_KEY,
)


def _pull_and_fix_local(
    client: RemoteClient,
    session_id: str,
    local_dir: str,
    *,
    expected: dict | None = None,
) -> None:
    """Fetch outside the store lock, then publish only to the original mirror."""
    store = SessionStore()
    try:
        original = store.get_session(session_id)
    except FileNotFoundError:
        original = None
    root = Path(local_dir)
    owner = artifact_owner(root)
    if expected is not None:
        if (
            not original
            or original.get("remote") is not True
            or any(original.get(k) != v for k, v in expected.items())
        ):
            return
        if not expected.get("agent_session_id"):
            return
        payload = client.session_artifacts(
            session_id, agent_session_id=expected["agent_session_id"]
        )
    else:
        payload = client.session_artifacts(session_id)
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        staged = unpack_session_dir(
            payload,
            temp,
            skip={"run.json"} if original and frontend_writes_record(original) else (),
        )
        _publish_mirror(store, session_id, local_dir, owner, original, staged)


def _publish_mirror(
    store: SessionStore, session_id: str, local_dir: str, owner, original, staged: Path
):
    with store.mutation_lock():
        if artifact_owner(Path(local_dir)) != owner:
            return
        try:
            meta = store.get_session(session_id)
        except FileNotFoundError:
            if original is None:
                publish_files(staged, Path(local_dir))
            return
        if (
            original is None
            or meta.get("remote") is not True
            or meta.get("session_id") != session_id
            or meta.get("remote") != original.get("remote")
            or meta.get("agent_session_id") != original.get("agent_session_id")
            or Path(meta["session_dir"]).resolve() != Path(local_dir).resolve()
        ):
            return
        frontend = frontend_writes_record(meta)
        publish_files(staged, Path(local_dir))
        if frontend:
            return
        run_path = Path(local_dir) / "run.json"
        if run_path.is_file():
            try:
                data = json.loads(run_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return
            local = {key: meta[key] for key in LOCAL_ONLY_KEYS if key in meta}
            local.update(session_dir=local_dir, remote=True)
            if any(data.get(key) != value for key, value in local.items()):
                write_json_atomic(run_path, {**data, **local})


def pull_session_artifacts(
    session_id: str, local_dir: str, *, client: RemoteClient | None = None
) -> None:
    """Download remote session artifacts and keep the local session_dir path."""
    _pull_and_fix_local(client or RemoteClient(), session_id, local_dir)


class _LogReader(Protocol):
    def read_log(
        self, session_id: str, name: str, offset: int, /
    ) -> SessionLogResponse: ...


class RemoteLogFollower:
    """Copy new lines of the remote session logs into the local mirror as they appear.

    Artifact pulls only run between workflow steps; following keeps
    ``nika.jsonl`` and ``messages.jsonl`` current while a remote step runs.
    Lines already present locally (written here or pulled before) are skipped,
    so later artifact pulls and this follower never duplicate a line.
    """

    def __init__(
        self,
        client: _LogReader,
        session_id: str,
        local_dir: str | Path,
        *,
        interval_sec: float = 1.0,
    ) -> None:
        self._client = client
        self._session_id = session_id
        self._dir = Path(local_dir)
        self._owner = artifact_owner(self._dir)
        self._interval = interval_sec
        self._offsets = dict.fromkeys(FOLLOWED_LOGS, 0)
        self._progress = {name: LogProgress() for name in FOLLOWED_LOGS}
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        # Agent-host minus lab-host wall clock, from the first answered read.
        self.clock_offset_sec: float | None = None

    def poll(self) -> None:
        with self._lock:
            self._poll()

    def _poll(self) -> None:
        for name in FOLLOWED_LOGS:
            sent = time.time()
            chunk = self._client.read_log(self._session_id, name, self._offsets[name])
            if self.clock_offset_sec is None:
                midpoint = (sent + time.time()) / 2
                self.clock_offset_sec = round(midpoint - chunk.server_time, 3)
            with SessionStore().mutation_lock():
                if (
                    self._stop.is_set() and threading.current_thread() is self._thread
                ) or artifact_owner(self._dir) != self._owner:
                    return
                if chunk.offset < self._offsets[name]:
                    # The remote reader restarted at zero after truncation.
                    self._progress[name] = LogProgress()
                append_missing_lines(self._dir / name, chunk.data, self._progress[name])
            self._offsets[name] = chunk.offset

    def _try_poll(self) -> None:
        # Best effort: the artifact pull after each step syncs the full logs.
        try:
            self.poll()
        except Exception:  # noqa: BLE001
            logger.debug("remote log follow failed", exc_info=True)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self._try_poll()

    def __enter__(self) -> RemoteLogFollower:
        self._thread = threading.Thread(
            target=self._run, name=f"remote-logs-{self._session_id}", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30.0)
        if self._thread is None or not self._thread.is_alive():
            self._try_poll()
        if (
            self.clock_offset_sec is not None
            and artifact_owner(self._dir) == self._owner
        ):
            _record_clock_offset(
                self._session_id, self.clock_offset_sec, local_dir=self._dir
            )


def _record_clock_offset(
    session_id: str, offset_sec: float, *, local_dir: str | Path | None = None
) -> None:
    """Store the agent-host minus lab-host clock offset on the local session.

    A benchmark trial records it in the frontend's ``run.json`` instead.
    """
    store = SessionStore()
    try:
        meta = store.get_session(session_id)
    except FileNotFoundError:
        return
    previous = meta.get("remote_clock_offset_sec")
    if frontend_writes_record(meta) and local_dir is not None:

        def stamp(run):
            if run.get("agent_session_id") == meta.get("agent_session_id"):
                run.update(remote_clock_offset_sec=offset_sec)
                return None
            return False

        with store.mutation_lock():
            update_run_json(local_dir, stamp)
    else:
        store.update_session(
            session_id,
            {
                "session_id": session_id,
                "agent_session_id": meta.get("agent_session_id"),
                "remote_clock_offset_sec": offset_sec,
            },
        )
    if previous is None:
        log_event(
            "remote_clock_offset",
            f"Agent-host minus lab-host clock: {offset_sec:+.1f}s; "
            'events with "origin": "remote" use the lab-host clock.',
            session_id=session_id,
            offset_sec=offset_sec,
        )


def follow_remote_logs(session_id: str, local_dir: str | Path) -> RemoteLogFollower:
    """Context manager that streams remote session logs during a remote step."""
    return RemoteLogFollower(RemoteClient(), session_id, local_dir)


def _mirror_session_locally(
    remote_session: dict[str, Any],
    *,
    client: RemoteClient,
    result_dir: str | Path | None,
    session_dir: str | Path | None,
    _conflict_handled: list[bool] | None = None,
) -> Session:
    """Create a local running-session mirror for a remote lab session."""
    session_id = str(remote_session["session_id"])
    if session_dir is not None:
        local_dir = str(Path(session_dir))
    else:
        local_dir = str(resolve_results_root(result_dir) / session_id)
    Path(local_dir).mkdir(parents=True, exist_ok=True)

    store = SessionStore()

    payload = dict(remote_session)
    payload["session_id"] = session_id
    payload["session_dir"] = local_dir
    payload["status"] = "running"
    payload["remote"] = True
    payload["remote_session_dir"] = remote_session.get("session_dir")
    if creating_frontend_trial():
        payload[TRIAL_RECORD_KEY] = FRONTEND_TRIAL_RECORD
    try:
        store.create_session(payload, exclusive=True)
    except FileExistsError as conflict:
        # The ID was claimed locally while the daemon was starting the lab.
        owner = payload.get("agent_session_id")
        try:
            if (
                owner
                and client.get_session(session_id).get("agent_session_id") == owner
            ):
                _close_owned(
                    client, session_id, owner, undeploy=not client.config.disposable_lab
                )
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask conflict
            conflict.add_note(f"Could not close conflicting remote lab: {exc}")
        if _conflict_handled is not None:
            _conflict_handled.append(True)
        raise

    session = Session()
    session.load_running_session(session_id=session_id)
    session._write_own_run_json(
        {k: v for k, v in session.__dict__.items() if k != "store"}
    )
    return session


_RemoteTransport = RemoteClient


def _close_owned(client: RemoteClient, sid: str, agent: str | None, **kwargs: Any):
    if agent and isinstance(client, _RemoteTransport):
        kwargs["agent_session_id"] = agent
    client.close_session(sid, **kwargs)


def _rollback_remote_acquisition(
    client: RemoteClient,
    remote_session: dict[str, Any],
    exc: BaseException,
    *,
    session_id: str,
    local_dir: str | None,
    mirrored: bool,
) -> None:
    """Roll back a newly acquired remote session after a local startup failure."""
    disposable = bool(getattr(getattr(client, "config", None), "disposable_lab", False))
    remote_closed = False
    if mirrored:
        try:
            local = SessionStore().get_session(session_id)
        except FileNotFoundError:
            local = None
        except OSError as error:
            exc.add_note(f"Could not verify mirror: {error}")
            local = None
        if local and (
            not local.get("remote")
            or local.get("session_dir") != local_dir
            or local.get("agent_session_id") != remote_session.get("agent_session_id")
        ):
            exc.add_note("Preserved a replacement mirror during rollback")
            return
    try:
        _close_owned(
            client,
            session_id,
            remote_session.get("agent_session_id"),
            undeploy=not disposable,
        )
        remote_closed = True
    except Exception as rollback_exc:  # noqa: BLE001 - keep primary error intact
        remote_dir = remote_session.get("session_dir")
        detail = f" (remote_session_dir={remote_dir})" if remote_dir else ""
        exc.add_note(
            f"Could not roll back remote session {session_id}{detail}: {rollback_exc}"
        )

    store = SessionStore()
    has_local_record = False
    try:
        store.get_session(session_id)
        has_local_record = True
    except FileNotFoundError:
        has_local_record = False
    except Exception as read_exc:  # noqa: BLE001
        exc.add_note(
            f"Could not inspect local mirror for session {session_id}: {read_exc}"
        )

    if not (mirrored or has_local_record):
        if not remote_closed and not disposable:
            exc.add_note(
                f"Remote session {session_id} may still be running without a local "
                "mirror."
            )
        return

    if not remote_closed and not disposable:
        exc.add_note(
            f"Preserved local mirror for remote session {session_id} for recovery."
        )
        return

    expected: dict[str, Any] = {"remote": True}
    if remote_session.get("agent_session_id"):
        expected["agent_session_id"] = remote_session["agent_session_id"]
    if local_dir:
        expected["session_dir"] = local_dir
    try:
        store.delete_session(session_id, status="error", expected=expected or None)
    except FileNotFoundError:
        pass
    except Exception as local_exc:  # noqa: BLE001 - keep primary error intact
        exc.add_note(
            f"Could not remove local mirror for session {session_id}: {local_exc}"
        )


def _finish_remote_acquisition(
    client: RemoteClient,
    session_id: str,
    remote_session: dict[str, Any],
    *,
    result_dir: str | Path | None,
    session_dir: str | Path | None,
    event_name: str,
    event_message: str,
    event_fields: dict[str, Any],
) -> str:
    """Publish a newly acquired remote session locally, rolling back on any failure."""
    local_dir: str | None = None
    mirrored = False
    conflict_handled: list[bool] = []
    try:
        local_dir = (
            str(Path(session_dir))
            if session_dir is not None
            else str(resolve_results_root(result_dir) / session_id)
        )
        session = _mirror_session_locally(
            remote_session,
            client=client,
            result_dir=result_dir,
            session_dir=local_dir,
            _conflict_handled=conflict_handled,
        )
        mirrored = True
        bind_session_dir(session.session_dir)
        _pull_and_fix_local(client, session_id, session.session_dir)
        log_event(
            event_name,
            event_message,
            session_id=session_id,
            remote=True,
            **event_fields,
        )
        return session_id
    except BaseException as exc:
        if not conflict_handled:
            _rollback_remote_acquisition(
                client,
                remote_session,
                exc,
                session_id=session_id,
                local_dir=local_dir,
                mirrored=mirrored,
            )
        raise


def _sync_local_meta_from_remote(
    session_id: str, remote_session: dict[str, Any]
) -> None:
    store = SessionStore()
    with store.mutation_lock():
        local = store.get_session(session_id)
        owner = remote_session.get("agent_session_id")
        if owner and owner != local.get("agent_session_id"):
            raise ValueError(f"Session {session_id} belongs to another agent")
        local_dir = local.get("session_dir")
        remote_dir = remote_session.get("session_dir")
        merged = dict(remote_session)
        merged["session_dir"] = local_dir
        merged["remote"] = True
        if remote_dir:
            merged["remote_session_dir"] = remote_dir
        merged["status"] = local.get("status", "running")
        # Preserve local-only fields if remote omitted them.
        for key in LOCAL_ONLY_KEYS:
            if key in local and key not in merged:
                merged[key] = local[key]
        # update_session skips failure_injections.
        store.replace_session(merged)
        session = Session()
        session.load_running_session(session_id=session_id)
        session._write_own_run_json(
            {k: v for k, v in session.__dict__.items() if k != "store"}
        )


def remote_start_net_env(
    scenario: str | None = None,
    topo_size: str | None = None,
    *,
    options: Any | None = None,
    redeploy: bool = True,
    instance_tag: str | None = None,
    session_tag: str | None = None,
    result_dir: str | Path | None = None,
    session_id: str | None = None,
    session_dir: str | Path | None = None,
    topo: str | None = None,
    igp: str | None = None,
    metric_strategy: str | None = None,
    constant_metric: int | None = None,
    bgp_mode: str | None = None,
    rpki: bool | None = None,
    backend: str | None = None,
    device_profile: str | None = None,
    static_validation: bool = False,
    telemetry: list[str] | None = None,
    traffic: dict[str, Any] | None = None,
    defer_background_traffic: bool = False,
    defer_business_traffic: bool = False,
) -> str:
    """Deploy a lab on the remote host and mirror the session locally."""
    from nika.net_env.deploy_options import DeployOptions

    if options is not None:
        scenario = options.scenario
        topo_size = options.topo_size
        redeploy = options.redeploy
        instance_tag = options.instance_tag
        session_tag = options.session_tag
        result_dir = options.result_dir
        session_id = options.session_id
        session_dir = options.session_dir
        deploy = options.deploy
        static_validation = bool(options.static_validation)
        telemetry = list(options.telemetry or [])
        traffic = (
            options.traffic.case_value()
            if hasattr(options.traffic, "case_value")
            else options.traffic
        )
        defer_background_traffic = options.defer_background_traffic
        defer_business_traffic = options.defer_business_traffic
    else:
        deploy = DeployOptions(
            topo=topo,
            igp=igp,
            metric_strategy=metric_strategy,
            constant_metric=constant_metric,
            bgp_mode=bgp_mode,
            rpki=rpki,
            backend=backend,
            device_profile=device_profile,
        )
    if not scenario:
        raise ValueError("scenario is required to start a remote environment")
    suffix = uuid4().hex[:6]
    resolved_session_id = session_id or make_session_id(
        session_tag=session_tag, suffix=suffix
    )
    if SessionStore().is_running(resolved_session_id):
        raise FileExistsError(f"Session {resolved_session_id} is already running")
    client = RemoteClient()
    owner = make_agent_session_id()
    request = EnvStartRequest(
        scenario=scenario,
        topo_size=topo_size,
        redeploy=redeploy,
        instance_tag=instance_tag,
        session_tag=session_tag,
        session_id=resolved_session_id,
        agent_session_id=owner,
        result_dir=None,  # remote uses its own results root
        **deploy.to_start_kwargs(),
        static_validation=static_validation,
        telemetry=list(telemetry or []),
        traffic=traffic,
        defer_background_traffic=defer_background_traffic,
        defer_business_traffic=defer_business_traffic,
    )
    try:
        resp = client.env_start(request)
    except BaseException as exc:
        # An error from the lab host means it already rolled back. Without its
        # answer, the deployment may still be running there.
        if getattr(exc, "status", None) in (None, 502, 503, 504):
            _rollback_remote_acquisition(
                client,
                {"agent_session_id": owner},
                exc,
                session_id=resolved_session_id,
                local_dir=None,
                mirrored=False,
            )
        raise
    return _finish_remote_acquisition(
        client,
        resp.session_id,
        resp.session,
        result_dir=result_dir,
        session_dir=session_dir,
        event_name="remote_env_start",
        event_message=f"Remote lab started for {scenario} — session {resp.session_id}",
        event_fields={"scenario": scenario},
    )


def remote_rebind_session(
    session_id: str,
    *,
    new_session_id: str | None = None,
    result_dir: str | None = None,
    session_dir: str | None = None,
    restore_runtime: bool = False,
    agent_session_id: str | None = None,
) -> str:
    """Give a running remote session a fresh identity and mirror it locally.

    Use after restoring a lab image: the restored session keeps the id,
    agent id and logs of the build it was taken from.
    """
    resolved_id = new_session_id or make_session_id()
    if SessionStore().is_running(resolved_id):
        raise FileExistsError(f"Session {resolved_id} is already running")
    client = RemoteClient()
    resp = client.rebind_session(
        session_id,
        resolved_id,
        agent_session_id=agent_session_id or make_agent_session_id(),
        restore_runtime=restore_runtime,
    )
    return _finish_remote_acquisition(
        client,
        resp.session_id,
        resp.session,
        result_dir=result_dir,
        session_dir=session_dir,
        event_name="remote_session_rebind",
        event_message=f"Remote session {session_id} continues as {resp.session_id}",
        event_fields={"rebound_from": session_id},
    )


def remote_inject_failure(
    failure_names: list[str],
    *,
    session_id: str | None = None,
    param_overrides: dict[str, Any] | None = None,
    expected_root_causes: list | None = None,
) -> None:
    """Inject faults on the remote host and sync artifacts locally."""
    session = Session()
    session.load_running_session(session_id=session_id)
    client = RemoteClient()
    bind_session_dir(session.session_dir)
    with RemoteLogFollower(client, session.session_id, session.session_dir):
        resp = client.failure_inject(
            FailureInjectRequest(
                session_id=session.session_id,
                failure_names=list(failure_names),
                param_overrides=dict(param_overrides or {}),
                expected_root_causes=expected_root_causes,
            )
        )
    _sync_local_meta_from_remote(session.session_id, resp.session)
    _pull_and_fix_local(client, session.session_id, session.session_dir)
    log_event(
        "remote_failure_inject",
        f"Remote failure injected for session {session.session_id}: {failure_names}",
        session_id=session.session_id,
        failures=failure_names,
        remote=True,
    )


def _pull_on_close(
    client: RemoteClient, sid: str, directory: str, expected: dict
) -> None:
    try:
        _pull_and_fix_local(client, sid, directory, expected=expected)
    except Exception:  # noqa: BLE001 - artifact sync is best effort on close
        logger.debug(
            "Could not sync artifacts for closing session %s", sid, exc_info=True
        )


def _still_owned(store: SessionStore, session: Session) -> bool:
    try:
        current = store.get_session(session.session_id)
    except FileNotFoundError:
        return False
    return (
        current.get("remote") is True
        and current.get("session_id") == session.session_id
        and current.get("agent_session_id")
        == getattr(session, "agent_session_id", None)
        and current.get("session_dir") == session.session_dir
    )


def remote_close_session(
    session_id: str | None = None,
    *,
    undeploy: bool = True,
    stop_all: bool = False,
    status: SessionStatus = "finished",
    expected_mirror: dict | None = None,
) -> None:
    """Close remote lab session(s) and clear the local mirror."""
    from nika.execution.session_close import current_owner

    expected_mirror = expected_mirror or current_owner()
    client = RemoteClient()
    disposable = client.config.disposable_lab
    if disposable:
        undeploy = False  # the lab host is discarded after the trial
    store = SessionStore()
    if stop_all:
        mirrors = []
        for row in store.list_running_sessions():
            try:
                current = store.get_session(row["session_id"])
            except FileNotFoundError:
                continue
            if current.get("remote"):
                mirrors.append(current)
        client.close_session(None, undeploy=undeploy, stop_all=True)
        for mirror in mirrors:
            sid = mirror["session_id"]
            try:
                store.delete_session(sid, status=status, expected=mirror)
            except Exception:  # noqa: BLE001 - cleanup continues for remaining mirrors
                logger.debug("Could not remove local session %s", sid, exc_info=True)
        return

    session = Session()
    session.load_running_session(session_id=session_id)
    sid = session.session_id
    if expected_mirror is not None and any(
        expected_mirror.get(k) != getattr(session, k, None)
        for k in ("session_id", "agent_session_id", "session_dir", "remote")
    ):
        raise ValueError("Remote mirror changed")
    if not getattr(session, "remote", False) or (
        expected_mirror and not _still_owned(store, session)
    ):
        raise ValueError("Remote mirror was replaced")
    selected = {
        k: getattr(session, k, None)
        for k in ("session_id", "agent_session_id", "remote", "session_dir")
    }
    # Pull final artifacts before remote teardown removes runtime docs.
    _pull_on_close(client, sid, session.session_dir, selected)
    if not _still_owned(store, session):
        return
    _close_owned(
        client,
        sid,
        getattr(session, "agent_session_id", None),
        undeploy=undeploy,
        stop_all=False,
    )
    if disposable:
        bind_session_dir(session.session_dir)
        log_event(
            "env_stop",
            f"Discarded the lab with its VM copy ({sid}); nothing to undeploy.",
            session_id=sid,
            discarded=True,
        )
    if not _still_owned(store, session):
        return
    # Closing logs its own events (env_stop, session_cleared) on the lab host.
    _pull_on_close(client, sid, session.session_dir, selected)
    # Mark local run with the same terminal status as Session.clear_session.
    try:
        session.clear_session(status=status)
    except Exception:  # noqa: BLE001 - local cleanup is best effort
        logger.debug("Could not finalize local run %s", sid, exc_info=True)


def remote_list_sessions(*, running_only: bool = True) -> list[dict[str, Any]]:
    """List sessions from the remote daemon, rewriting session_dir to local mirrors."""
    client = RemoteClient()
    remote_rows = client.list_sessions(running_only=running_only)
    store = SessionStore()
    out: list[dict[str, Any]] = []
    for row in remote_rows:
        sid = row.get("session_id")
        local = dict(row)
        local["remote"] = True
        if sid:
            try:
                mirrored = store.get_session(str(sid))
                if mirrored.get("session_dir"):
                    local["session_dir"] = mirrored["session_dir"]
            except FileNotFoundError:
                pass
        out.append(local)
    return out


def remote_list_session_containers(
    session_id: str | None = None,
    *,
    store: SessionStore | None = None,
) -> tuple[str, str, list[dict[str, Any]]]:
    """List lab containers on the remote host for a locally mirrored session."""
    from nika.utils.session_resolve import resolve_running_session_id

    session_store = store or SessionStore()
    resolved_id = resolve_running_session_id(session_id, store=session_store)
    resp = RemoteClient().session_containers(resolved_id)
    return resp.session_id, resp.lab_name, list(resp.containers)
