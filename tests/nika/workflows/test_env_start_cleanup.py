"""Unit tests for lab cleanup when env start fails or is interrupted."""

from __future__ import annotations

import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from nika.execution.env_start import start_net_env
from nika.net_env.contract import ValidationContract

pytestmark = pytest.mark.unit


def _run_start_expecting(
    *,
    tmp_path: Path,
    session_id: str,
    verify_side_effect: BaseException,
    lab_exists: bool,
    close_side_effect: BaseException | None = None,
):
    env = MagicMock()
    env.name = "simple_bgp__x"
    env.lab_exists.return_value = lab_exists
    env.metadata = {}
    session = MagicMock()
    session.session_dir = str(tmp_path / "session")
    session.agent_session_id = "agent"
    session.store.get_session.return_value = dict(
        session_id=session_id, session_dir=session.session_dir, agent_session_id="agent"
    )

    with ExitStack() as stack:
        stack.enter_context(
            patch("nika.remote.config.is_remote_enabled", return_value=False)
        )
        stack.enter_context(
            patch("nika.execution.env_start.get_net_env_instance", return_value=env)
        )
        stack.enter_context(
            patch(
                "nika.execution.env_start.verify_lab_with_retry",
                side_effect=verify_side_effect,
            )
        )
        stack.enter_context(
            patch("nika.execution.env_start.Session", return_value=session)
        )
        stack.enter_context(patch("nika.execution.env_start.bind_session_dir"))
        stack.enter_context(patch("nika.execution.env_start.log_event"))
        stack.enter_context(patch("nika.execution.env_start.log_error_event"))
        close_mock = stack.enter_context(
            patch(
                "nika.execution.session_close.close_session",
                side_effect=close_side_effect,
            )
        )
        with pytest.raises(type(verify_side_effect)):
            start_net_env("simple_bgp", None, session_id=session_id)
    return env, close_mock


def test_start_net_env_closes_session_on_keyboard_interrupt(tmp_path: Path) -> None:
    session_id = "20260101-000000-test-abcdef"
    _env, close_mock = _run_start_expecting(
        tmp_path=tmp_path,
        session_id=session_id,
        verify_side_effect=KeyboardInterrupt(),
        lab_exists=False,
    )
    close_mock.assert_called_once_with(
        session_id=session_id,
        expected_agent_session_id="agent",
        expected_session_dir=str(tmp_path / "session"),
        undeploy=True,
        status="aborted",
    )


def test_start_net_env_closes_session_on_verify_error(tmp_path: Path) -> None:
    session_id = "20260101-000000-test-fedcba"
    _env, close_mock = _run_start_expecting(
        tmp_path=tmp_path,
        session_id=session_id,
        verify_side_effect=RuntimeError("verify failed"),
        lab_exists=True,
    )
    close_mock.assert_called_once_with(
        session_id=session_id,
        expected_agent_session_id="agent",
        expected_session_dir=str(tmp_path / "session"),
        undeploy=True,
        status="error",
    )


def test_cleanup_falls_back_to_undeploy_when_close_fails(tmp_path: Path) -> None:
    session_id = "20260101-000000-test-fallback"
    env, close_mock = _run_start_expecting(
        tmp_path=tmp_path,
        session_id=session_id,
        verify_side_effect=RuntimeError("boom"),
        lab_exists=True,
        close_side_effect=RuntimeError("close failed"),
    )
    close_mock.assert_called_once_with(
        session_id=session_id,
        expected_agent_session_id="agent",
        expected_session_dir=str(tmp_path / "session"),
        undeploy=True,
        status="error",
    )
    env.undeploy.assert_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_static_validation_requires_explicit_opt_in(
    tmp_path: Path, enabled: bool
) -> None:
    env = MagicMock()
    env.name = "simple_bgp__x"
    env.lab_exists.return_value = True
    env.metadata = {}
    env.get_validation_contract.return_value = ValidationContract(
        contract_id="simple_bgp.baseline",
        scenario="simple_bgp",
        design_source={},
        intents=(),
    )
    session = MagicMock()
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    session.session_dir = str(session_dir)

    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.env_start.get_net_env_instance", return_value=env),
        patch("nika.execution.env_start.verify_lab_with_retry", return_value=None),
        patch("nika.execution.env_start.Session", return_value=session),
        patch("nika.execution.env_start.bind_session_dir"),
        patch("nika.execution.env_start.log_event"),
        patch("nika.execution.env_start.run_static_validation", return_value={}) as run,
    ):
        start_net_env(
            "simple_bgp",
            None,
            redeploy=False,
            static_validation=enabled,
        )

    assert run.called is enabled


def test_yaml_static_validation_setting_enables_batfish(
    tmp_path: Path,
) -> None:
    env = MagicMock()
    env.name = "simple_bgp__x"
    env.lab_exists.return_value = True
    env.metadata = {}
    env.get_validation_contract.return_value = ValidationContract(
        contract_id="simple_bgp.baseline",
        scenario="simple_bgp",
        design_source={},
        intents=(),
    )
    session = MagicMock()
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    session.session_dir = str(session_dir)

    from types import SimpleNamespace

    config = SimpleNamespace(
        nika=SimpleNamespace(static_validation=SimpleNamespace(enabled=True))
    )
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.env_start.get_run_config", return_value=config),
        patch("nika.execution.env_start.get_net_env_instance", return_value=env),
        patch("nika.execution.env_start.verify_lab_with_retry", return_value=None),
        patch("nika.execution.env_start.Session", return_value=session),
        patch("nika.execution.env_start.bind_session_dir"),
        patch("nika.execution.env_start.log_event"),
        patch("nika.execution.env_start.run_static_validation", return_value={}) as run,
    ):
        start_net_env("simple_bgp", None, redeploy=False)

    run.assert_called_once()


@pytest.mark.parametrize("defer_background", [False, True])
@pytest.mark.parametrize("defer_business", [False, True])
def test_pingmesh_sampling_starts_after_workloads(
    tmp_path, defer_background, defer_business
):
    from nika.traffic.profiles import normalize_traffic
    from nika.traffic.workload import BusinessWorkload, Workload, WorkloadProcess

    actions = []
    env = MagicMock()
    env.name = "simple_bgp__startup"
    env.lab_exists.return_value = True
    env.metadata = {}
    env.get_validation_contract.return_value = ValidationContract(
        contract_id="simple_bgp.baseline",
        scenario="simple_bgp",
        design_source={},
        intents=(),
    )
    service = WorkloadProcess("pc1", "web_service", "web", traffic_source=False)
    browser = WorkloadProcess("pc2", "browser", "browser")
    env.business_workload.return_value = BusinessWorkload((service, browser))
    background = Workload((WorkloadProcess("pc1", "object_sync", "backup-agent"),))
    env.start_traffic_programs.side_effect = lambda plan: actions.append(plan.processes)
    env.seal_baseline.side_effect = lambda: actions.append("seal")

    def start_window(*_, started_at):
        # Telemetry config is saved with the baseline; the PingMesh window
        # opens after the traffic starts.
        expected = [
            "telemetry",
            "seal",
            (service,) if defer_business else (service, browser),
            "cleanup",
        ]
        if not defer_background:
            expected.append(background.processes)
        assert actions == expected
        assert started_at >= fence_floor
        actions.append("latency_window")

    session = MagicMock()
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    session.session_dir = str(session_dir)
    profile = normalize_traffic({"pattern": "uniform", "load_mbps": 1.0})
    fence_floor = time.time()

    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.env_start.get_net_env_instance", return_value=env),
        patch("nika.execution.env_start.apply_telemetry", return_value={}),
        patch(
            "nika.execution.env_start._configure_telemetry",
            side_effect=lambda *_, **__: actions.append("telemetry"),
        ),
        patch(
            "nika.execution.env_start._initialize_pingmesh_latency",
            side_effect=start_window,
        ),
        patch("nika.execution.env_start.verify_lab_with_retry", return_value=None),
        patch("nika.execution.env_start.Session", return_value=session),
        patch("nika.execution.env_start.bind_session_dir"),
        patch("nika.execution.env_start.log_event"),
        patch(
            "nika.execution.env_start.stop_background_traffic",
            side_effect=lambda env: actions.append("cleanup"),
        ),
        patch(
            "nika.execution.env_start.prepare_background_traffic",
            return_value=(profile, background),
        ) as prepare,
    ):
        start_net_env(
            "simple_bgp",
            None,
            redeploy=False,
            static_validation=False,
            telemetry=["pingmesh"],
            traffic=profile.case_value(),
            defer_background_traffic=defer_background,
            defer_business_traffic=defer_business,
        )
    assert prepare.call_count == int(not defer_background)
    assert actions[-1] == "latency_window"


@pytest.mark.parametrize("stage", ["contract", "verify", "interrupt"])
def test_start_failure_survives_secondary_errors_and_closes_only_its_session(
    tmp_path, stage
):
    env = MagicMock(name="lab")
    env.name = "simple_bgp__startup"
    env.metadata = {}
    env.lab_exists.side_effect = [True, OSError("lab lookup failed")]
    error = (
        KeyboardInterrupt() if stage == "interrupt" else ValueError("startup failed")
    )
    if stage == "contract":
        env.get_validation_contract.return_value.write.side_effect = error
    else:
        env.get_validation_contract.return_value = None
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.env_start.get_net_env_instance", return_value=env),
        patch("nika.execution.env_start.Session") as session,
        patch("nika.execution.env_start.bind_session_dir"),
        patch("nika.execution.env_start._start_resource_monitoring"),
        patch("nika.execution.env_start.verify_lab_with_retry", side_effect=error),
        patch(
            "nika.execution.env_start.log_error_event", side_effect=OSError("disk full")
        ),
        patch("nika.execution.session_close.close_session") as close,
        pytest.raises(type(error)) as caught,
    ):
        session.return_value.session_dir = str(tmp_path)
        session.return_value.agent_session_id = "own-agent"
        start_net_env("simple_bgp", None, session_id="own-session", redeploy=False)
    assert caught.value is error
    close.assert_called_once_with(
        session_id="own-session",
        expected_agent_session_id="own-agent",
        expected_session_dir=str(tmp_path),
        undeploy=True,
        status="aborted" if stage == "interrupt" else "error",
    )
    if stage == "contract":
        env.deploy.assert_not_called()


@pytest.mark.parametrize("cached", [False, True])
def test_kathara_connection_failure_precedes_session_registration(tmp_path, cached):
    from nika.utils.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions", tmp_path / "index.db")
    with (
        patch("nika.utils.session.SessionStore", return_value=store),
        patch("Kathara.manager.Kathara.Kathara.get_instance") as connect,
        pytest.raises(OSError, match="daemon offline"),
    ):
        probe = connect.return_value.get_machines_api_objects if cached else connect
        probe.side_effect = OSError("daemon offline")
        start_net_env("dc_clos", "s", session_id="offline", result_dir=tmp_path)
    assert not store.list_all_sessions()
    assert not (tmp_path / "offline" / "run.json").exists()


def test_failed_run_file_write_removes_its_partial_session(tmp_path):
    from nika.utils.session import Session
    from nika.utils.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions", tmp_path / "index.db")
    with patch("nika.utils.session.SessionStore", return_value=store):
        session = Session()
    with (
        patch("nika.utils.session.write_json_atomic", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        session.init_session(
            session_id="partial",
            session_dir=tmp_path / "run",
            scenario_name="simple_bgp",
            lab_name="simple_bgp__own",
            scenario_topo_size=None,
        )
    assert store.list_running_sessions() == []


def test_duplicate_registration_preserves_original_session(tmp_path):
    from nika.utils.session import Session
    from nika.utils.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions", tmp_path / "index.db")
    with patch("nika.utils.session.SessionStore", return_value=store):
        params = dict(
            session_id="same",
            session_dir=tmp_path / "run",
            scenario_name="simple_bgp",
            scenario_topo_size=None,
        )
        Session().init_session(lab_name="original", **params)
        before = store.get_session("same"), store.list_running_sessions()
        original_run = (tmp_path / "run/run.json").read_bytes()
        with pytest.raises(FileExistsError):
            Session().init_session(lab_name="other", **params)
        assert before == (store.get_session("same"), store.list_running_sessions())
        assert (tmp_path / "run/run.json").read_bytes() == original_run


@pytest.mark.parametrize("existing", [False, True])
def test_registration_failure_only_removes_new_lab_directory(
    tmp_path, monkeypatch, existing
):
    import nika.config as config
    from nika.utils.session import Session
    from nika.utils.session_store import SessionStore

    monkeypatch.setattr(config, "CLAB_RUNTIME_DIR", tmp_path / "clab")
    env = MagicMock()
    env.name = "min3clos__own"
    env.metadata = {}
    env.probe_intent.return_value = None
    env.runtime_workdir = None
    path = config.CLAB_RUNTIME_DIR / env.name
    if existing:
        path.mkdir(parents=True)
        (path / "sentinel").touch()

    def prepare():
        env.runtime_workdir = config.clab_workdir(env.name)

    env.prepare_runtime_files.side_effect = prepare
    store = SessionStore(tmp_path / "sessions", tmp_path / "index.db")
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.env_start.get_net_env_instance", return_value=env),
        patch("nika.utils.session.SessionStore", return_value=store),
        patch.object(Session, "_write_run_json", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        start_net_env(
            "min3clos", None, backend="containerlab", session_dir=str(tmp_path / "run")
        )
    assert store.list_running_sessions() == []
    assert path.exists() == existing
    assert (path / "sentinel").exists() == existing


@pytest.mark.parametrize("leftovers", [False, True])
def test_startup_cleanup_releases_session_only_after_teardown(tmp_path, leftovers):
    from nika.utils.session import Session
    from nika.utils.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions", tmp_path / "index.db")
    env = MagicMock()
    env.name = "simple_bgp__own"
    env.metadata = {}
    env.probe_intent.return_value = None
    env.lab_exists.return_value = False
    env.get_runtime.return_value.has_leftover_resources.return_value = leftovers
    env.undeploy.side_effect = OSError("backend unavailable")
    env.topology_file = env.runtime_workdir = None
    env.get_validation_contract.return_value.write.side_effect = OSError(
        "contract failed"
    )
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.env_start.get_net_env_instance", return_value=env),
        patch("nika.execution.env_start.bind_session_dir"),
        patch("nika.execution.env_start._start_resource_monitoring"),
        patch("nika.utils.session.SessionStore", return_value=store),
        patch.object(
            Session, "_write_run_json", side_effect=[None, OSError("disk full")]
        ),
        patch(
            "nika.execution.session_close.close_session",
            side_effect=OSError("disk full"),
        ),
        pytest.raises(OSError, match="contract failed") as failed,
    ):
        start_net_env(
            "simple_bgp", None, session_id="failed", session_dir=str(tmp_path / "run")
        )
    if leftovers:
        from tests.support.failure_e2e import FailureE2ECase, run_failure_case

        # A later successful deployment must not hide this failed rollback.
        with (
            patch(
                "tests.support.integration_base.start_net_env", side_effect=failed.value
            ) as start,
            pytest.raises(OSError, match="contract failed"),
        ):
            run_failure_case(FailureE2ECase("link_flap", "k8s_lab"))
        start.assert_called_once()
        env.undeploy.assert_called_once()
        assert store.get_session("failed")["lab_name"] == env.name
        assert store.get_unique_running_session()["session_id"] == "failed"
    else:
        env.undeploy.assert_not_called()
        assert store.list_running_sessions() == []
        assert store.index.get_row("failed")["status"] == "error"


def test_resource_monitoring_missing_dependency_is_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nika.execution import monitoring_hooks
    from nika.execution.env_start import _start_resource_monitoring

    def _boom() -> bool:
        raise RuntimeError("exporter unavailable")

    session = MagicMock()
    monkeypatch.setattr(monitoring_hooks, "_start_monitoring", _boom)
    with patch("nika.execution.env_start.log_error_event") as log_err:
        _start_resource_monitoring(session, "sid-missing-metrics")

    log_err.assert_called_once()
    assert log_err.call_args.args[0] == "observability_failed"
    session.update_session.assert_not_called()


def test_start_net_env_retries_once_on_clean_container_startup_exit(
    tmp_path: Path,
) -> None:
    envs = []

    def build_env(_canonical: str, **kwargs):
        env = MagicMock()
        env.name = kwargs["lab_name"]
        env.lab_exists.return_value = False
        env.metadata = {}
        env.get_validation_contract.return_value = None
        env.business_workload.return_value = None
        envs.append(env)
        return env

    sessions = []

    def build_session():
        idx = len(sessions)
        session = MagicMock()
        session.session_dir = str(tmp_path / f"session-{idx}")
        session.agent_session_id = f"agent-{idx}"
        session.store.get_session.return_value = dict(
            session_id=f"sid-{idx}",
            session_dir=session.session_dir,
            agent_session_id=session.agent_session_id,
        )
        sessions.append(session)
        return session

    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.env_start.get_net_env_instance", side_effect=build_env),
        patch(
            "nika.execution.env_start.verify_lab_with_retry",
            side_effect=[
                RuntimeError("k3s node 'worker1' exited during startup: ExitCode 1"),
                None,
            ],
        ) as verify_mock,
        patch("nika.execution.env_start.Session", side_effect=build_session),
        patch("nika.execution.env_start.bind_session_dir"),
        patch("nika.execution.env_start.log_event"),
        patch("nika.execution.env_start.log_error_event"),
        patch("nika.execution.env_start.log_warning_event") as warn_mock,
        patch("nika.execution.session_close.close_session") as close_mock,
    ):
        sid = start_net_env("simple_bgp", None)

    assert sid
    assert len(envs) == 2
    assert envs[0].name != envs[1].name
    assert verify_mock.call_count == 2
    close_mock.assert_called_once()
    warn_mock.assert_called_once()
    assert warn_mock.call_args.args[0] == "env_start_retry"
