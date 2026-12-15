"""Unit tests for NIKA Remote config, artifacts, API, and workflow branching."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from starlette.testclient import TestClient

from nika.remote.api import create_remote_app
from nika.remote.artifacts import pack_session_dir, unpack_session_dir
from nika.remote.client import RemoteClient
from nika.remote.config import (
    ENV_REMOTE_SERVER,
    RemoteConfig,
    is_remote_enabled,
)
from nika.remote.handlers import handle_env_start, handle_failure_inject
from nika.remote.protocol import (
    EnvStartRequest,
    EnvStartResponse,
    FailureInjectRequest,
)
from nika.run_config.loader import reset_run_config, set_run_config
from nika.run_config.schema import RunConfig

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("restore", "bound", "history"),
    [
        (True, False, False),
        (False, True, True),
        (True, True, False),
        (True, False, True),
    ],
)
def test_rebind_recovers_protocols_and_preserves_injected_snapshots(
    tmp_path, restore, bound, history
):
    from nika.remote import handlers
    from nika.remote.protocol import SessionRebindRequest
    from nika.utils.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    original = tmp_path / "image"
    original.mkdir()
    store.create_session(
        {
            "session_id": "image",
            "session_dir": str(original),
            "failure_injections": [{"fault": "injected"}] if history else [],
        }
    )
    env = MagicMock()
    env.post_restore.return_value = True
    binding = (object(), object()) if bound else None
    with (
        patch.object(handlers, "SessionStore", return_value=store),
        patch.object(handlers, "Session"),
        patch.object(handlers, "bound_injected_problem", return_value=binding),
        patch.object(handlers, "bind_injected_problem"),
        patch.object(handlers, "clear_injected_problem"),
        patch.object(handlers, "bind_session_dir"),
        patch.object(handlers, "log_event"),
        patch("nika.workflows.session.close.session_net_env", return_value=env),
    ):
        request = SessionRebindRequest(session_id="trial", restore_runtime=restore)
        result = handlers.handle_session_rebind("image", request)
        assert result.session_id == "trial"
        assert result.session["runtime_restored"] is restore
        assert (tmp_path / "trial").is_dir()
        assert not original.exists()
        assert store.get_session("trial")["failure_injections"] == (
            [{"fault": "injected"}] if history else []
        )
        with pytest.raises(FileNotFoundError):
            store.get_session("image")
    assert env.post_restore.call_count == int(restore)


@pytest.mark.parametrize("restored", [False, True])
def test_recovered_protocols_require_complete_verification(restored):
    from nika.remote import handlers

    env = object()
    with (
        patch.object(handlers, "SessionStore") as store,
        patch.object(handlers, "bind_session_dir"),
        patch.object(handlers, "log_event"),
        patch("nika.workflows.session.close.session_net_env", return_value=env),
        patch("nika.net_env.verify.verify_lab_with_retry", return_value={}) as verify,
    ):
        store.return_value.get_session.return_value = {
            "status": "running",
            "session_dir": "/owned",
            "runtime_restored": restored,
        }
        handlers.handle_session_verify("owned")
    verify.assert_called_once_with(env, full=restored)


@pytest.mark.parametrize(
    "snapshot,exporters_ready,scrape_at,ready",
    [
        (
            {
                "summary": {"observed_targets": 2, "latency_status": "verified"},
                "anomalies": [],
            },
            True,
            11,
            True,
        ),
        (
            {
                "summary": {"observed_targets": 2, "latency_status": "unverified"},
                "anomalies": [],
            },
            True,
            11,
            True,
        ),
        ({"summary": {"observed_targets": 2}, "anomalies": []}, True, 9, False),
        ({"summary": {"observed_targets": 2}, "anomalies": []}, False, 11, False),
        (
            {"summary": {"anomaly_count": 1}, "anomalies": ["unreachable"]},
            True,
            11,
            False,
        ),
        (RuntimeError("No recorded probe samples are available yet."), True, 11, False),
    ],
)
def test_restored_mesh_requires_readable_healthy_history(
    snapshot, exporters_ready, scrape_at, ready
):
    from nika.remote import handlers

    api = object()
    with (
        patch.object(handlers, "SessionStore") as store,
        patch.object(handlers, "bind_session_dir"),
        patch.object(handlers, "log_event"),
        patch.object(handlers.time, "time", return_value=10),
        patch("nika.workflows.session.close.session_net_env"),
        patch("nika.net_env.verify.verify_lab_with_retry", return_value={}),
        patch("nika.telemetry.telemetry_ready_timeout", return_value=0),
        patch("nika.telemetry.telemetry_running", return_value=exporters_ready),
        patch(
            "nika.service.pingmesh.baseline.capture_latency_baseline", return_value={}
        ),
        patch("nika.service.lab.host_api.create_host_api", return_value=api),
        patch(
            "nika.service.kathara.prometheus_api.prometheus_query_for",
            return_value=[{"value": scrape_at}],
        ) as fresh,
        patch("nika.service.pingmesh.recorded.recorded_mesh") as read,
    ):
        store.return_value.get_session.return_value = {
            "status": "running",
            "session_dir": "/owned",
            "lab_name": "owned-lab",
            "backend": "kathara",
            "runtime_restored": True,
            "scenario_params": {"telemetry": ["pingmesh"]},
            "metadata": {"telemetry": {"devices": {}}},
        }
        # A new completed scrape can report failure after saved successes were read.
        read.return_value = {"anomalies": []}

        def completed_scrape(*_args, **_kwargs):
            if isinstance(snapshot, Exception):
                read.side_effect = snapshot
            else:
                read.return_value = snapshot
            return [{"value": scrape_at}]

        fresh.side_effect = completed_scrape
        if ready:
            result = handlers.handle_session_verify("owned")
            assert result["ready"] is True
            assert result["verified"] is (
                snapshot["summary"]["latency_status"] == "verified"
            )
            if not result["verified"]:
                assert result["checks"]["pingmesh_latency"] is None
        else:
            with pytest.raises(RuntimeError, match="Pingmesh is not ready"):
                handlers.handle_session_verify("owned")
        if exporters_ready and scrape_at >= 10:
            assert read.call_args.args == (api,)
        else:
            read.assert_not_called()


@pytest.fixture(autouse=True)
def _clear_run_config(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_run_config()
    monkeypatch.delenv(ENV_REMOTE_SERVER, raising=False)
    yield
    reset_run_config()


def _enable_remote(url: str = "http://lab.example:8700") -> None:
    set_run_config(
        RunConfig.model_validate({"nika": {"remote": {"enabled": True, "url": url}}})
    )


def test_is_remote_enabled_requires_url() -> None:
    set_run_config(
        RunConfig.model_validate({"nika": {"remote": {"enabled": True, "url": None}}})
    )
    assert is_remote_enabled() is False
    _enable_remote()
    assert is_remote_enabled() is True


def test_is_remote_enabled_false_on_server(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_remote()
    monkeypatch.setenv(ENV_REMOTE_SERVER, "1")
    assert is_remote_enabled() is False


def test_gateway_url_uses_remote_host() -> None:
    cfg = RemoteConfig(
        enabled=True,
        url="http://10.0.0.5:8700",
        artifact_root="",
    )
    assert cfg.gateway_url(9123) == "http://10.0.0.5:9123"


def test_pack_unpack_session_dir(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "run.json").write_text('{"session_id":"s1"}', encoding="utf-8")
    nested = src / "nested"
    nested.mkdir()
    (nested / "gt.json").write_text("{}", encoding="utf-8")

    blob = pack_session_dir(src)
    dest = tmp_path / "dest"
    unpack_session_dir(blob, dest)
    assert (dest / "run.json").read_text(encoding="utf-8") == '{"session_id":"s1"}'
    assert (dest / "nested" / "gt.json").is_file()


def test_unpack_keeps_local_log_lines(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "nika.jsonl").write_text('{"e":"env_start"}\n{"e":"inject"}\n')
    (src / "run.json").write_text('{"v":2}')
    dest = tmp_path / "dest"
    dest.mkdir()
    # The agent host already pulled env_start and logged its own agent_start.
    (dest / "nika.jsonl").write_text('{"e":"env_start"}\n{"e":"agent_start"}\n')
    (dest / "run.json").write_text('{"v":1}')

    unpack_session_dir(pack_session_dir(src), dest)

    assert (dest / "nika.jsonl").read_text().splitlines() == [
        '{"e":"env_start"}',
        '{"e":"agent_start"}',
        '{"e":"inject"}',
    ]
    assert (dest / "run.json").read_text() == '{"v":2}'


def test_mcp_attach_serves_the_session_backend() -> None:
    from nika.remote import handlers
    from nika.remote.protocol import McpAttachRequest

    meta = {
        "status": "running",
        "scenario_name": "isp_pdh",
        "backend": "containerlab",
        "agent_session_id": "20260101-120000-a-abcdef",
    }
    state = handlers.RemoteHandlerState()
    with (
        patch.object(handlers, "SessionStore") as store,
        patch.object(handlers, "get_handler_state", return_value=state),
        patch.object(state, "attach_gateway") as attach,
    ):
        store.return_value.get_session.return_value = meta
        handlers.handle_mcp_attach("s1", McpAttachRequest())
    # Without the backend, a multi-backend scenario falls back to Kathara's
    # MCP servers and the agent's Containerlab tools are missing.
    assert attach.call_args.kwargs["backend"] == "containerlab"


def test_handle_env_start_logs(caplog: pytest.LogCaptureFixture) -> None:
    with (
        caplog.at_level(logging.INFO, logger="nika.remote"),
        patch(
            "nika.remote.handlers.start_net_env",
            return_value="sess-log",
        ),
        patch(
            "nika.remote.handlers.session_public_dict",
            return_value={"session_id": "sess-log"},
        ),
    ):
        handle_env_start(EnvStartRequest(scenario="simple_bgp"))
    messages = [r.getMessage() for r in caplog.records]
    assert any("env start begin" in m and "simple_bgp" in m for m in messages)
    assert any("env start done" in m and "sess-log" in m for m in messages)


def test_handle_env_start_forwards_static_validation() -> None:
    with (
        patch(
            "nika.remote.handlers.start_net_env", return_value="sess-static"
        ) as start,
        patch(
            "nika.remote.handlers.session_public_dict",
            return_value={"session_id": "sess-static"},
        ),
    ):
        handle_env_start(
            EnvStartRequest(scenario="isp_abilene", static_validation=True)
        )
    assert start.call_args.kwargs["static_validation"] is True


def test_remote_inject_checks_benchmark_root_causes() -> None:
    """A remote lab enforces the benchmark root causes as a local inject does."""
    expected = [{"resource": {"kind": "node", "node": "r1"}, "fault_type": "x"}]
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=True),
        patch("nika.remote.workflows.remote_inject_failure") as remote,
    ):
        from nika.workflows.failure.inject import inject_failure

        inject_failure(["x"], session_id="s1", expected_root_causes=expected)
    assert remote.call_args.kwargs["expected_root_causes"] == expected
    with (
        patch("nika.remote.handlers.inject_failure") as inject,
        patch(
            "nika.remote.handlers.session_public_dict",
            return_value={"session_id": "s1"},
        ),
    ):
        handle_failure_inject(
            FailureInjectRequest(
                session_id="s1", problem_names=["x"], expected_root_causes=expected
            )
        )
    assert inject.call_args.kwargs["expected_root_causes"] == expected


def test_remote_failure_inject_accepts_multi_fault_overrides() -> None:
    overrides = {
        "wireguard_peer_key_misconfiguration": {
            "host_name": "br1_edge",
            "intf_name": "wg_hq_b",
        },
        "link_down": {"host_name": "isp1_core", "intf_name": "eth2"},
    }
    with (
        patch("nika.remote.handlers.inject_failure") as inject,
        patch(
            "nika.remote.handlers.session_public_dict",
            return_value={"session_id": "s1"},
        ),
    ):
        handle_failure_inject(
            FailureInjectRequest.model_validate(
                {
                    "session_id": "s1",
                    "problem_names": list(overrides),
                    "param_overrides": overrides,
                }
            )
        )
    assert inject.call_args.kwargs["param_overrides"] == overrides


LAB_TOKEN = "lab-host-token"
AUTH = {"NIKA-Remote-Token": LAB_TOKEN}


def test_every_daemon_route_but_health_requires_the_token(monkeypatch) -> None:
    """Lab nodes and sandboxes reach the daemon port; without the token they
    get no session, its artifacts, or its ground truth (#430)."""
    from unittest.mock import MagicMock

    from starlette.routing import Route

    import nika.remote.api as api

    # Stubs, so a regression records a call instead of running it (``wipe``
    # would close every session on this host).
    stubs = {
        name: MagicMock(name=name)
        for name in dir(api)
        if name.startswith("handle_") or name == "pack_session_dir"
    }
    for name, stub in stubs.items():
        monkeypatch.setattr(api, name, stub)
    engines = MagicMock(name="engines")
    app = create_remote_app(engines=engines, token=LAB_TOKEN)
    client = TestClient(app)
    assert client.get("/health").json()["status"] == "ok"
    routes = [route for route in app.routes if isinstance(route, Route)]
    assert len(routes) > 20
    assert {
        "/v1/sessions/{session_id}/symptom",
        "/v1/sessions/{session_id}/symptom/baseline",
    } <= {route.path for route in routes}
    for route in routes:
        if route.path == "/health":
            continue
        path = (
            route.path.replace("{name}", "nika.jsonl").replace("{", "").replace("}", "")
        )
        for method in sorted(route.methods - {"HEAD"}):
            for headers in ({}, {"NIKA-Remote-Token": "wrong"}):
                resp = client.request(method, path, headers=headers, json={})
                assert resp.status_code == 401, (method, route.path, headers)
                assert "ground_truth" not in resp.text
    assert not [name for name, stub in stubs.items() if stub.called]
    assert not engines.mock_calls


def test_remote_app_health_and_token() -> None:
    app = create_remote_app(token=LAB_TOKEN)
    client = TestClient(app, headers=AUTH)
    assert client.get("/health").json()["status"] == "ok"
    with patch(
        "nika.remote.api.handle_env_start",
        return_value=EnvStartResponse(
            session_id="sess-1",
            session={"session_id": "sess-1", "scenario_name": "x"},
        ),
    ):
        resp = client.post("/v1/env/start", json={"scenario": "x"})
    assert resp.status_code == 200
    assert resp.json()["session_id"] == "sess-1"


def test_authenticated_snapshot_routes_use_build_baseline_after_rebind():
    from nika.remote import handlers

    task = {"scenario": "campus_lan", "problem": "dns_service_down"}
    with (
        TestClient(create_remote_app(token=LAB_TOKEN), headers=AUTH) as client,
        patch.object(handlers, "SessionStore") as store,
        patch(
            "nika.validation.symptom.snapshot.capture_task_baseline",
            return_value={"ok": True},
        ) as capture,
        patch(
            "nika.validation.symptom.snapshot.evaluate_on_snapshot",
            return_value={"ok": False},
        ) as check,
    ):
        store.return_value.get_session.return_value = {"status": "running"}
        result = client.post("/v1/sessions/build/symptom/baseline", json={"task": task})
        assert result.json() == {"ok": True}
        capture.assert_called_once_with("build", task)
        result = client.post(
            "/v1/sessions/trial/symptom", json={"baseline_session": "build"}
        )
        assert result.json() == {"ok": False}
        check.assert_called_once_with("trial", "build")


def test_remote_fault_artifact_endpoint() -> None:
    app = create_remote_app(token=LAB_TOKEN)
    client = TestClient(app, headers=AUTH)
    with patch(
        "nika.remote.api.handle_fault_artifact",
        return_value={"present": True, "fault": "link_down", "evidence": {}},
    ) as recheck:
        resp = client.get("/v1/sessions/sess-1/fault-artifact")
    assert resp.status_code == 200
    assert resp.json()["present"] is True
    recheck.assert_called_once_with("sess-1")


def test_remote_app_artifacts(tmp_path: Path) -> None:
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    (session_dir / "ground_truth.json").write_text("{}", encoding="utf-8")
    app = create_remote_app(token=LAB_TOKEN)
    client = TestClient(app, headers=AUTH)
    with patch(
        "nika.remote.api.handle_artifacts",
        return_value=pack_session_dir(session_dir),
    ):
        resp = client.get("/v1/sessions/sess-1/artifacts")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/gzip")
    out = tmp_path / "out"
    unpack_session_dir(resp.content, out)
    assert (out / "ground_truth.json").is_file()


def test_remote_client_rewrites_gateway_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = RemoteConfig(
        enabled=True,
        url="http://lab.example:8700",
        artifact_root="",
    )
    client = RemoteClient(cfg)

    def fake_request(method, path, **kwargs):
        assert method == "POST"
        assert path.endswith("/mcp/attach")
        return {
            "session_id": "s1",
            "gateway_port": 9555,
            "gateway_base_url": "http://0.0.0.0:9555",
            "phase_token": "phase-secret",
            "session_token": "session-secret",
        }

    monkeypatch.setattr(client, "_request", fake_request)
    attach = client.mcp_attach("s1", public_host="lab.example")
    assert attach.gateway_base_url == "http://lab.example:9555"
    assert attach.gateway_port == 9555
    # The remote gateway rejects phase advances and MCP calls without these.
    assert attach.phase_token == "phase-secret"
    assert attach.session_token == "session-secret"


def test_remote_gateway_token_reaches_mcp_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nika.agents.mcp_config import session_http_headers

    # The remote server's gateway holds the session; its attach response
    # token is exported for local MCP clients.
    monkeypatch.setenv("NIKA_MCP_GATEWAY_SESSION_TOKEN", "remote-token")
    headers = session_http_headers("remote-sess")
    assert headers["X-Session-Token"] == "remote-token"


def test_start_net_env_remote_branch() -> None:
    _enable_remote()
    with patch(
        "nika.remote.workflows.remote_start_net_env", return_value="remote-sess"
    ) as mocked:
        from nika.workflows.env.start import start_net_env

        sid = start_net_env("simple_bgp", None, static_validation=True)
    assert sid == "remote-sess"
    mocked.assert_called_once()
    assert mocked.call_args.kwargs["static_validation"] is True


def test_mcp_policy_resource_from_url() -> None:
    from nika.agents.sandbox.sbx.policy import mcp_policy_resource_from_url

    assert mcp_policy_resource_from_url("http://10.1.2.3:9444/mcp") == "10.1.2.3:9444"


def test_session_log_reads_complete_lines_from_offset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.remote import handlers

    log = tmp_path / "nika.jsonl"
    log.write_text('{"e":1}\n{"e":2}\n{"e":3', encoding="utf-8")

    monkeypatch.setattr(handlers, "_session_dir", lambda session_id: str(tmp_path))
    first = handlers.handle_session_log("s1", "nika.jsonl", 0)
    # The partially written third line is held back.
    assert first.data == '{"e":1}\n{"e":2}\n'
    assert handlers.handle_session_log("s1", "nika.jsonl", first.offset).data == ""
    with log.open("a", encoding="utf-8") as fh:
        fh.write("}\n")
    assert handlers.handle_session_log("s1", "nika.jsonl", first.offset).data == (
        '{"e":3}\n'
    )
    # An offset past the end means the file was replaced: read it again.
    assert (
        handlers.handle_session_log("s1", "nika.jsonl", 10**6).offset
        == log.stat().st_size
    )
    with pytest.raises(ValueError):
        handlers.handle_session_log("s1", "../run.json", 0)


def test_log_follower_appends_each_remote_line_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.remote import workflows
    from nika.remote.protocol import SessionLogResponse

    remote = {"nika.jsonl": '{"e":"env_start"}\n{"e":"inject"}\n', "messages.jsonl": ""}

    class Client:
        def read_log(self, session_id, name, offset):
            data = remote[name][offset:]
            return SessionLogResponse(
                data=data, offset=offset + len(data), server_time=0.0
            )

    # The local mirror already holds a pulled line and a local agent event.
    (tmp_path / "nika.jsonl").write_text('{"e":"env_start"}\n{"e":"agent_start"}\n')
    follower = workflows.RemoteLogFollower(Client(), "s1", tmp_path)
    follower.poll()
    follower.poll()
    remote["messages.jsonl"] += '{"event":"diagnosis_frozen","origin":"remote"}\n'
    follower.poll()

    assert (tmp_path / "nika.jsonl").read_text().splitlines() == [
        '{"e":"env_start"}',
        '{"e":"agent_start"}',
        '{"e":"inject"}',
    ]
    assert "diagnosis_frozen" in (tmp_path / "messages.jsonl").read_text()
    assert follower.clock_offset_sec is not None


def test_attach_preserves_controller_policy_and_budget():
    from nika.remote.protocol import McpAttachRequest
    from nika.remote import handlers
    from nika.benchmark_engine.protocol import AgentAccess

    policy = AgentAccess.model_validate(
        {
            "role": "observer",
            "policy": {"tools": ["run_pingmesh_snapshot"]},
        }
    )
    request = McpAttachRequest(
        access=policy, tool_call_limits={"diagnosis": 1, "submission": 2}
    )
    state = handlers.RemoteHandlerState()
    with (
        patch.object(handlers, "SessionStore") as store,
        patch.object(handlers, "get_handler_state", return_value=state),
        patch.object(state, "attach_gateway") as attach,
    ):
        store.return_value.get_session.return_value = {
            "status": "running",
            "scenario_name": "dc_clos",
            "backend": "kathara",
            "agent_session_id": "20260101-120000-a-abcdef",
        }
        handlers.handle_mcp_attach("session", request)
    assert attach.call_args.kwargs["access"] == policy
    assert attach.call_args.kwargs["tool_call_limits"] == {
        "diagnosis": 1,
        "submission": 2,
    }
    with pytest.raises(ValueError):
        McpAttachRequest(tool_call_limits={"diagnosis": -1})


@pytest.mark.parametrize("initial_baseline", [False, True])
@pytest.mark.parametrize("verified", [False, True])
def test_verification_seals_only_an_initial_verified_baseline(
    initial_baseline, verified
):
    from nika.remote import handlers

    env = MagicMock()
    with (
        patch.object(handlers, "SessionStore") as store,
        patch.object(handlers, "bind_session_dir"),
        patch.object(handlers, "log_event"),
        patch.object(handlers, "bound_injected_problem", return_value=None),
        patch("nika.workflows.session.close.session_net_env", return_value=env),
        patch(
            "nika.net_env.verify.verify_lab_with_retry",
            return_value={} if verified else None,
        ) as verify,
    ):
        store.return_value.get_session.return_value = {
            "status": "running",
            "session_dir": "/owned",
            "runtime_restored": False,
        }
        handlers.handle_session_verify("owned", initial_baseline=initial_baseline)
    verify.assert_called_once_with(env, full=initial_baseline)
    assert env.seal_baseline.call_count == int(initial_baseline and verified)


def test_initial_baseline_verification_preserves_an_injected_episode():
    from nika.remote import handlers

    with (
        patch.object(handlers, "SessionStore") as store,
        patch.object(
            handlers, "bound_injected_problem", return_value=(object(), object())
        ),
        patch("nika.workflows.session.close.session_net_env") as get_env,
        patch("nika.net_env.verify.verify_lab_with_retry") as verify,
    ):
        store.return_value.get_session.return_value = {"status": "running"}
        with pytest.raises(ValueError, match="injected failure"):
            handlers.handle_session_verify("owned", initial_baseline=True)
    verify.assert_not_called()
    get_env.assert_not_called()


@pytest.mark.parametrize("body", [None, {}, {"initial_baseline": True}])
def test_session_verification_api_accepts_initial_baseline_and_empty_requests(body):
    from nika.remote import api

    with patch.object(
        api, "handle_session_verify", return_value={"verified": True}
    ) as verify:
        with TestClient(create_remote_app(token=LAB_TOKEN), headers=AUTH) as client:
            kwargs = {} if body is None else {"json": body}
            response = client.post("/v1/sessions/owned/verify", **kwargs)
    assert response.status_code == 200
    verify.assert_called_once_with(
        "owned", initial_baseline=bool(body and body.get("initial_baseline"))
    )
