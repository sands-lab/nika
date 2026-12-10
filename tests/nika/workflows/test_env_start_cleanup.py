"""Unit tests for lab cleanup when env start fails or is interrupted."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from nika.net_env.contract import ValidationContract
from nika.workflows.env.start import start_net_env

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

    with ExitStack() as stack:
        stack.enter_context(
            patch("nika.remote.config.is_remote_enabled", return_value=False)
        )
        stack.enter_context(
            patch("nika.workflows.env.start.get_net_env_instance", return_value=env)
        )
        stack.enter_context(
            patch(
                "nika.workflows.env.start.verify_lab_with_retry",
                side_effect=verify_side_effect,
            )
        )
        stack.enter_context(
            patch("nika.workflows.env.start.Session", return_value=session)
        )
        stack.enter_context(patch("nika.workflows.env.start.bind_session_dir"))
        stack.enter_context(patch("nika.workflows.env.start.log_event"))
        stack.enter_context(patch("nika.workflows.env.start.log_error_event"))
        close_mock = stack.enter_context(
            patch(
                "nika.workflows.session.close.close_session",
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
        session_id=session_id, undeploy=True, status="aborted"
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
        session_id=session_id, undeploy=True, status="error"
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
        session_id=session_id, undeploy=True, status="error"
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
        patch("nika.workflows.env.start.get_net_env_instance", return_value=env),
        patch("nika.workflows.env.start.apply_telemetry", return_value={}),
        patch("nika.workflows.env.start._configure_telemetry"),
        patch("nika.workflows.env.start._initialize_pingmesh_latency"),
        patch("nika.workflows.env.start.verify_lab_with_retry", return_value=None),
        patch("nika.workflows.env.start.Session", return_value=session),
        patch("nika.workflows.env.start.bind_session_dir"),
        patch("nika.workflows.env.start.log_event"),
        patch("nika.workflows.env.start.run_static_validation", return_value={}) as run,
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
        patch("nika.workflows.env.start.get_run_config", return_value=config),
        patch("nika.workflows.env.start.get_net_env_instance", return_value=env),
        patch("nika.workflows.env.start.apply_telemetry", return_value={}),
        patch("nika.workflows.env.start._configure_telemetry"),
        patch("nika.workflows.env.start._initialize_pingmesh_latency"),
        patch("nika.workflows.env.start.verify_lab_with_retry", return_value=None),
        patch("nika.workflows.env.start.Session", return_value=session),
        patch("nika.workflows.env.start.bind_session_dir"),
        patch("nika.workflows.env.start.log_event"),
        patch("nika.workflows.env.start.run_static_validation", return_value={}) as run,
    ):
        start_net_env("simple_bgp", None, redeploy=False)

    run.assert_called_once()


@pytest.mark.parametrize("defer_background", [False, True])
def test_baseline_is_sealed_after_started_workloads(tmp_path, defer_background):
    from types import SimpleNamespace

    from nika.traffic.profiles import normalize_traffic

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
    env.start_business_workload.side_effect = lambda **kw: actions.append("business")

    def seal():
        assert actions == (
            ["business", "latency_window"]
            if defer_background
            else ["business", "background", "latency_window"]
        )
        actions.append("sealed")

    env.seal_baseline.side_effect = seal
    session = MagicMock()
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    session.session_dir = str(session_dir)
    profile = normalize_traffic({"pattern": "uniform", "load_mbps": 1.0})

    def background(*args):
        actions.append("background")
        return profile, SimpleNamespace(processes=(), nodes=())

    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.workflows.env.start.get_net_env_instance", return_value=env),
        patch("nika.workflows.env.start.apply_telemetry", return_value={}),
        patch("nika.workflows.env.start._configure_telemetry"),
        patch(
            "nika.workflows.env.start._initialize_pingmesh_latency",
            side_effect=lambda *_: actions.append("latency_window"),
        ),
        patch("nika.workflows.env.start.verify_lab_with_retry", return_value=None),
        patch("nika.workflows.env.start.Session", return_value=session),
        patch("nika.workflows.env.start.bind_session_dir"),
        patch("nika.workflows.env.start.log_event"),
        patch("nika.workflows.env.start.stop_background_traffic"),
        patch(
            "nika.workflows.env.start.start_background_traffic", side_effect=background
        ),
    ):
        start_net_env(
            "simple_bgp",
            None,
            redeploy=False,
            static_validation=False,
            telemetry=["pingmesh"],
            traffic=profile.case_value(),
            defer_background_traffic=defer_background,
        )
    assert actions[-1] == "sealed"
