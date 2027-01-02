"""Unit tests for NIKA Remote config, artifacts, API, and workflow branching."""

from __future__ import annotations

import contextlib
import json
import logging
import socket
import threading
import time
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
from nika.run_config.loader import set_run_config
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

    def restore_protocols():
        # A concurrent deployment cannot acquire either ID during recovery.
        for sid in ("image", "trial"):
            with pytest.raises(BlockingIOError):
                store.create_session({"session_id": sid, "agent_session_id": "other"})
        return True

    env.post_restore.side_effect = restore_protocols
    binding = (object(), object()) if bound else None
    with (
        patch.object(handlers, "SessionStore", return_value=store),
        patch.object(handlers, "Session"),
        patch.object(handlers, "bound_injected_failure", return_value=binding),
        patch.object(handlers, "bind_injected_failure"),
        patch.object(handlers, "clear_injected_failure"),
        patch.object(handlers, "bind_session_dir"),
        patch.object(handlers, "log_event"),
        patch("nika.execution.session_close.session_net_env", return_value=env),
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
        patch("nika.execution.session_close.session_net_env", return_value=env),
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
        patch("nika.execution.session_close.session_net_env"),
        patch("nika.net_env.verify.verify_lab_with_retry", return_value={}),
        patch("nika.telemetry.telemetry_ready_timeout", return_value=0),
        patch(
            "nika.telemetry.lifecycle.telemetry_running", return_value=exporters_ready
        ),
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
def _clear_remote_server_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_REMOTE_SERVER, raising=False)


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
    (src / "nika.jsonl").write_text(
        '{"e":"env_start"}\n{"e":"inject","msg":"one\u2028two"}\n'
    )
    (src / "run.json").write_text('{"v":2}')
    dest = tmp_path / "dest"
    dest.mkdir()
    # The agent host already pulled env_start and logged its own agent_start.
    (dest / "nika.jsonl").write_text('{"e":"env_start"}\n{"e":"agent_start"}\n')
    (dest / "run.json").write_text('{"v":1}')

    unpack_session_dir(pack_session_dir(src), dest)

    assert (dest / "nika.jsonl").read_text().rstrip("\n").split("\n") == [
        '{"e":"env_start"}',
        '{"e":"agent_start"}',
        '{"e":"inject","msg":"one\u2028two"}',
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
        from nika.execution.fault_inject import inject_failure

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
                session_id="s1", failure_names=["x"], expected_root_causes=expected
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
                    "failure_names": list(overrides),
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


def test_authenticated_snapshot_routes_use_build_baseline_after_rebind(tmp_path):
    from nika.failures.addressing_neighbor_naming.service_failure import (
        DNSServiceDownParams,
    )
    from nika.remote import handlers
    from nika.remote.protocol import SessionRebindRequest
    from nika.utils.session_store import SessionStore

    task = {
        "scenario": "dc_clos",
        "failure": "dns_service_down",
        "inject": {"host_name": "web_1"},
    }
    params = DNSServiceDownParams(host_name="web_1")
    state = handlers.RemoteHandlerState()
    store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    build = tmp_path / "build"
    build.mkdir()
    store.create_session(
        dict(session_id="build", session_dir=str(build), agent_session_id="original")
    )
    with (
        TestClient(create_remote_app(token=LAB_TOKEN), headers=AUTH) as client,
        patch.object(handlers, "get_handler_state", return_value=state),
        patch.object(handlers, "SessionStore", return_value=store),
        patch.object(handlers, "Session") as session,
        patch.object(handlers, "prepare_failure") as prepare,
        patch.object(handlers, "bind_session_dir"),
        patch.object(handlers, "log_event"),
        patch.object(handlers, "bound_injected_failure", return_value=None) as bound,
        patch.object(handlers, "bind_injected_failure"),
        patch.object(handlers, "clear_injected_failure"),
        patch(
            "nika.validation.symptom.custom.evaluate_custom_baseline",
            return_value=(True, {}),
        ),
        patch(
            "nika.validation.symptom.evaluate.evaluate_symptom", return_value=(True, {})
        ) as check,
    ):
        healthy = session.return_value.load_running_session.return_value
        healthy.resolve_agent_session_id.return_value = "original"
        prepare.return_value.params = params
        url = "/v1/sessions/build/symptom/baseline"
        invalid = client.post(url, json={"task": {**task, "inject": {}}})
        assert invalid.status_code == 400 and "host_name" in invalid.text
        result = client.post(url, json={"task": task})
        assert result.status_code == 200, result.text
        assert result.json()["ok"] is True
        prepare.assert_called_once_with(healthy, ["dns_service_down"], task["inject"])
        injected = MagicMock(root_cause_name="dns_service_down")
        injected.recheck_artifact.return_value = {"present": True}
        bound.return_value = (injected, params)
        request = SessionRebindRequest(session_id="trial")
        store.create_session({"session_id": "trial", "agent_session_id": "existing"})
        with pytest.raises(ValueError, match="already exists"):
            handlers.handle_session_rebind("build", request)
        assert build.is_dir() and "build" in state.baselines
        assert store.get_session("trial")["agent_session_id"] == "existing"
        store.delete_session("trial")
        handlers.handle_session_rebind("build", request)
        assert "build" not in state.baselines

        def symptom(baseline_session="build"):
            response = client.post(
                "/v1/sessions/trial/symptom",
                json={"baseline_session": baseline_session},
            )
            assert response.status_code == 200, response.text
            return response.json()["ok"]

        assert symptom() is True
        assert symptom("other") is False
        for mismatch in (
            (MagicMock(root_cause_name="link_down"), params),
            (injected, DNSServiceDownParams(host_name="other")),
        ):
            bound.return_value = mismatch
            assert symptom() is False
        bound.return_value = (injected, params)
        store.create_session(dict(session_id="trial", agent_session_id="replacement"))
        assert symptom() is False
        check.assert_called_once()
        injected.recheck_artifact.assert_called_once_with(params)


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


def test_remote_gateway_token_reaches_mcp_headers(monkeypatch) -> None:
    from nika.agents.mcp_config import engine_gateway, session_http_headers
    from nika.benchmark_engine import use_engine
    from nika.benchmark_engine.protocol import AgentEndpoints, GatewayRequest

    engine = MagicMock()
    engine.agent_endpoints.return_value = AgentEndpoints(
        gateway_url="http://lab:9100",
        agent_url="http://lab:9100",
        session_token="remote-token",
        phase_token="host-only",
        servers=["task_mcp_server"],
    )
    monkeypatch.setattr(
        "nika.utils.session_store.SessionStore.get_session",
        lambda self, sid: {"session_id": sid, "agent_session_id": "opaque"},
    )
    # A lab-host engine supplies its own opaque ID. No local record is required.
    with (
        use_engine(engine),
        engine_gateway(
            "remote-sess", "/trial", GatewayRequest(), agent_session_id="from-host"
        ),
    ):
        headers = session_http_headers("remote-sess")
        assert headers["X-Session-Token"] == "remote-token"
        assert headers["X-Session-Id"] == "from-host"
    assert session_http_headers("remote-sess")["X-Session-Token"] == ""


def test_start_net_env_remote_branch() -> None:
    _enable_remote()
    with patch(
        "nika.remote.workflows.remote_start_net_env", return_value="remote-sess"
    ) as mocked:
        from nika.execution.env_start import start_net_env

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
    log = tmp_path / "nika.jsonl"
    log.write_text('{"e":"env_start"}\n{"e":"agent_start"}')
    follower = workflows.RemoteLogFollower(Client(), "s1", tmp_path)
    with patch.object(Path, "open", side_effect=OSError), pytest.raises(OSError):
        follower.poll()
    follower.poll()
    follower.poll()
    remote["messages.jsonl"] += (
        '{"event":"diagnosis_frozen","origin":"remote","report":"one\u2028two"}\n'
    )
    follower.poll()

    assert (tmp_path / "nika.jsonl").read_text().splitlines() == [
        '{"e":"env_start"}',
        '{"e":"agent_start"}',
        '{"e":"inject"}',
    ]
    assert (tmp_path / "messages.jsonl").read_text() == remote["messages.jsonl"]
    assert follower.clock_offset_sec is not None


def test_attach_preserves_controller_policy_and_budget():
    from nika.benchmark_engine.protocol import AgentAccess
    from nika.remote import handlers
    from nika.remote.protocol import McpAttachRequest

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


@pytest.mark.parametrize("replace_during", ["close", "final_pull"])
def test_remote_mirror_never_replaces_another_session(
    monkeypatch, tmp_path, replace_during
):
    from nika.remote import workflows
    from nika.utils.session_store import SessionStore

    client = MagicMock()
    client.config.disposable_lab = False
    monkeypatch.setattr(workflows, "RemoteClient", lambda: client)
    (tmp_path / "lab").mkdir()
    client.session_artifacts.return_value = pack_session_dir(tmp_path / "lab")
    store = SessionStore()
    original = {
        "session_id": "lab",
        "agent_session_id": "old",
        "session_dir": "/remote",
    }

    def mirror(payload):
        return workflows._mirror_session_locally(
            payload, client=client, result_dir=None, session_dir=str(tmp_path / "lab")
        )

    mirror(original)
    client.get_session.return_value = original
    with pytest.raises(FileExistsError):
        mirror({**original, "agent_session_id": "other"})
    client.close_session.assert_not_called()
    assert store.get_session("lab")["agent_session_id"] == "old"

    replacement = tmp_path / ("lab" if replace_during == "final_pull" else "new")
    replacement.mkdir(exist_ok=True)

    def reuse(*args, **kwargs):
        store.delete_session("lab")
        (replacement / "run.json").write_text('{"agent_session_id":"new"}')
        store.create_session(
            {
                "session_id": "lab",
                "session_dir": str(replacement),
                "agent_session_id": "new",
            }
        )

    if replace_during == "close":
        client.close_session.side_effect = reuse
    else:

        def fetch(sid, *, agent_session_id):
            assert agent_session_id == "old"
            if client.close_session.called:
                reuse()
            return pack_session_dir(tmp_path / "lab")

        client.session_artifacts.side_effect = fetch
    workflows.remote_close_session("lab")
    current = store.get_session("lab")
    assert current["agent_session_id"] == "new"
    assert current["session_dir"] == str(replacement) and not current.get("remote")
    assert (replacement / "run.json").read_text() == '{"agent_session_id":"new"}'
    client.close_session.side_effect = None
    mirror({**original, "session_id": "second"})
    workflows.remote_close_session(stop_all=True)
    assert store.is_running("lab") and not store.is_running("second")


def test_expired_engine_holds_staging_reservation_until_shutdown_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delayed shutdown of expired engine A blocks competing starts on the same root until settled, while unrelated roots run in parallel."""
    import hashlib
    import json
    import threading
    import time
    from contextlib import ExitStack

    from nika.benchmark_engine.container import EngineContainer
    from nika.benchmark_engine.protocol import TrialHandle, TrialStatus
    from nika.remote import engines as engines_mod
    from nika.remote.engines import (
        EngineConflictError,
        EngineHost,
        HostedEngine,
    )
    from nika.remote.protocol import EngineStartRequest

    host = EngineHost(staging_root=tmp_path / "lab")
    results_a = tmp_path / "agent" / "results_a"
    results_other = tmp_path / "agent" / "results_other"
    staging_a = (
        host.staging_root() / hashlib.sha256(str(results_a).encode()).hexdigest()[:16]
    )
    staging_other = (
        host.staging_root()
        / hashlib.sha256(str(results_other).encode()).hexdigest()[:16]
    )

    def _make_hosted(
        engine_id: str, results: Path, staging: Path, *, stack: ExitStack | None = None
    ) -> HostedEngine:
        hosted = HostedEngine(
            engine_id=engine_id,
            container=EngineContainer(
                name=f"eng-{engine_id}",
                container_id=f"cid-{engine_id}",
                image="img",
                image_id="sha256:x",
                base_url="http://127.0.0.1:9",
                token="tok",
            ),
            results_root=results,
            staging=staging,
            stack=stack or ExitStack(),
            deadline=time.monotonic() + host.lease_sec,
        )
        host._engines[engine_id] = hosted
        return hosted

    shutdown_started = threading.Event()
    allow_shutdown = threading.Event()

    def _wait_in_stack() -> None:
        shutdown_started.set()
        assert allow_shutdown.wait(timeout=5.0)

    stack_a = ExitStack()
    stack_a.callback(_wait_in_stack)
    engine_a = _make_hosted("eng-a", results_a, staging_a, stack=stack_a)
    engine_b = _make_hosted("eng-b", results_a, staging_a)
    engine_c = _make_hosted("eng-c", results_other, staging_other)

    trial_a = str(results_a / "trials" / "t1")
    trial_c = str(results_other / "trials" / "t1")
    body_a = json.dumps(
        {"request": {"session_id": "s-a", "trial_dir": trial_a}}
    ).encode()
    body_b = json.dumps(
        {"request": {"session_id": "s-b", "trial_dir": trial_a}}
    ).encode()
    body_c = json.dumps(
        {"request": {"session_id": "s-c", "trial_dir": trial_c}}
    ).encode()

    assert host._track(engine_a, body_a) is None
    staged_file = staging_a / "trials" / "t1" / "evidence.json"
    staged_file.parent.mkdir(parents=True, exist_ok=True)
    staged_file.write_text('{"from": "a"}', encoding="utf-8")

    # Resolve each abort against the engine's own registered trial.
    def current_client(hosted):
        def status(op, args):
            sid = args["session_id"]
            return TrialStatus(
                session_id=sid,
                state="deployed",
                handle=TrialHandle(session_id=sid, trial_dir=hosted.trials[sid]),
            )

        client = MagicMock()
        client._status.side_effect = status
        return client

    monkeypatch.setattr(engines_mod.HostedEngine, "client", current_client)

    # Expire only engine A; keep B and C alive.
    engine_a.deadline = time.monotonic() - 1.0
    assert host.sweep(now=time.monotonic()) == ["eng-a"]
    assert shutdown_started.wait(timeout=5.0)

    # While A is still draining, B cannot take the same trial folder and A's files stay intact.
    conflict = host._track(engine_b, body_b)
    assert conflict is not None and "draining" in conflict
    assert staged_file.exists()

    # Starting a brand-new engine on the same results root is also rejected while draining.
    with pytest.raises(EngineConflictError, match="draining"):
        host.start(
            EngineStartRequest(
                release="0.2.0",
                engine={"image": "img"},
                results_root=str(results_a),
            )
        )

    # An unrelated results root runs in parallel without conflict.
    assert host._track(engine_c, body_c) is None
    assert engine_c.trials == {"s-c": trial_c}

    # Once A settles, B can start on that trial folder and clears the old files.
    allow_shutdown.set()
    deadline = time.monotonic() + 5.0
    while "eng-a" in host._draining and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "eng-a" not in host._draining
    assert host._track(engine_b, body_b) is None
    assert not staged_file.exists()
    assert engine_b.trials == {"s-b": trial_a}

    # Normal settle snapshots final artifacts before releasing the path so a
    # delayed pull still reads engine B's files even if another engine overwrites live staging.
    (staging_a / "trials" / "t1").mkdir(parents=True, exist_ok=True)
    (staging_a / "trials" / "t1" / "final.json").write_text('{"owner": "b"}')
    host._settle(
        engine_b,
        json.dumps({"result": {"session_id": "s-b", "state": "stopped"}}).encode(),
    )
    engine_d = _make_hosted("eng-d", results_a, staging_a)
    body_d = json.dumps(
        {"request": {"session_id": "s-d", "trial_dir": trial_a}}
    ).encode()
    assert host._track(engine_d, body_d) is None
    (staging_a / "trials" / "t1").mkdir(parents=True, exist_ok=True)
    (staging_a / "trials" / "t1" / "final.json").write_text('{"owner": "d"}')

    # Engine B's delayed final pull still sees B's snapshotted final artifact.
    assert (engine_b.local_path(trial_a) / "final.json").read_text() == '{"owner": "b"}'
    assert (engine_d.local_path(trial_a) / "final.json").read_text() == '{"owner": "d"}'

    # Clean up snapshots when engines stop.
    host.stop_all()


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_remote_start_rolls_back_remote_session_on_local_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollback_fails: bool
) -> None:
    """Any post-acquisition failure in remote_start_net_env rolls back the remote session; failed rollback attaches the secondary error and preserves recovery state."""
    from nika.remote import workflows
    from nika.utils.session_store import SessionStore

    client = MagicMock()
    client.config.disposable_lab = False
    client.env_start.return_value = EnvStartResponse(
        session_id="sess-rb",
        session={
            "session_id": "sess-rb",
            "agent_session_id": "agent-rb",
            "session_dir": "/remote/sess-rb",
            "scenario_name": "simple_bgp",
        },
    )
    client.session_artifacts.side_effect = RuntimeError("artifact sync failed")
    if rollback_fails:
        client.close_session.side_effect = RuntimeError("daemon unreachable")

    monkeypatch.setattr(workflows, "RemoteClient", lambda: client)
    store = SessionStore()
    local_dir = tmp_path / "sess-rb"

    with pytest.raises(RuntimeError, match="artifact sync failed") as exc_info:
        workflows.remote_start_net_env(
            "simple_bgp",
            None,
            session_id="sess-rb",
            session_dir=str(local_dir),
        )

    client.close_session.assert_called_once_with("sess-rb", undeploy=True)
    if rollback_fails:
        notes = "\n".join(getattr(exc_info.value, "__notes__", ()))
        assert "daemon unreachable" in notes
        assert "/remote/sess-rb" in notes
        assert "Preserved local mirror" in notes
        assert store.is_running("sess-rb")
        store.delete_session("sess-rb", status="error")
    else:
        assert not store.is_running("sess-rb")


@pytest.mark.parametrize("finished", [True, False])
def test_lost_start_reply_closes_the_remote_lab(tmp_path, monkeypatch, finished):
    """The lab host deploys, but its answer never reaches the caller."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from nika.remote import handlers
    from nika.remote.client import RemoteError
    from nika.remote.config import RemoteConfig, remote_override
    from nika.remote.workflows import remote_start_net_env

    running, closing = {}, threading.Event()

    def deploy(*args, session_id, agent_session_id, **kwargs):
        if not finished:
            assert closing.wait(10)
        running[session_id] = agent_session_id
        return session_id

    def close(*, session_id, expected_agent_session_id=None, **kwargs):
        running.pop(session_id)

    monkeypatch.setattr(handlers, "start_net_env", deploy)
    monkeypatch.setattr(handlers, "close_session", close)
    monkeypatch.setattr(
        handlers,
        "load_session_meta_for_close",
        lambda sid, store: {"agent_session_id": running[sid]},
    )
    monkeypatch.setattr(handlers, "session_public_dict", lambda sid: {})
    deployment = []

    class LabHost(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/env/start":
                thread = threading.Thread(target=self.start, args=(body,))
                deployment.append(thread)
                thread.start()
                if finished:
                    thread.join()
                else:
                    while not handlers.get_handler_state().deployments:
                        time.sleep(0.01)
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            handlers.handle_close_session(
                self.path.split("/")[3],
                expected_agent_session_id=body["agent_session_id"],
            )
            closing.set()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def start(self, body):
            with contextlib.suppress(RuntimeError):
                handle_env_start(EnvStartRequest.model_validate(body))

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), LabHost) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        config = RemoteConfig(
            enabled=True,
            url=f"http://127.0.0.1:{server.server_port}",
            artifact_root="",
            token="t",
        )
        with remote_override(config), pytest.raises(RemoteError, match="Cannot reach"):
            remote_start_net_env("simple_bgp", None, result_dir=str(tmp_path))
        deployment[0].join(10)
        server.shutdown()
    assert not running and not handlers.get_handler_state().deployments


def test_remote_start_error_reply_needs_no_close(monkeypatch):
    from nika.remote import workflows
    from nika.remote.client import RemoteError

    client = MagicMock()
    client.env_start.side_effect = RemoteError("deploy failed", status=500)
    monkeypatch.setattr(workflows, "RemoteClient", lambda: client)
    with pytest.raises(RemoteError, match="deploy failed"):
        workflows.remote_start_net_env("simple_bgp", None)
    client.close_session.assert_not_called()


@pytest.mark.parametrize("caller", ["daemon", "engine"])
def test_remote_connections_probe_a_silent_lab_host(caller, monkeypatch):
    """Long requests notice a lab host that vanished, and a timeout says so."""
    from nika.benchmark_engine.lab_host import LabHostEngineClient
    from nika.engine_protocol import EngineError
    from nika.remote import client as remote_client
    from nika.remote.config import RemoteConfig

    keepalive = []
    connect = remote_client._KeepAlive.connect

    def observed(self):
        connect(self)
        keepalive.append(self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE))

    monkeypatch.setattr(remote_client._KeepAlive, "connect", observed)
    with socket.create_server(("127.0.0.1", 0)) as server:  # accepts, never answers
        remote = remote_client.RemoteClient(
            RemoteConfig(
                enabled=True,
                url=f"http://127.0.0.1:{server.getsockname()[1]}",
                artifact_root="",
                token="t",
            )
        )
        if caller == "daemon":
            with pytest.raises(remote_client.RemoteTimeoutError):
                remote._request("GET", "/health", timeout=0.2)
        else:
            engine = LabHostEngineClient(remote, "e1", token="t")
            with pytest.raises(EngineError, match="unreachable"):
                engine._call("schedule_operation", {}, timeout=0.2)
    assert keepalive and all(keepalive)


def test_remote_start_rolls_back_before_local_registration_on_mkdir_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local directory error before mirror registration still closes the acquired remote lab."""
    from nika.remote import workflows
    from nika.utils.session_store import SessionStore

    client = MagicMock()
    client.config.disposable_lab = False
    client.env_start.return_value = EnvStartResponse(
        session_id="sess-mkdir",
        session={
            "session_id": "sess-mkdir",
            "agent_session_id": "agent-mkdir",
            "session_dir": "/remote/sess-mkdir",
        },
    )
    monkeypatch.setattr(workflows, "RemoteClient", lambda: client)
    blocking_file = tmp_path / "not-a-dir"
    blocking_file.write_text("occupied", encoding="utf-8")

    with pytest.raises(FileExistsError):
        workflows.remote_start_net_env(
            "simple_bgp",
            None,
            session_id="sess-mkdir",
            session_dir=str(blocking_file),
        )

    client.close_session.assert_called_once_with("sess-mkdir", undeploy=True)
    assert not SessionStore().is_running("sess-mkdir")


@pytest.mark.parametrize("switch_at", [1, 3])
def test_replaced_after_close_check_skips_both_pulls(tmp_path, monkeypatch, switch_at):
    from unittest.mock import Mock, patch

    from nika.remote import workflows
    from nika.utils.session_store import SessionStore

    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path / "state"))
    store = SessionStore()
    directory = tmp_path / "slot"
    directory.mkdir()
    a = dict(
        remote=True,
        session_id="mirror",
        agent_session_id="a",
        session_dir=str(directory),
        status="running",
    )
    store.create_session(a)
    original = workflows._still_owned
    count = 0

    def switch(*args):
        nonlocal count
        count += 1
        result = original(*args)
        if count == switch_at:
            store.create_session(dict(a, remote=False, agent_session_id="b"))
        return result

    client = Mock()
    client.config.disposable_lab = False
    client.session_artifacts.return_value = pack_session_dir(directory)
    with (
        patch.object(workflows, "RemoteClient", return_value=client),
        patch.object(workflows, "_still_owned", switch),
        patch.object(workflows, "publish_files") as publish,
    ):
        workflows.remote_close_session("mirror", expected_mirror=a)
    assert store.get_session("mirror")["agent_session_id"] == "b"
    assert (
        publish.call_count == client.session_artifacts.call_count == int(switch_at == 3)
    )
    if switch_at == 3:
        client.session_artifacts.assert_called_once_with("mirror", agent_session_id="a")


def test_source_refuses_replacement_before_pack(tmp_path, monkeypatch):
    from unittest.mock import patch

    from nika.remote import handlers
    from nika.utils.session_store import SessionStore

    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path / "state"))
    SessionStore().create_session(
        dict(session_id="case", agent_session_id="b", session_dir=str(tmp_path))
    )
    with (
        patch.object(handlers, "pack_session_dir") as pack,
        pytest.raises(FileNotFoundError),
    ):
        handlers.handle_artifacts("case", "a")
    pack.assert_not_called()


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
        patch.object(handlers, "bound_injected_failure", return_value=None),
        patch("nika.execution.session_close.session_net_env", return_value=env),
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
            handlers, "bound_injected_failure", return_value=(object(), object())
        ),
        patch("nika.execution.session_close.session_net_env") as get_env,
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


def test_retried_close_accepts_the_closed_record(tmp_path, monkeypatch):
    """A close whose reply was lost leaves only run.json for the retry."""
    from nika.remote import handlers

    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path / "state"))
    slot = tmp_path / "lab"
    slot.mkdir()
    record = {"session_id": "lab", "agent_session_id": "a", "session_dir": str(slot)}
    (slot / "run.json").write_text(json.dumps(record))
    handlers.SessionStore().index_closed_run("lab", record)
    with patch.object(handlers, "close_session") as close:
        handlers.handle_close_session("lab", expected_agent_session_id="a")
        close.assert_called_once()
        with pytest.raises(ValueError, match="replaced"):
            handlers.handle_close_session("lab", expected_agent_session_id="b")
        close.assert_called_once()


def test_remote_api_versions_health_and_rejects_unknown_fields() -> None:
    from pydantic import ValidationError

    from nika.engine_protocol import UnsupportedContractVersion
    from nika.remote.client import RemoteError
    from nika.remote.protocol import REMOTE_API_VERSION, FailureInjectRequest
    from nika.utils.errors import NikaError, NikaRemoteError

    app = create_remote_app(token=LAB_TOKEN)
    client = TestClient(app, headers=AUTH)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["api_version"] == REMOTE_API_VERSION

    # Strict request schema rejects unknown fields with 400.
    bad_req = client.post(
        "/v1/env/start", json={"scenario": "simple_bgp", "unknown_field": 1}
    )
    assert bad_req.status_code == 400
    assert bad_req.json()["error_type"] == "ValidationError"
    with pytest.raises(ValidationError):
        FailureInjectRequest.model_validate(
            {"session_id": "s1", "failure_names": ["x"], "extra_key": True}
        )

    # RemoteError inherits NikaRemoteError -> NikaError and preserves error_type.
    err = RemoteError("failed", status=500, error_type="RuntimeError")
    assert isinstance(err, NikaRemoteError) and isinstance(err, NikaError)
    assert err.status == 500 and err.error_type == "RuntimeError"

    # RemoteClient.health() rejects unsupported api_version.
    rc = RemoteClient(
        RemoteConfig(enabled=True, url="http://127.0.0.1:8700", artifact_root="")
    )
    with patch.object(
        rc, "_request", return_value={"status": "ok", "api_version": 999}
    ):
        with pytest.raises(UnsupportedContractVersion):
            rc.health()


def test_env_start_request_deploy_options_extracts_only_deploy_fields(
    tmp_path: Path,
) -> None:
    from nika.net_env.deploy_options import DEPLOY_KEYS, DeployOptions
    from nika.platforms.spec import Backend, DeviceProfile

    result_dir = tmp_path / "results"
    request = EnvStartRequest(
        scenario="isp_abilene",
        topo_size="s",
        redeploy=False,
        instance_tag="inst-1",
        session_tag="tag-1",
        session_id="sess-1",
        agent_session_id="agent-1",
        result_dir=result_dir,
        static_validation=True,
        telemetry=["pingmesh"],
        traffic={"pattern": "steady"},
        defer_background_traffic=True,
        defer_business_traffic=True,
        topo="abilene",
        igp="ospf",
        metric_strategy="constant",
        constant_metric=10,
        bgp_mode="ibgp",
        rpki=True,
        backend="containerlab",
        device_profile="frr",
    )

    deploy = request.deploy_options()
    assert type(deploy) is DeployOptions
    deploy_dump = deploy.model_dump()
    assert set(deploy_dump) == set(DEPLOY_KEYS) | {"metric_strategy", "constant_metric"}
    assert deploy.backend == Backend.CONTAINERLAB
    assert deploy.device_profile == DeviceProfile.FRR
    non_deploy_fields = {
        "scenario",
        "topo_size",
        "redeploy",
        "instance_tag",
        "session_tag",
        "session_id",
        "agent_session_id",
        "result_dir",
        "static_validation",
        "telemetry",
        "traffic",
        "defer_background_traffic",
        "defer_business_traffic",
    }
    assert non_deploy_fields.isdisjoint(deploy_dump)
    assert request.result_dir == str(result_dir)
    kwargs = request.to_start_kwargs(agent_session_id="override")
    assert kwargs["agent_session_id"] == "override"
    assert kwargs["result_dir"] == str(result_dir)
    assert "scenario" not in kwargs and "topo_size" not in kwargs


def test_unified_http_status_mapping_across_remote_and_engine_servers() -> None:
    from nika.benchmark_engine.protocol import ENGINE_TOKEN_HEADER
    from nika.benchmark_engine.server import create_engine_app
    from nika.remote.engines import EngineConflictError, EngineNotFound
    from nika.utils.errors import (
        NikaContractError,
        NikaFailureError,
        NikaScenarioError,
        http_status_for,
    )
    from tests.benchmark.engine_helpers import TOKEN, StubEngine

    assert http_status_for(KeyError("bug")) == 500
    assert http_status_for(TypeError("bug")) == 500
    assert http_status_for(NikaScenarioError("x")) == 400
    assert http_status_for(NikaFailureError("x")) == 400
    assert http_status_for(NikaContractError("x")) == 400
    assert http_status_for(EngineNotFound("x")) == 404
    assert http_status_for(EngineConflictError("x")) == 409

    remote_client = TestClient(create_remote_app(token=LAB_TOKEN), headers=AUTH)

    for exc, expected in (
        (KeyError("internal"), 500),
        (TypeError("internal"), 500),
        (NikaScenarioError("bad scenario"), 400),
        (NikaFailureError("bad failure"), 400),
        (NikaContractError("bad contract"), 400),
        (FileNotFoundError("missing"), 404),
        (FileExistsError("conflict"), 409),
    ):
        with patch("nika.remote.api.handle_get_session", side_effect=exc):
            remote_resp = remote_client.get("/v1/sessions/s1")

        class _ErrEngine(StubEngine):
            def describe(self, release=None, _exc=exc):
                raise _exc

        engine_client = TestClient(
            create_engine_app(_ErrEngine(), token=TOKEN),
            headers={ENGINE_TOKEN_HEADER: TOKEN},
        )
        engine_resp = engine_client.post("/v1/describe", json={})
        assert remote_resp.status_code == expected
        assert engine_resp.status_code == expected

    # Missing required raw JSON fields still return 400 cleanly.
    assert remote_client.post("/v1/sessions/s1/symptom", json={}).status_code == 400
    assert (
        remote_client.post("/v1/sessions/s1/symptom/baseline", json={}).status_code
        == 400
    )
    engine_client = TestClient(
        create_engine_app(StubEngine(), token=TOKEN),
        headers={ENGINE_TOKEN_HEADER: TOKEN},
    )
    assert engine_client.post("/v1/list_tasks", json={}).status_code == 400
    assert (
        engine_client.post("/v1/start_trial", json={"request": 123}).status_code == 400
    )
