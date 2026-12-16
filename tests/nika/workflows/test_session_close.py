from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from nika.execution.session_close import (
    _resolve_runtime_workdir,
    close_session,
    remove_session_runtime_workdir,
)
from nika.utils.session_store import SessionStore
from nika.workflows.benchmark.resume import cleanup_benchmark_session


@pytest.fixture(autouse=True)
def _no_host_sbx_side_effects():
    """Unit tests must not invoke the real ``sbx`` CLI (live benchmarks)."""
    with patch("nika.agents.sandbox.sbx.client.sbx_available", return_value=False):
        yield


def _write_run_json(session_dir: Path, *, session_id: str, lab_name: str) -> None:
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "run.json").write_text(
        json.dumps(
            {
                "session_id": session_id,
                "scenario_name": "simple_bgp",
                "lab_name": lab_name,
                "session_dir": str(session_dir),
                "status": "running",
                "backend": "kathara",
                "scenario_params": {"lab_name": lab_name, "backend": "kathara"},
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.unit
def test_close_session_cleans_owned_sbx_before_undeploy(tmp_path: Path) -> None:
    """Hard-killed workers never reach sbx finally; close_session must rm by id."""
    session_id = "simple_bgp__link_flap__t01"
    agent_sid = "20260926-190000-a-123456"
    session_dir = tmp_path / "results" / "trials" / session_id
    lab_name = "simple_bgp__sbx_cleanup"
    session_dir.mkdir(parents=True)
    meta = {
        "session_id": session_id,
        "agent_session_id": agent_sid,
        "scenario_name": "simple_bgp",
        "lab_name": lab_name,
        "session_dir": str(session_dir),
        "status": "running",
        "backend": "kathara",
        "scenario_params": {"lab_name": lab_name, "backend": "kathara"},
        "sandbox_backend": "sbx",
    }
    (session_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
    store = SessionStore()
    store.create_session(meta)

    env = MagicMock()
    env.lab_exists.return_value = True
    env.backend = "kathara"
    order: list[str] = []

    def _cleanup(meta_arg):
        order.append("sbx")
        assert meta_arg.get("agent_session_id") == agent_sid
        return MagicMock(did_work=True, sandbox_name=f"nika-{agent_sid}")

    def _undeploy():
        order.append("undeploy")

    env.undeploy.side_effect = _undeploy

    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.session_close.get_net_env_instance", return_value=env),
        patch(
            "nika.agents.sandbox.sbx.cleanup.cleanup_sbx_for_session",
            side_effect=_cleanup,
        ) as cleanup_mock,
    ):
        close_session(session_id=session_id, session_dir=session_dir)

    cleanup_mock.assert_called()
    assert order[0] == "sbx"
    assert "undeploy" in order
    # Must never target a sibling trial's opaque id.
    called_meta = cleanup_mock.call_args.args[0]
    assert called_meta["agent_session_id"] == agent_sid
    assert called_meta["session_id"] == session_id


@pytest.mark.unit
def test_sandbox_cleanup_skips_sessions_without_a_sandbox() -> None:
    from nika.agents.sandbox.backend import cleanup_sandbox_for_session

    # No sandbox_backend: no sandboxed agent ran, so no backend is asked.
    with patch(
        "nika.agents.sandbox.sbx.cleanup.cleanup_sbx_for_session"
    ) as sbx_cleanup:
        meta = {"session_id": "s1", "agent_session_id": "a1"}
        assert cleanup_sandbox_for_session(meta) is None
    sbx_cleanup.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    "status, retry_owner, expected",
    [
        ("finished", None, "finished"),
        ("aborted", None, "aborted"),
        ("error", "original", "error"),
        ("error", "replacement", "finished"),
    ],
)
def test_close_retries_leftover_lab_cleanup(
    tmp_path: Path, status, retry_owner, expected
) -> None:
    session_id = "simple_bgp__link_down__deadbeef__t01"
    session_dir = tmp_path / "results" / "trials" / session_id
    lab_name = "simple_bgp__leftover"
    _write_run_json(session_dir, session_id=session_id, lab_name=lab_name)

    store = SessionStore()
    run_file = session_dir / "run.json"
    running = dict(json.loads(run_file.read_text()), agent_session_id="original")
    run_file.write_text(json.dumps(running))
    store.create_session(running)
    store.delete_session(session_id)
    assert not (store.sessions_dir / f"{session_id}.json").exists()

    env = MagicMock()
    env.lab_exists.return_value = True
    env.backend = "kathara"
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.session_close.get_net_env_instance", return_value=env),
    ):
        close_session(session_id=session_id, session_dir=session_dir, status=status)
        first = json.loads(run_file.read_text())
        if retry_owner:
            # A stale running record from an interrupted close, or a new trial.
            store.create_session(dict(running, agent_session_id=retry_owner))
        close_session(session_id=session_id, session_dir=session_dir)

    assert env.undeploy.call_count == 2
    assert first["status"] == status
    final = json.loads(run_file.read_text())
    if retry_owner == "replacement":
        assert final["agent_session_id"] == retry_owner
    else:
        assert final == first
    assert final["status"] == store.index.get_row(session_id)["status"] == expected
    assert not (store.sessions_dir / f"{session_id}.json").exists()


@pytest.mark.unit
def test_wipe_force_clears_retired_scenario_and_continues(
    tmp_path: Path, monkeypatch
) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    db_path = tmp_path / "sessions.db"
    store = SessionStore(sessions_dir, db_path)
    monkeypatch.setattr(
        "nika.execution.session_close.SessionStore", lambda *args, **kwargs: store
    )
    monkeypatch.setattr(
        "nika.utils.session.SessionStore", lambda *args, **kwargs: store
    )

    session_dirs: dict[str, Path] = {}
    for session_id, scenario in (
        ("current-session", "dc_clos"),
        ("retired-session", "retired_scenario"),
    ):
        session_dir = tmp_path / "results" / session_id
        session_dirs[session_id] = session_dir
        session_dir.mkdir(parents=True)
        meta = {
            "session_id": session_id,
            "scenario_name": scenario,
            "lab_name": f"{scenario}__test",
            "session_dir": str(session_dir),
            "status": "running",
            "backend": "kathara",
            "scenario_params": {"backend": "kathara"},
        }
        (session_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        store.create_session(meta)

    assert store.list_running_sessions()[0]["session_id"] == "retired-session"

    env = MagicMock()
    env.lab_exists.return_value = False

    def load_env(scenario: str, **kwargs):
        if scenario == "retired_scenario":
            raise ValueError("Network environment 'retired_scenario' not found")
        return env

    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch(
            "nika.execution.session_close.get_net_env_instance",
            side_effect=load_env,
        ),
        patch("nika.execution.session_close.wipe_kathara_labs"),
        patch("nika.execution.session_close.wipe_all_containerlab_labs"),
        patch("nika.execution.session_close.wipe_runtime_artifacts", return_value=0),
    ):
        close_session(stop_all=True)

    assert store.list_running_sessions() == []
    for session_dir in session_dirs.values():
        run_meta = json.loads((session_dir / "run.json").read_text(encoding="utf-8"))
        assert run_meta["status"] == "finished"


@pytest.mark.unit
@pytest.mark.parametrize(
    "undeploy_error",
    [None, RuntimeError("docker daemon unavailable"), FileNotFoundError("clab")],
)
def test_cleanup_attempts_undeploy_before_removing_slot(
    tmp_path: Path, undeploy_error
) -> None:
    session_id = "simple_bgp__link_flap__cafebabe__t01"
    session_dir = tmp_path / "results" / "trials" / session_id
    _write_run_json(session_dir, session_id=session_id, lab_name="simple_bgp__stale")
    store = SessionStore()
    # A successful resume must work with only run.json. On undeploy failure,
    # the recovery record, index row, and slot directory must be retained for retry.
    if undeploy_error is not None:
        store.create_session(json.loads((session_dir / "run.json").read_text()))

    env = MagicMock()
    env.lab_exists.return_value = True
    env.backend = "kathara"
    env.undeploy.side_effect = undeploy_error
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.session_close.get_net_env_instance", return_value=env),
    ):
        removed = cleanup_benchmark_session(session_id, session_dir)

    env.undeploy.assert_called()
    if undeploy_error is None:
        assert removed is True
        assert not session_dir.exists()
        assert store.index.get_row(session_id) is None
        assert not (store.sessions_dir / f"{session_id}.json").exists()
    else:
        assert removed is False
        assert session_dir.is_dir()
        assert store.index.get_row(session_id) is not None
        assert (store.sessions_dir / f"{session_id}.json").is_file()
        # A retry after the backend recovers cleans up completely.
        env.undeploy.side_effect = None
        with (
            patch("nika.remote.config.is_remote_enabled", return_value=False),
            patch(
                "nika.execution.session_close.get_net_env_instance", return_value=env
            ),
        ):
            assert cleanup_benchmark_session(session_id, session_dir) is True
        assert not session_dir.exists()
        assert store.index.get_row(session_id) is None
        assert not (store.sessions_dir / f"{session_id}.json").exists()


@pytest.mark.unit
def test_clear_session_can_stamp_error_status(tmp_path: Path) -> None:
    from nika.utils.session import Session

    store = SessionStore()
    session_id = "llmd_lab__host_missing__t01"
    session_dir = tmp_path / "results" / "trials" / session_id
    session_dir.mkdir(parents=True)
    store.create_session(
        {
            "session_id": session_id,
            "scenario_name": "llmd_lab",
            "lab_name": "llmd_lab__x",
            "session_dir": str(session_dir),
            "status": "running",
            "backend": "kathara",
        }
    )
    session = Session()
    session.store = store
    session.session_id = session_id
    session.session_dir = str(session_dir)
    session.scenario_name = "llmd_lab"
    session.clear_session(status="error")

    run_meta = json.loads((session_dir / "run.json").read_text(encoding="utf-8"))
    assert run_meta["status"] == "error"
    assert run_meta.get("end_time")
    assert store.list_running_sessions() == []


@pytest.mark.unit
def test_close_does_not_delete_a_sibling_session_json(tmp_path: Path) -> None:
    store = SessionStore()
    sessions_dir = store.sessions_dir
    keep_id = "simple_bgp__link_flap__aaaa1111__t01"
    close_id = "simple_bgp__link_down__bbbb2222__t01"
    for sid, lab_name in (
        (keep_id, "simple_bgp__keep"),
        (close_id, "simple_bgp__close"),
    ):
        session_dir = tmp_path / "results" / "trials" / sid
        _write_run_json(session_dir, session_id=sid, lab_name=lab_name)
        store.create_session(
            {
                "session_id": sid,
                "scenario_name": "simple_bgp",
                "lab_name": lab_name,
                "session_dir": str(session_dir),
                "status": "running",
                "backend": "kathara",
                "scenario_params": {"lab_name": lab_name, "backend": "kathara"},
            }
        )

    env = MagicMock()
    env.lab_exists.return_value = True
    env.backend = "kathara"
    close_dir = tmp_path / "results" / "trials" / close_id
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.session_close.get_net_env_instance", return_value=env),
    ):
        with pytest.raises(ValueError, match="another directory"):
            close_session(session_id=keep_id, session_dir=close_dir)
        env.undeploy.assert_not_called()
        close_session(session_id=close_id, session_dir=close_dir)

    assert (sessions_dir / f"{keep_id}.json").exists()
    assert not (sessions_dir / f"{close_id}.json").exists()


@pytest.mark.unit
def test_registration_during_undeploy_keeps_new_session_running(tmp_path):
    sid = "reused"
    slot = tmp_path / "trials" / sid
    _write_run_json(slot, session_id=sid, lab_name="old")
    store = SessionStore()
    new = {
        "session_id": sid,
        "session_dir": str(tmp_path / "other"),
        "agent_session_id": "next",
    }
    env = MagicMock(backend="kathara")
    env.undeploy.side_effect = lambda: store.create_session(new, exclusive=True)
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.session_close.get_net_env_instance", return_value=env),
    ):
        assert not cleanup_benchmark_session(sid, slot)
    assert store.get_session(sid)["agent_session_id"] == "next"
    assert store.index.get_row(sid)["status"] == "running"
    assert (slot / "run.json").is_file()


@pytest.mark.unit
def test_empty_trial_does_not_close_a_standalone_session(tmp_path):
    sid = "shared"
    other = tmp_path / "results" / sid
    _write_run_json(other, session_id=sid, lab_name="unrelated")
    slot = tmp_path / "job" / "trials" / sid
    slot.mkdir(parents=True)
    with (
        patch(
            "nika.utils.session_resolve.resolve_results_root",
            return_value=other.parent,
        ),
        patch("nika.execution.session_close._stop_session_record") as stop,
    ):
        assert cleanup_benchmark_session(sid, slot)
    stop.assert_not_called()
    assert (other / "run.json").exists() and not slot.exists()


@pytest.mark.unit
def test_update_session_keeps_document_on_lookup_path(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    store.create_session(
        {
            "session_id": "alpha",
            "scenario_name": "simple_bgp",
            "lab_name": "lab-a",
            "status": "running",
        }
    )
    store.create_session(
        {
            "session_id": "beta",
            "scenario_name": "simple_bgp",
            "lab_name": "lab-b",
            "status": "running",
        }
    )
    store.update_session("alpha", {"session_id": "beta", "lab_name": "lab-a-updated"})

    assert store.get_session("alpha")["lab_name"] == "lab-a-updated"
    assert store.get_session("alpha")["session_id"] == "alpha"
    assert store.get_session("beta")["lab_name"] == "lab-b"


@pytest.mark.unit
def test_resolve_runtime_workdir_uses_backend_root(tmp_path: Path, monkeypatch) -> None:
    runtime_dir = tmp_path / "runtime"
    monkeypatch.setattr("nika.execution.session_close.runtime_dir", lambda: runtime_dir)
    clab_dir = tmp_path / "labs"
    monkeypatch.setattr("nika.execution.session_close.CLAB_RUNTIME_DIR", clab_dir)

    kathara_meta = {
        "lab_name": "k8s_lab__abc",
        "backend": "kathara",
        "scenario_params": {"lab_name": "k8s_lab__abc", "backend": "kathara"},
    }
    clab_meta = {
        "lab_name": "dc_clos__abc",
        "backend": "containerlab",
        "scenario_params": {"lab_name": "dc_clos__abc", "backend": "containerlab"},
    }

    assert (
        _resolve_runtime_workdir(kathara_meta)
        == runtime_dir / "kathara" / "k8s_lab__abc"
    )
    assert _resolve_runtime_workdir(clab_meta) == clab_dir / "dc_clos__abc"


@pytest.mark.unit
def test_remove_session_runtime_workdir_cleans_kathara_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    runtime_dir = tmp_path / "runtime"
    workdir = runtime_dir / "kathara" / "k8s_lab__leftover"
    workdir.mkdir(parents=True)
    (workdir / "kubeconfig.yaml").write_text("apiVersion: v1\n", encoding="utf-8")
    monkeypatch.setattr("nika.execution.session_close.runtime_dir", lambda: runtime_dir)
    monkeypatch.setattr(
        "nika.execution.session_close.RESULTS_DIR", tmp_path / "results"
    )

    meta = {
        "session_id": "k8s_lab__bgp_asn_misconfig__t01",
        "lab_name": "k8s_lab__leftover",
        "backend": "kathara",
        "session_dir": str(tmp_path / "results" / "trial"),
        "scenario_params": {"lab_name": "k8s_lab__leftover", "backend": "kathara"},
    }

    assert remove_session_runtime_workdir(meta) is True
    assert not workdir.exists()


@pytest.mark.unit
def test_mcp_session_meta_falls_back_to_run_json(tmp_path: Path, monkeypatch) -> None:
    from nika.mcp.session_context import get_session_meta

    session_id = "simple_bgp__link_down__feedface__t01"
    results_root = tmp_path / "results"
    session_dir = results_root / session_id
    lab_name = "simple_bgp__live"
    _write_run_json(session_dir, session_id=session_id, lab_name=lab_name)
    monkeypatch.setattr(
        "nika.utils.session_resolve.resolve_results_root",
        lambda _path=None: results_root,
    )
    monkeypatch.setenv("NIKA_SESSION_ID", session_id)

    meta = get_session_meta()
    assert meta["lab_name"] == lab_name
    assert meta["session_dir"] == str(session_dir)


@pytest.mark.unit
def test_cleanup_only_removes_lab_workdirs(tmp_path: Path, monkeypatch) -> None:
    from nika.execution.session_close import wipe_runtime_artifacts

    runtime = tmp_path / "runtime"
    labs = tmp_path / "labs"
    monkeypatch.setattr("nika.execution.session_close.runtime_dir", lambda: runtime)
    monkeypatch.setattr("nika.config.CLAB_RUNTIME_DIR", labs)
    login = runtime / "codex" / "auth.json"
    login.parent.mkdir(parents=True)
    login.write_text("keep")
    metrics = runtime / "metrics"
    metrics.mkdir()
    (runtime / "inspect.lock").touch()
    stale = runtime / "kathara" / "stale"
    stale.mkdir(parents=True)
    saved = runtime / "kathara" / "other" / "results" / "trial" / "run.json"
    saved.parent.mkdir(parents=True)
    saved.write_text("{}")
    assert not remove_session_runtime_workdir(
        {"runtime_workdir": saved.parents[2], "session_dir": tmp_path / "old-session"}
    )
    alias = tmp_path / "redirect"
    alias.symlink_to(stale.parent)
    assert not remove_session_runtime_workdir({"runtime_workdir": alias / "stale"})
    for metadata in (
        {"backend": "containerlab"},
        {"lab_name": "other"},
        {"session_dir": stale / "results"},
    ):
        assert not remove_session_runtime_workdir(
            {"runtime_workdir": stale, **metadata}
        )
    (login.parent / "profiles").mkdir()
    labs.symlink_to(login.parent)
    assert not remove_session_runtime_workdir({"runtime_workdir": str(login.parent)})
    assert wipe_runtime_artifacts() == 1
    assert not stale.exists()

    labs.unlink()
    labs.mkdir(mode=0o700)
    (labs / "stale").mkdir()
    (runtime / "kathara" / "alias").symlink_to(metrics)
    assert wipe_runtime_artifacts() == 1
    assert not (labs / "stale").exists()
    assert (login.parent / "profiles").is_dir() and login.read_text() == "keep"
    assert metrics.exists() and (runtime / "inspect.lock").exists()
    assert saved.read_text() == "{}"


@pytest.mark.unit
def test_wipe_cleans_fault_helpers_before_backend_labs() -> None:
    from nika.execution.session_close import (
        wipe_all_containerlab_labs,
        wipe_kathara_labs,
    )

    with (
        patch("nika.runtime.shared.containers.remove_lab_helpers") as helpers,
        patch("Kathara.manager.Kathara.Kathara.get_instance") as kathara,
    ):
        order = MagicMock()
        order.attach_mock(helpers, "helpers")
        order.attach_mock(kathara.return_value.wipe, "wipe")
        wipe_kathara_labs()
        assert [call[0] for call in order.mock_calls] == ["helpers", "wipe"]
        helpers.assert_called_once_with(all_labs=True)

    with (
        patch("nika.runtime.shared.host_tc.HostTcController.cleanup_lab") as workers,
        patch("nika.execution.session_close.subprocess.run") as run,
    ):
        run.return_value.returncode = 0
        order = MagicMock()
        order.attach_mock(workers, "workers")
        order.attach_mock(run, "backend")
        wipe_all_containerlab_labs()
        workers.assert_called_once_with(all_labs=True)
        assert [call[0] for call in order.mock_calls] == [
            "workers",
            "backend",
            "backend",
        ]


@pytest.mark.unit
def test_wipe_removes_orphaned_holders_without_kathara() -> None:
    from nika.execution.session_close import wipe_kathara_labs

    with (
        patch("nika.runtime.shared.containers.docker_client") as client,
        patch.dict("sys.modules", {"Kathara.manager.Kathara": None}),
    ):
        holder = MagicMock()
        client.return_value.containers.list.return_value = [holder]
        wipe_kathara_labs()
        client.return_value.containers.list.assert_called_once_with(
            all=True, filters={"label": "nika.lab_name"}, ignore_removed=True
        )
        holder.remove.assert_called_once_with(force=True, v=True)


@pytest.mark.unit
def test_remote_bulk_and_single_close_never_clean_local_only_sandboxes(
    tmp_path: Path, monkeypatch
) -> None:
    """P0.6: remote close must filter/validate mirrors before sandbox cleanup."""
    store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    monkeypatch.setattr(
        "nika.execution.session_close.SessionStore", lambda *args, **kwargs: store
    )
    local_dir = tmp_path / "results" / "local-session"
    remote_dir = tmp_path / "results" / "remote-session"
    local_dir.mkdir(parents=True)
    remote_dir.mkdir(parents=True)
    local_meta = {
        "session_id": "local-session",
        "agent_session_id": "agent-local-1",
        "scenario_name": "simple_bgp",
        "session_dir": str(local_dir),
        "status": "running",
        "sandbox_backend": "sbx",
    }
    remote_meta = {
        "session_id": "remote-session",
        "agent_session_id": "agent-remote-1",
        "scenario_name": "simple_bgp",
        "session_dir": str(remote_dir),
        "status": "running",
        "sandbox_backend": "sbx",
        "remote": True,
    }
    store.create_session(local_meta)
    store.create_session(remote_meta)

    cleaned: list[str] = []
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=True),
        patch(
            "nika.execution.session_close.cleanup_session_sandbox",
            side_effect=lambda meta, *, session_id: cleaned.append(
                f"{session_id}:{meta.get('agent_session_id')}"
            ),
        ),
        patch("nika.remote.workflows.remote_close_session") as remote_close,
    ):
        close_session(stop_all=True)

        assert cleaned == ["remote-session:agent-remote-1"]
        remote_close.assert_called_once_with(
            session_id=None, undeploy=True, stop_all=True, status="finished"
        )
        # Local session runtime record must remain untouched.
        assert store.get_session("local-session")["agent_session_id"] == "agent-local-1"

        # Single-session remote close must reject a local-only ID before touching sandbox.
        cleaned.clear()
        remote_close.reset_mock()
        with pytest.raises(ValueError, match="local session"):
            close_session(session_id="local-session")
        assert cleaned == []
        remote_close.assert_not_called()

        # Unqualified single-session remote close selects only the remote mirror.
        close_session()
        assert cleaned == ["remote-session:agent-remote-1"]
        remote_close.assert_called_once_with(
            session_id="remote-session",
            undeploy=True,
            stop_all=False,
            status="finished",
        )
