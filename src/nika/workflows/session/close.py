"""Close running sessions: undeploy lab, end failures, clear runtime state."""

import json
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from nika.config import (
    CLAB_RUNTIME_DIR,
    clab_runtime_root,
    RESULTS_DIR,
    RUNTIME_DIR,
    SESSIONS_DB,
    SESSIONS_DIR,
    resolve_results_root,
)
from nika.net_env.net_env_pool import get_net_env_instance, resolve_scenario_id
from nika.runtime.factory import resolve_backend, runtime_for_session
from nika.runtime.meta import meta_get, meta_path
from nika.utils.logger import bind_session_dir, elapsed_ms, log_error_event, log_event
from nika.utils.session import (
    FRONTEND_TRIAL_RECORD,
    TRIAL_RECORD_KEY,
    Session,
    frontend_writes_record,
)
from nika.utils.session_artifacts import (
    ENGINE_RECORD_KEY,
    RUN_FILENAME,
    SessionStatus,
    flat_trial_record,
)
from nika.utils.session_resolve import resolve_running_session_id
from nika.utils.session_store import SessionStore


def _remove_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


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
        return Path(RUNTIME_DIR) / "kathara" / str(lab_name)
    return None


def _is_safe_runtime_removal(path: Path, session_meta: dict) -> bool:
    """Only delete lab workdirs under ``runtime/`` or the Containerlab root.

    Never under ``results/``.
    """
    resolved = path.resolve()
    roots = [Path(RUNTIME_DIR).resolve()]
    if (clab_root := clab_runtime_root()) is not None:
        roots.append(clab_root.resolve())
    if not any(resolved.is_relative_to(root) and resolved != root for root in roots):
        return False
    sessions_root = Path(SESSIONS_DIR).resolve()
    if resolved == sessions_root or resolved.is_relative_to(sessions_root):
        return False
    session_dir = session_meta.get("session_dir")
    if session_dir and resolved == Path(str(session_dir)).resolve():
        return False
    for results_root in {Path(RESULTS_DIR).resolve(), resolve_results_root()}:
        if resolved.is_relative_to(results_root):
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
    _remove_path(path)
    return True


def wipe_runtime_artifacts(
    *,
    runtime_dir: str | Path | None = None,
    sessions_dir: str | Path | None = None,
    db_path: str | Path | None = None,
) -> int:
    """Remove all runtime working files except session documents and the index."""
    runtime_root = Path(runtime_dir or RUNTIME_DIR)
    sessions_root = Path(sessions_dir or SESSIONS_DIR)
    db_file = Path(db_path or SESSIONS_DB).resolve()
    removed = 0
    sessions_resolved = sessions_root.resolve()
    for path in runtime_root.iterdir() if runtime_root.exists() else ():
        resolved = path.resolve()
        if resolved == sessions_resolved or resolved == db_file:
            continue
        if path.name.startswith(f"{db_file.name}-"):
            continue
        _remove_path(path)
        removed += 1
    clab_root = clab_runtime_root()
    if runtime_dir is None and clab_root is not None:
        for path in clab_root.iterdir():
            _remove_path(path)
            removed += 1
    return removed


def wipe_kathara_labs() -> None:
    """Remove all Kathara devices and collision domains for the current user."""
    try:
        from nika.runtime.shared.containers import remove_lab_helpers

        remove_lab_helpers(all_labs=True)
        import nika.runtime.kathara.patch  # noqa: F401  # privileged-without-root before wipe
        from Kathara.manager.Kathara import Kathara

        Kathara.get_instance().wipe()
    except ModuleNotFoundError:
        # Kathara is not installed; nothing to clean up
        pass


def _load_run_json(session_dir: Path | None) -> dict | None:
    if session_dir is None:
        return None
    path = Path(session_dir) / RUN_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def load_session_meta_for_close(
    session_id: str,
    *,
    session_dir: str | Path | None = None,
    store: SessionStore | None = None,
) -> dict:
    """Return session meta for undeploy even after the runtime JSON is gone."""
    session_store = store or SessionStore()
    try:
        return session_store.get_session(session_id)
    except FileNotFoundError:
        pass

    row = session_store.index.get_row(session_id)
    candidates: list[Path] = []
    if session_dir:
        candidates.append(Path(session_dir))
    if row and row.get("session_dir"):
        candidates.append(Path(str(row["session_dir"])))
    candidates.append(resolve_results_root() / session_id)

    run_meta: dict | None = None
    seen: set[Path] = set()
    for candidate in candidates:
        key = candidate.resolve() if candidate.exists() else candidate
        if key in seen:
            continue
        seen.add(key)
        run_meta = _load_run_json(candidate)
        if run_meta:
            if ENGINE_RECORD_KEY in run_meta:
                # The frontend's trial record: closing must not rewrite it.
                run_meta = {
                    **flat_trial_record(run_meta),
                    TRIAL_RECORD_KEY: FRONTEND_TRIAL_RECORD,
                }
            run_meta.setdefault("session_id", session_id)
            run_meta.setdefault("session_dir", str(candidate))
            return run_meta

    if row:
        meta = dict(row)
        meta.setdefault("session_id", session_id)
        return meta
    raise FileNotFoundError(
        f"Session '{session_id}' not found (no runtime document or run.json)."
    )


def wipe_all_containerlab_labs() -> None:
    """Remove all Containerlab labs and their orphaned Docker networks."""
    from nika.service.containerlab.host_tc import HostTcController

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


def remove_orphaned_containerlab_management_network(lab_name: str | None) -> None:
    """Remove this lab's unused Containerlab management network, if any."""
    if not lab_name:
        return
    network_name = f"br-{lab_name}"
    try:
        result = subprocess.run(
            ["docker", "network", "inspect", network_name],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return
    if result.returncode != 0:
        return
    try:
        networks = json.loads(result.stdout)
        network = networks[0]
    except (IndexError, TypeError, json.JSONDecodeError):
        return
    if (
        not isinstance(network, dict)
        or "containerlab" not in (network.get("Labels") or {})
        or network.get("Containers")
    ):
        return
    result = subprocess.run(
        ["docker", "network", "rm", network_name],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        log_error_event(
            "containerlab_cleanup_error",
            "Could not remove orphaned Containerlab management network "
            f"{network_name}: {result.stderr or result.stdout}",
            network=network_name,
        )


def cleanup_session_sandbox(session_meta: dict, *, session_id: str) -> None:
    """Best-effort remove this session's agent sandbox after hard-kill/close.

    Scoped to ``agent_session_id`` only — never wipes other concurrent sandboxes.
    A benchmark engine container skips it: agents run on the frontend's host,
    which removes their sandboxes.
    """
    from nika.benchmark_engine import is_engine_server

    if is_engine_server():
        return
    if frontend_writes_record(session_meta):
        # The frontend recorded the agent's sandbox in the trial's run.json.
        trial_record = _load_run_json(session_meta.get("session_dir"))
        session_meta = {**session_meta, **(trial_record or {})}
    try:
        from nika.agents.sandbox.backend import cleanup_sandbox_for_session

        result = cleanup_sandbox_for_session(session_meta)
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


def _cleanup_local_sandboxes(session_id: str | None, *, stop_all: bool) -> None:
    """Remove the sandboxes of remote-lab sessions from this host.

    Resolution errors are left to the remote close, which reports them.
    """
    store = SessionStore()
    try:
        if stop_all:
            sids = [row["session_id"] for row in store.list_running_sessions()]
        else:
            sids = [resolve_running_session_id(session_id, store=store)]
    except (FileNotFoundError, ValueError):
        return
    for sid in sids:
        try:
            meta = store.get_session(sid)
        except FileNotFoundError:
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
    try:
        session_store.delete_session(session_id)
    except FileNotFoundError:
        session_store.index.mark_finished(session_id)
    log_event(
        "session_cleared",
        f"Cleared orphan session index entry {session_id} (no lab to undeploy)",
        session_id=session_id,
        scenario=session_meta.get("scenario_name"),
    )


def _destroy_kathara_lab(lab_name: str) -> None:
    """Undeploy a Kathara lab (and its fault proxies) by lab name."""
    from types import SimpleNamespace

    from nika.runtime.kathara.runtime import KatharaRuntime

    # KatharaRuntime.destroy only reads the lab name from its net env.
    KatharaRuntime(SimpleNamespace(instance=None, name=lab_name, lab=None)).destroy()


def session_net_env(session_meta: dict, *, session: Session | None = None):
    """Rebuild the network environment of a recorded session (lab not touched).

    Matches the deploy-time variant: topology size, ISP parameters and the
    Containerlab topology/workdir recorded with the session.
    """
    if session is None:
        session = Session()
        session._apply_session_meta(session_meta)
    scenario = session.scenario_name
    backend = resolve_backend(session_meta)
    net_env_kwargs: dict = {"backend": backend}
    from nika.net_env.isp.identity import is_isp_named_special, is_isp_scenario
    from nika.net_env.isp.identity import ISP_NET_ENV_PARAM_KEYS

    # ISP scenarios bake topology into the scenario ID and reject topo_size.
    if getattr(session, "scenario_topo_size", None) is not None and not is_isp_scenario(
        scenario
    ):
        net_env_kwargs["topo_size"] = session.scenario_topo_size
    if getattr(session, "lab_name", None):
        net_env_kwargs["lab_name"] = session.lab_name
    scenario_params = getattr(session, "scenario_params", None) or {}
    if not scenario_params and isinstance(session_meta.get("scenario_params"), dict):
        scenario_params = session_meta["scenario_params"]
    if is_isp_named_special(scenario):
        param_keys: tuple[str, ...] = ("device_profile",)
    elif is_isp_scenario(scenario):
        # Topology comes from deploy_defaults; do not re-pass topo.
        param_keys = tuple(key for key in ISP_NET_ENV_PARAM_KEYS if key != "topo")
    else:
        param_keys = ISP_NET_ENV_PARAM_KEYS
    for key in param_keys:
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


def _stop_session_record(
    session_meta: dict,
    *,
    undeploy: bool = True,
    session_id: str | None = None,
    status: SessionStatus = "finished",
) -> None:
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
    from nika.workflows.schedule import cancel_session_schedule

    if cancel_session_schedule(session_meta):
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
    topology_cleanup_available = bool(
        backend == "containerlab" and topology_file and topology_file.is_file()
    )
    if undeploy and (
        net_env.lab_exists()
        or topology_cleanup_available
        or net_env._build_runtime().has_leftover_resources()
    ):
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

    try:
        ended_cnt = session.store.mark_session_failures_ended(
            session_id, end_time=datetime.now().timestamp()
        )
    except FileNotFoundError:
        ended_cnt = 0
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
    from nika.validation.presence import clear_injected_problem
    from nika.validation.symptom.snapshot import clear_session_baseline

    clear_session_baseline(session_id)
    clear_injected_problem(session_id)
    log_event(
        "session_cleared",
        f"Cleared session {session_id}",
        session_id=session_id,
        scenario=session_meta.get("scenario_name"),
    )


def close_session(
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

    ``status`` is written to ``run.json`` when clearing (default ``finished``).
    Pass ``aborted`` / ``error`` for interrupt or failed-start cleanup so
    inspect does not treat the trial as a clean finish.
    """
    from nika.remote.config import is_remote_enabled

    if is_remote_enabled():
        from nika.remote.workflows import remote_close_session
        from nika.workflows.schedule import cancel_session_schedule

        if session_id and cancel_session_schedule(
            load_session_meta_for_close(session_id)
        ):
            return

        # The lab runs on the remote host, but the agent's sandbox runs here.
        _cleanup_local_sandboxes(session_id, stop_all=stop_all)
        remote_close_session(
            session_id=session_id,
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
                except Exception as exc:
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
        from nika.validation.presence import clear_injected_problem

        # Drop the binding even when undeploy fails below.
        clear_injected_problem(session_id)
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
