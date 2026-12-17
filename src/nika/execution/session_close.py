"""Close running sessions: undeploy lab, end failures, clear runtime state."""

import shutil
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from nika.config import (
    CLAB_RUNTIME_DIR,
    RESULTS_DIR,
    clab_runtime_root,
    owned_runtime_dir,
    resolve_results_root,
    runtime_dir,
)
from nika.net_env.net_env_pool import get_net_env_instance, resolve_scenario_id
from nika.runtime.factory import resolve_backend, runtime_for_session
from nika.runtime.meta import meta_get, meta_path
from nika.utils.logger import (
    bind_session_dir,
    elapsed_ms,
    is_engine_server,
    log_error_event,
    log_event,
    release_session_dir,
)
from nika.utils.session import Session, frontend_writes_record
from nika.utils.session_artifacts import (
    RUN_FILENAME,
    SessionStatus,
    read_json_record,
)
from nika.utils.session_resolve import (
    load_session_meta_for_close,
    resolve_running_session_id,
)
from nika.utils.session_store import SessionStore

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase


def _lab_roots() -> dict[str, Path]:
    roots = {
        "kathara": owned_runtime_dir(runtime_dir() / "kathara", create=False),
        "containerlab": clab_runtime_root(),
    }
    return {
        backend: root.resolve() for backend, root in roots.items() if root is not None
    }


def _resolve_runtime_workdir(session_meta: dict) -> Path | None:
    """Return the lab runtime workdir path from session metadata."""
    workdir = meta_path(session_meta, "runtime_workdir", scenario_params=True)
    if workdir is not None:
        return workdir
    topology_file = meta_path(session_meta, "topology_file", scenario_params=True)
    if topology_file is not None:
        return topology_file.parent
    lab_name = meta_get(session_meta, "lab_name", scenario_params=True)
    if lab_name:
        if resolve_backend(session_meta) == "containerlab":
            return Path(CLAB_RUNTIME_DIR) / str(lab_name)
        return runtime_dir() / "kathara" / str(lab_name)
    return None


def _is_safe_runtime_removal(path: Path, session_meta: dict) -> bool:
    """Only direct lab directories are disposable. Other runtime state is shared."""
    if path.is_symlink() or not path.is_dir():
        return False
    resolved = path.resolve()
    roots = _lab_roots()
    backend = meta_get(session_meta, "backend", scenario_params=True)
    lab = meta_get(session_meta, "lab_name", scenario_params=True)
    if path.absolute() != resolved:
        return False
    if resolved.parent not in roots.values() or (lab and resolved.name != lab):
        return False
    if backend and resolved.parent != roots.get(backend):
        return False
    protected = {Path(RESULTS_DIR).resolve(), resolve_results_root()}
    if session_dir := meta_path(session_meta, "session_dir"):
        protected.add(session_dir.resolve())
    if any(resolved.rglob(RUN_FILENAME)):
        # A reused lab can still contain results from an earlier session.
        return False
    for root in protected:
        if resolved.is_relative_to(root) or root.is_relative_to(resolved):
            return False
    return True


def remove_session_runtime_workdir(session_meta: dict) -> bool:
    """Delete the session's runtime working directory when present."""
    path = _resolve_runtime_workdir(session_meta)
    if path is None or not path.exists():
        return False
    if not _is_safe_runtime_removal(path, session_meta):
        log_error_event(
            "runtime_workdir_skip",
            f"Refusing to remove unsafe runtime workdir path: {path}",
            session_id=session_meta.get("session_id"),
            path=str(path),
        )
        return False
    shutil.rmtree(path)
    return True


def wipe_runtime_artifacts() -> int:
    """Remove leftover labs without touching credentials, locks or monitoring state."""
    return sum(
        remove_session_runtime_workdir({"runtime_workdir": str(path)})
        for root in _lab_roots().values()
        for path in root.iterdir()
    )


def wipe_kathara_labs() -> None:
    """Remove all Kathara devices and collision domains for the current user."""
    try:
        from nika.runtime.shared.containers import remove_lab_helpers

        remove_lab_helpers(all_labs=True)
        from Kathara.manager.Kathara import Kathara

        import nika.runtime.kathara.patch  # noqa: F401  # privileged-without-root before wipe

        Kathara.get_instance().wipe()
    except ModuleNotFoundError:
        # Kathara is not installed; nothing to clean up
        pass


def wipe_all_containerlab_labs() -> None:
    """Remove all Containerlab labs and their orphaned Docker networks."""
    from nika.runtime.shared.host_tc import HostTcController

    HostTcController.cleanup_lab(all_labs=True)
    try:
        result = subprocess.run(
            ["clab", "destroy", "--all", "--cleanup", "--yes", "--log-level", "error"],
            check=False,
            capture_output=True,
            text=True,
        )

        if result.returncode != 0:
            log_error_event(
                "containerlab_cleanup_error",
                f"Could not wipe Containerlab labs: {result.stderr or result.stdout}",
            )

        result = subprocess.run(
            ["docker", "network", "prune", "--force", "--filter", "label=containerlab"],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            log_error_event(
                "containerlab_cleanup_error",
                "Could not prune orphaned Containerlab networks: "
                f"{result.stderr or result.stdout}",
            )
    except FileNotFoundError:
        # Containerlab or Docker is not installed; nothing to clean up.
        return


def cleanup_session_sandbox(session_meta: dict, *, session_id: str) -> None:
    """Best-effort remove this session's agent sandbox after hard-kill/close.

    Scoped to ``agent_session_id`` only — never wipes other concurrent sandboxes.
    A benchmark engine container skips it: agents run on the frontend's host,
    which removes their sandboxes.
    """
    if is_engine_server():
        return
    if frontend_writes_record(session_meta) and session_meta.get("session_dir"):
        # Only the same trial's frontend knows its sandbox.
        trial_record = read_json_record(
            Path(session_meta["session_dir"]) / RUN_FILENAME
        )
        if trial_record and trial_record.get("agent_session_id") == session_meta.get(
            "agent_session_id"
        ):
            session_meta = {**session_meta, **trial_record}
    from nika.execution import sandbox_hooks

    if (
        session_meta.get("sandbox_workspace_id") or session_meta.get("sandbox_name")
    ) and not sandbox_hooks.is_sandbox_cleanup_registered():
        log_error_event(
            "sandbox_cleanup_unregistered",
            f"Sandbox cleanup hook is not registered for session {session_id}; "
            "agent sandbox may remain running",
            session_id=session_id,
            scenario=session_meta.get("scenario_name"),
            sandbox_name=session_meta.get("sandbox_name"),
            sandbox_workspace_id=session_meta.get("sandbox_workspace_id"),
        )
        return
    try:
        result = sandbox_hooks.cleanup_sandbox_for_session_hook(session_meta)
    except Exception as exc:  # noqa: BLE001 - teardown must not block lab close
        log_error_event(
            "sandbox_cleanup_failed",
            f"Failed to clean agent sandbox for session {session_id}: {exc}",
            session_id=session_id,
            scenario=session_meta.get("scenario_name"),
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return
    if result is not None and result.did_work:
        log_event(
            "sandbox_cleanup",
            f"Removed agent sandbox {result.sandbox_name} for session {session_id}",
            session_id=session_id,
            sandbox_name=result.sandbox_name,
            removed_sandbox=result.removed_sandbox,
            removed_workspace=result.removed_workspace,
            scenario=session_meta.get("scenario_name"),
        )


def _select_remote_mirrors(
    session_id: str | None,
    *,
    stop_all: bool,
    session_dir: str | Path | None = None,
    store: SessionStore | None = None,
) -> list[dict]:
    """Select and validate remote-mirror session records before any local work.

    Local-only sessions are excluded in bulk mode and rejected in single-session
    remote mode so their sandboxes and runtime records are never touched.
    """
    session_store = store or SessionStore()
    if stop_all:
        mirrors: list[dict] = []
        for row in session_store.list_running_sessions():
            try:
                meta = session_store.get_session(row["session_id"])
            except FileNotFoundError:
                continue
            if meta.get("remote"):
                mirrors.append(meta)
        return mirrors

    if session_id is not None:
        meta = load_session_meta_for_close(
            session_id, session_dir=session_dir, store=session_store
        )
        if not meta.get("remote"):
            raise ValueError(
                f"Session '{session_id}' is a local session, not a remote mirror."
            )
        return [meta]

    mirrors = []
    for row in session_store.list_running_sessions():
        try:
            meta = session_store.get_session(row["session_id"])
        except FileNotFoundError:
            continue
        if meta.get("remote"):
            mirrors.append(meta)
    if not mirrors:
        raise FileNotFoundError("No running remote session found.")
    if len(mirrors) > 1:
        raise ValueError(
            "Multiple running remote sessions found. Please pass --session_id to select one."
        )
    return mirrors


def _cleanup_mirror_sandboxes(mirrors: list[dict]) -> None:
    """Remove the local agent sandboxes belonging to validated remote mirrors."""
    for meta in mirrors:
        sid = str(meta.get("session_id") or "")
        if not sid or not meta.get("remote"):
            continue
        if meta.get("session_dir"):
            bind_session_dir(meta["session_dir"])
        cleanup_session_sandbox(meta, session_id=sid)


def _clear_orphan_session_record(
    session_meta: dict,
    *,
    session_id: str,
    store: SessionStore | None = None,
) -> None:
    """Drop a non-lab index/runtime row without rewriting ``run.json``.

    Used when a job result root was mistaken for a session (no scenario_name).
    Rewriting ``run.json`` would pollute job metadata with session fields.
    """
    session_store = store or SessionStore()
    session_store.delete_session(session_id, expected=session_meta)
    log_event(
        "session_cleared",
        f"Cleared orphan session index entry {session_id} (no lab to undeploy)",
        session_id=session_id,
        scenario=session_meta.get("scenario_name"),
    )


def _destroy_kathara_lab(lab_name: str) -> None:
    """Undeploy a Kathara lab (and its fault proxies) by lab name."""
    from nika.net_env.base import NetworkEnvBase
    from nika.runtime.kathara.runtime import KatharaRuntime

    # Only the recorded name is needed for teardown; never rebuild the topology.
    env = NetworkEnvBase()
    env.name = lab_name
    KatharaRuntime(env).destroy()


def session_net_env(session_meta: dict, *, session: Session | None = None):
    """Rebuild the network environment of a recorded session (lab not touched).

    Matches the deploy-time variant: topology size, routing options and the
    Containerlab topology/workdir recorded with the session.
    """
    if session is None:
        session = Session()
        session._apply_session_meta(session_meta)
    scenario = session.scenario_name
    backend = resolve_backend(session_meta)
    from nika.net_env.net_env_pool import restored_option_keys, topology_size_kwargs

    net_env_kwargs: dict = {
        "backend": backend,
        **topology_size_kwargs(scenario, getattr(session, "scenario_topo_size", None)),
    }
    if getattr(session, "lab_name", None):
        net_env_kwargs["lab_name"] = session.lab_name
    scenario_params = getattr(session, "scenario_params", None) or {}
    if not scenario_params and isinstance(session_meta.get("scenario_params"), dict):
        scenario_params = session_meta["scenario_params"]
    for key in restored_option_keys(scenario):
        if key in scenario_params and scenario_params[key] is not None:
            net_env_kwargs[key] = scenario_params[key]
    if backend == "containerlab":
        topology_file = meta_path(session_meta, "topology_file", scenario_params=True)
        runtime_workdir = meta_path(
            session_meta, "runtime_workdir", scenario_params=True
        )
        if topology_file is not None:
            net_env_kwargs["topology_file"] = topology_file
        if runtime_workdir is not None:
            net_env_kwargs["runtime_workdir"] = runtime_workdir
    net_env = get_net_env_instance(scenario, **net_env_kwargs)
    if (
        backend == "containerlab"
        and net_env.runtime is None
        and meta_path(session_meta, "topology_file", scenario_params=True)
    ):
        net_env.runtime = runtime_for_session(session_meta)
    return net_env


def needs_undeploy(
    env: "NetworkEnvBase", backend: str, topology_file: str | Path | None
) -> bool:
    """A partial deployment may have resources even if the lab is not up."""
    return (
        env.lab_exists()
        or (
            backend == "containerlab"
            and topology_file is not None
            and Path(topology_file).is_file()
        )
        or env.get_runtime().has_leftover_resources()
    )


def _stop_session_record(
    session_meta: dict,
    *,
    undeploy: bool = True,
    session_id: str | None = None,
    status: SessionStatus = "finished",
) -> None:
    from nika.execution.schedule import cancel_session_schedule

    if session_meta.get("remote") and cancel_session_schedule(session_meta):
        return
    if session_meta.get("remote") and not (
        session_meta.get("firecracker") and session_meta.get("guest_disposed") is True
    ):
        raise RuntimeError(
            "Reconnect to the original remote lab host to close this session"
        )
    session = Session()
    session._apply_session_meta(session_meta)
    if session_id:
        session.session_id = session_id
    scenario = getattr(session, "scenario_name", None)
    if not scenario:
        # Orphan index rows / job-folder run.json mistaken for sessions have no
        # lab to undeploy. Clear runtime state without rewriting job metadata.
        sid = session_id or getattr(session, "session_id", None)
        if not sid:
            raise ValueError(
                "Session has no scenario_name; cannot determine which lab to stop."
            )
        _clear_orphan_session_record(
            session_meta, session_id=str(sid), store=session.store
        )
        return

    if session_meta.get("session_dir"):
        # Bind first so every event below lands in this session's nika.jsonl.
        bind_session_dir(session_meta["session_dir"])
    if not session_meta.get("remote") and cancel_session_schedule(session_meta):
        return
    # Drop this session's sandbox before lab undeploy so a slow/failed undeploy
    # cannot leave a hard-killed worker's microVM behind. Scoped by
    # agent_session_id only (safe with concurrent benchmarks).
    cleanup_session_sandbox(session_meta, session_id=session.session_id)
    backend = resolve_backend(session_meta)
    if session_meta.get("remote"):
        # A remote-mode session whose lab host this process is not connected
        # to, e.g. a Firecracker trial copy, which the trial's worker discards.
        _clear_session_record(
            session_meta,
            session_id=session.session_id,
            backend=backend,
            store=session.store,
            status=status,
        )
        return
    lab_name = getattr(session, "lab_name", None)
    try:
        resolve_scenario_id(scenario)
    except ValueError:
        # Test-only, renamed, or removed scenarios cannot rebuild their NetEnv,
        # but a Kathara lab is torn down by name alone.
        if backend != "kathara" or not lab_name:
            raise
        if undeploy:
            _destroy_kathara_lab(str(lab_name))
            log_event(
                "env_stop",
                f"Stopped unregistered network environment: {scenario} "
                f"({session.session_id})",
                scenario=scenario,
                session_id=session.session_id,
                backend=backend,
            )
        _clear_session_record(
            session_meta,
            session_id=session.session_id,
            backend=backend,
            store=session.store,
            status=status,
        )
        return

    net_env = session_net_env(session_meta, session=session)

    session_dir = session_meta.get("session_dir")
    if not session_dir:
        raise ValueError(f"Session '{session.session_id}' has no session_dir.")
    bind_session_dir(session_dir)

    topology_file = meta_path(session_meta, "topology_file", scenario_params=True)
    if undeploy and needs_undeploy(net_env, backend, topology_file):
        stop_started = time.perf_counter()
        try:
            net_env.undeploy()
        except Exception as exc:
            log_error_event(
                "env_stop_failed",
                f"Failed to stop network environment: {scenario} ({session.session_id}): {exc}",
                scenario=scenario,
                session_id=session.session_id,
                backend=backend,
                error=str(exc),
                error_type=type(exc).__name__,
                duration_ms=elapsed_ms(stop_started),
            )
            raise
        log_event(
            "env_stop",
            f"Stopped network environment: {scenario} ({session.session_id})",
            scenario=scenario,
            session_id=session.session_id,
            backend=backend,
            duration_ms=elapsed_ms(stop_started),
        )
        if backend == "containerlab":
            from nika.runtime.containerlab.runtime import (
                remove_orphaned_containerlab_management_network,
            )

            remove_orphaned_containerlab_management_network(session.lab_name)
    elif undeploy:
        log_event(
            "env_stop_skipped",
            f"Network environment {scenario} ({session.session_id}) is not deployed.",
            scenario=scenario,
            session_id=session.session_id,
            backend=backend,
        )

    _clear_session_record(
        session_meta,
        session_id=session.session_id,
        backend=backend,
        store=session.store,
        status=status,
    )


def _clear_session_record(
    session_meta: dict,
    *,
    session_id: str,
    backend: str,
    store: SessionStore | None = None,
    status: SessionStatus = "finished",
) -> None:
    """Finish bookkeeping for a session without resolving its scenario."""
    session = Session()
    if store is not None:
        session.store = store
    session._apply_session_meta(session_meta)
    session.session_id = session_id

    session_dir = session_meta.get("session_dir")
    if session_dir:
        bind_session_dir(session_dir)

    # Covers stop_all forced cleanup when ``_stop_session_record`` failed
    # before its early sandbox pass. Idempotent when the early pass already ran.
    cleanup_session_sandbox(session_meta, session_id=session_id)

    ended_cnt = session.store.mark_session_failures_ended(
        session_id, expected=session_meta
    )
    if ended_cnt:
        log_event(
            "failures_ended",
            f"Marked {ended_cnt} failure record(s) as ended for session {session_id}",
            session_id=session_id,
            count=ended_cnt,
        )

    if remove_session_runtime_workdir(session_meta):
        log_event(
            "runtime_workdir_removed",
            f"Removed runtime workdir for session {session_id}",
            session_id=session_id,
            backend=backend,
        )

    session.clear_session(status=status)
    from nika.execution.presence import clear_injected_failure

    clear_injected_failure(session_id)
    log_event(
        "session_cleared",
        f"Cleared session {session_id}",
        session_id=session_id,
        scenario=session_meta.get("scenario_name"),
    )
    if session_dir:
        release_session_dir(session_dir)


_selected: ContextVar[dict | None] = ContextVar("close_owner", default=None)


@contextmanager
def selected_owner(owner: dict | None):
    token = _selected.set(owner)
    try:
        yield
    finally:
        _selected.reset(token)


def current_owner() -> dict | None:
    """Return the owner bound by :func:`selected_owner`, if any."""
    return _selected.get()


def require_deployment(
    meta: dict, sid: str, agent: str | None, directory: str | Path
) -> None:
    if (
        not agent
        or meta.get("session_id") != sid
        or meta.get("agent_session_id") != agent
        or not meta.get("session_dir")
        or Path(meta["session_dir"]).resolve() != Path(directory).resolve()
    ):
        raise ValueError("Deployment owner changed")


def close_session(
    session_id: str | None = None,
    *,
    undeploy: bool = True,
    stop_all: bool = False,
    session_dir: str | Path | None = None,
    status: SessionStatus = "finished",
    expected_agent_session_id: str | None = None,
    expected_session_dir: str | Path | None = None,
) -> None:
    selected = _selected.get()
    if expected_session_dir is not None:
        if not expected_agent_session_id:
            raise ValueError("Missing deployment owner")
        session_dir = expected_session_dir
    if selected and not expected_agent_session_id:
        expected_agent_session_id = selected.get("agent_session_id")
    if (
        session_id is not None
        and not stop_all
        and (expected_agent_session_id or selected)
    ):
        store = SessionStore()
        with store.generation_guard(session_id):
            if expected_agent_session_id or selected:
                with store.mutation_lock():
                    meta = load_session_meta_for_close(
                        session_id, session_dir=session_dir, store=store
                    )
                    if expected_session_dir is not None:
                        require_deployment(
                            meta,
                            session_id,
                            expected_agent_session_id,
                            expected_session_dir,
                        )
                    if selected and any(
                        meta.get(k) != selected[k]
                        for k in ("remote", "session_dir")
                        if k in selected
                    ):
                        raise ValueError("Remote mirror replaced")
                    if meta.get("agent_session_id") != expected_agent_session_id:
                        raise ValueError("Session belongs to another agent")
            return _close_session(
                session_id, undeploy=undeploy, session_dir=session_dir, status=status
            )
    _close_session(
        session_id,
        undeploy=undeploy,
        stop_all=stop_all,
        session_dir=session_dir,
        status=status,
    )


def _close_session(
    session_id: str | None = None,
    *,
    undeploy: bool = True,
    stop_all: bool = False,
    session_dir: str | Path | None = None,
    status: SessionStatus = "finished",
) -> None:
    """Close one or all running sessions and clear runtime state.

    When ``session_id`` is given, undeploy even if the runtime JSON is already
    gone, using ``run.json`` / the session index so leftover labs are not left
    behind after a crashed worker.

    The default ``finished`` preserves any earlier ``aborted`` or ``error`` status.
    Pass ``aborted`` / ``error`` for interrupt or failed-start cleanup so
    inspect does not treat the trial as a clean finish.
    """
    from nika.remote.config import is_remote_enabled

    if is_remote_enabled():
        from nika.execution.schedule import cancel_session_schedule
        from nika.remote.workflows import remote_close_session

        store = SessionStore()
        mirrors = _select_remote_mirrors(
            session_id, stop_all=stop_all, session_dir=session_dir, store=store
        )
        target_sid: str | None = None
        if not stop_all:
            target = mirrors[0]
            if cancel_session_schedule(target):
                return
            target_sid = str(target["session_id"])

        # The lab runs on the remote host, but the agent's sandbox runs here.
        _cleanup_mirror_sandboxes(mirrors)
        with selected_owner(None if stop_all else mirrors[0]):
            remote_close_session(
                session_id=target_sid,
                undeploy=undeploy,
                stop_all=stop_all,
                status=status,
            )
        return

    store = SessionStore()

    if stop_all:
        try:
            for session_meta in store.list_running_sessions():
                sid = session_meta["session_id"]
                try:
                    full_meta = load_session_meta_for_close(sid, store=store)
                except FileNotFoundError:
                    continue
                try:
                    _stop_session_record(
                        full_meta,
                        undeploy=undeploy,
                        session_id=sid,
                        status=status,
                    )
                except Exception as exc:  # noqa: BLE001 - log and force session cleanup
                    if full_meta.get("session_dir"):
                        bind_session_dir(full_meta["session_dir"])
                    log_error_event(
                        "session_stop_failed",
                        f"Failed to stop session {sid}; forcing session cleanup: {exc}",
                        session_id=sid,
                        scenario=full_meta.get("scenario_name"),
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                    if full_meta.get("remote"):
                        continue
                    _clear_session_record(
                        full_meta,
                        session_id=sid,
                        backend=resolve_backend(full_meta),
                        store=store,
                        status=status,
                    )
        finally:
            if undeploy:
                wipe_kathara_labs()
                wipe_all_containerlab_labs()
                removed = wipe_runtime_artifacts()
                if removed:
                    log_event(
                        "runtime_artifacts_wiped",
                        f"Removed {removed} leftover runtime entr"
                        f"{'y' if removed == 1 else 'ies'}",
                        count=removed,
                    )
        return

    if session_id is not None:
        from nika.execution.presence import clear_injected_failure

        # Drop the binding even when undeploy fails below.
        clear_injected_failure(session_id)
        meta = load_session_meta_for_close(
            session_id, session_dir=session_dir, store=store
        )
        _stop_session_record(
            meta, undeploy=undeploy, session_id=session_id, status=status
        )
        return

    if not store.list_running_sessions():
        raise FileNotFoundError(
            "No running session found. Run `nika env run <scenario>` first."
        )

    resolved_id = resolve_running_session_id(session_id, store=store)
    _stop_session_record(
        store.get_session(resolved_id),
        undeploy=undeploy,
        session_id=resolved_id,
        status=status,
    )
