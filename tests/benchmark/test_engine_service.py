"""The benchmark engine's HTTP service, its client, and the frontend's gateway use."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from nika.agents.mcp_config import (
    begin_submission_mcp_phase,
    engine_gateway,
    load_session_mcp_config,
    select_session_servers,
)
from nika.benchmark_engine import benchmark_engine, use_engine
from nika.benchmark_engine.client import EngineClient
from nika.benchmark_engine.protocol import (
    AgentEndpoints,
    EngineError,
    FaultCheck,
    GatewayRequest,
    TrialHandle,
    TrialRequest,
    TrialStatus,
)
from nika.benchmark_engine.server import create_engine_app
from nika.workflows.benchmark.outcomes import classify_trial_failure
from tests.benchmark.engine_helpers import (
    ENDPOINTS,
    GATEWAY,
    HANDLE,
    REQUEST,
    SCORES,
    TASK,
    TASKS,
    TOKEN,
    StubEngine,
    serve,
)

pytestmark = pytest.mark.unit


def test_engine_launch_preserves_frontend_passwd_identity(
    monkeypatch, tmp_path
) -> None:
    from nika.benchmark_engine import container

    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("nika.config.clab_runtime_root", lambda **_: tmp_path / "clab")
    monkeypatch.setenv("USER", "unrelated-environment-user")
    monkeypatch.setattr(
        container.pwd, "getpwuid", lambda _: SimpleNamespace(pw_name="frontend-user")
    )
    args = container._docker_run_args(
        "image",
        name="engine",
        run_id="run",
        results_root=tmp_path,
        port=1234,
        token="t",
    )
    assert "NIKA_USER=frontend-user" in args
    assert f"NIKA_STATE_DIR={tmp_path.resolve()}" in args


def test_client_drives_every_operation_over_http() -> None:
    engine = StubEngine()
    with serve(create_engine_app(engine, token=TOKEN)) as url:
        client = EngineClient(url, token=TOKEN)
        assert client.describe("0.1.0").release_version == "0.1.0"
        assert client.list_tasks("0.2.0", "test") == TASKS
        assert client.start_trial(REQUEST) == HANDLE
        # The agent's task comes from the engine, not the shared session store.
        assert client.begin(HANDLE) == TASK
        assert client.agent_endpoints(HANDLE, GATEWAY) == ENDPOINTS
        client.close_agent_endpoints(HANDLE)
        assert client.score(HANDLE, infra_evidence=True, release="0.2.0") == SCORES
        client.stop_trial(HANDLE, status="aborted")

        with pytest.raises(FileExistsError, match="already registered"):
            client.start_trial(REQUEST.model_copy(update={"session_id": "occupied"}))
        with pytest.raises(FileNotFoundError):
            client.stop_trial(HANDLE.model_copy(update={"session_id": "gone"}))
        with pytest.raises(EngineError) as failed:
            client.stop_trial(HANDLE.model_copy(update={"session_id": "broken"}))
        assert failed.value.outcome == "infra_failed"
        assert classify_trial_failure(failed.value) == "infra_failed"
        with pytest.raises(EngineError, match="invalid engine token"):
            EngineClient(url, token="wrong").describe()

    assert ("list_tasks", "0.2.0", "test") in engine.calls
    assert ("start_trial", REQUEST) in engine.calls
    assert ("begin", HANDLE) in engine.calls
    # The release's access policy reaches the engine that runs the gateway.
    assert ("agent_endpoints", HANDLE, GATEWAY) in engine.calls
    assert ("close_agent_endpoints", HANDLE) in engine.calls
    assert ("score", HANDLE, True, "0.2.0") in engine.calls
    assert [call for call in engine.calls if call[0] == "stop_trial"] == [
        ("stop_trial", HANDLE, "aborted")
    ]


def test_pinned_engine_refuses_a_task_row() -> None:
    engine = StubEngine()
    row = TrialRequest(
        task={"scenario": "dc_clos", "failure": "link_down"},
        failures=["link_down"],
        session_id=HANDLE.session_id,
        trial_dir=HANDLE.trial_dir,
    )
    with serve(create_engine_app(engine, token=TOKEN)) as url:
        with pytest.raises(EngineError, match="not accept task rows"):
            EngineClient(url, token=TOKEN).start_trial(row)
    assert not [call for call in engine.calls if call[0] == "start_trial"]


def test_repeated_requests_do_not_redo_work_and_a_retry_redeploys(monkeypatch) -> None:
    engine = StubEngine()
    engine.begin_error = EngineError("symptoms never appeared", outcome="infra_failed")
    with serve(create_engine_app(engine, token=TOKEN)) as url:
        client = EngineClient(url, token=TOKEN)
        from nika.benchmark_engine.client import _Unreachable

        send = client._call
        attempts = []

        def lose_first_response(operation, payload, **kwargs):
            if operation == "start_trial":
                attempts.append(payload["attempt"])
            result = send(operation, payload, **kwargs)
            if operation == "start_trial" and len(attempts) == 1:
                raise _Unreachable("dropped response")
            return result

        monkeypatch.setattr(client, "_call", lose_first_response)
        assert client.start_trial(REQUEST) == HANDLE
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        with pytest.raises(FileExistsError):
            client.start_trial(REQUEST)
        assert attempts[2] != attempts[0]
        with pytest.raises(EngineError, match="symptoms never appeared") as failed:
            client.begin(HANDLE)
        assert failed.value.outcome == "infra_failed"
        client.stop_trial(HANDLE, status="error")
        client.stop_trial(HANDLE, status="error")
        # A retried trial reuses its session ID and deploys again.
        assert client.start_trial(REQUEST) == HANDLE

    assert [call[0] for call in engine.calls] == [
        "start_trial",
        "begin",
        "stop_trial",
        "start_trial",
    ]


@pytest.mark.parametrize(
    "foreign",
    [
        pytest.param({"session_id": "other"}, id="status"),
        pytest.param(
            {"handle": {"session_id": "other", "trial_dir": "/t"}}, id="handle"
        ),
        pytest.param(
            {
                "handle": {
                    "session_id": "s",
                    "trial_dir": "/t",
                    "agent_session_id": "other",
                }
            },
            id="agent",
        ),
    ],
)
def test_stop_rejects_foreign_status_on_initial_reply_and_poll(monkeypatch, foreign):
    client = EngineClient("http://unused", token=TOKEN)
    handle = TrialHandle(session_id="s", trial_dir="/t", agent_session_id="owner")
    replies = iter(
        [
            ("stop_trial", {"session_id": "s", "state": "stopped", **foreign}),
            ("stop_trial", {"session_id": "s", "state": "stopping"}),
            ("trial_status", {"session_id": "s", "state": "stopped", **foreign}),
        ]
    )

    def respond(operation, payload, **kwargs):
        expected, response = next(replies)
        assert operation == expected
        if operation == "trial_status":
            assert payload == {"session_id": "s", "agent_session_id": "owner"}
        return response

    monkeypatch.setattr(client, "_call", respond)
    with pytest.raises(EngineError, match="Deployment .* changed"):
        client.stop_engine_trial(handle)
    with pytest.raises(EngineError, match="Deployment .* changed"):
        client.stop_engine_trial(handle)


def test_stop_during_deployment_waits_for_it_then_tears_down() -> None:
    engine = StubEngine()
    engine.release = threading.Event()
    starting: dict[str, BaseException] = {}

    with serve(create_engine_app(engine, token=TOKEN)) as url:
        client = EngineClient(url, token=TOKEN)

        def start() -> None:
            try:
                client.start_trial(REQUEST)
            except EngineError as exc:
                starting["error"] = exc

        starter = threading.Thread(target=start)
        starter.start()
        assert engine.deploying.wait(5)
        stopper = threading.Thread(target=client.stop_trial, args=(HANDLE,))
        stopper.start()
        time.sleep(0.3)
        # The stop waits for the deployment instead of racing it.
        assert [call[0] for call in engine.calls] == ["start_trial"]
        engine.release.set()
        stopper.join(10)
        starter.join(10)

    assert [call[0] for call in engine.calls] == ["start_trial", "stop_trial"]
    assert "was stopped" in str(starting["error"])


def test_concurrent_trials_isolate_engine_and_gateway(monkeypatch) -> None:
    rendezvous = threading.Barrier(2, timeout=10)
    monkeypatch.setenv("NIKA_MCP_GATEWAY_URL", "http://previous:1")
    monkeypatch.delenv("NIKA_MCP_GATEWAY_SERVERS", raising=False)

    monkeypatch.setattr(
        "nika.utils.session_store.SessionStore.get_session",
        lambda self, sid: {"session_id": sid, "agent_session_id": f"opaque-{sid}"},
    )

    def advance(session_id, base, *, token, diagnosis_report):
        assert session_id == f"opaque-{diagnosis_report}"
        assert base == f"http://{diagnosis_report}:9100"
        assert token == f"phase-{diagnosis_report}"
        return {}

    monkeypatch.setattr(
        "nika.agents.mcp_config._http_advance_submission_phase", advance
    )

    def run(sid):
        class Engine(StubEngine):
            def agent_endpoints(self, handle, request):
                super().agent_endpoints(handle, request)
                return AgentEndpoints(
                    gateway_url=f"http://{sid}:9100",
                    agent_url=f"http://{sid}:9200",
                    session_token=f"session-{sid}",
                    phase_token=f"phase-{sid}",
                    servers=[sid, "task_mcp_server"],
                )

        engine = Engine()
        handle = TrialHandle(
            session_id=sid, trial_dir=f"/trials/{sid}", agent_session_id=f"opaque-{sid}"
        )
        previous = benchmark_engine()
        with pytest.raises(RuntimeError, match="end of trial"), use_engine(engine):
            rendezvous.wait()
            assert benchmark_engine() is engine
            with engine_gateway(sid, handle.trial_dir, GATEWAY) as endpoints:
                rendezvous.wait()
                assert select_session_servers("unknown_scenario") == endpoints.servers
                from nika.agents.sandbox.mcp_manifest import build_sandbox_mcp_servers

                with pytest.raises(ValueError, match="agent_session_id"):
                    build_sandbox_mcp_servers(
                        agent_session_id=sid,
                        deployment={},
                        gateway_agent_url=endpoints.agent_url,
                    )
                servers = build_sandbox_mcp_servers(
                    agent_session_id=f"opaque-{sid}",
                    deployment={
                        "scenario_name": "unknown_scenario",
                        "telemetry": ["engine_only"],
                    },
                    gateway_agent_url=endpoints.agent_url,
                )
                assert list(servers) == endpoints.servers
                assert servers[sid]["headers"]["X-Session-Id"] == f"opaque-{sid}"
                config = load_session_mcp_config(sid, "unknown_scenario")
                assert config[sid]["headers"]["X-Session-Token"] == f"session-{sid}"
                assert config[sid]["url"] == f"http://{sid}:9100/mcp/{sid}/mcp"
                assert not any(
                    value in os.environ.values()
                    for value in (
                        endpoints.phase_token,
                        endpoints.session_token,
                        endpoints.agent_url,
                    )
                )
                assert os.environ["NIKA_MCP_GATEWAY_URL"] == "http://previous:1"
                assert "NIKA_MCP_GATEWAY_SERVERS" not in os.environ
                with pytest.raises(ValueError, match="does not own"):
                    load_session_mcp_config("another-trial", "unknown_scenario")
                with pytest.raises(ValueError, match="does not own"):
                    begin_submission_mcp_phase("another-trial", sid)
                begin_submission_mcp_phase(f"opaque-{sid}", sid)
                raise RuntimeError("end of trial")
        assert benchmark_engine() is previous
        with pytest.raises(RuntimeError, match="phase token"):
            begin_submission_mcp_phase(sid, sid)
        assert engine.calls == [
            ("agent_endpoints", handle, GATEWAY),
            ("close_agent_endpoints", handle),
        ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run, ["trial-a", "trial-b"]))


def test_default_gateway_request_retains_published_engine_wire_schema() -> None:
    payload = GatewayRequest().model_dump(mode="json")
    assert "tool_call_limits" not in payload
    assert set(payload) == {"access", "sandbox", "bind_host", "agent_host"}


def test_replies_ignore_unknown_fields_and_requests_refuse_them() -> None:
    from nika.engine_protocol import TaskInfo

    # A newer engine may add reply fields or resource classes; an older frontend must still parse.
    reply = FaultCheck.model_validate({"result": "present", "checked_at": "14:02"})
    assert reply.result == "present"
    status = {"session_id": "s", "state": "ready", "added": 1}
    status["handle"] = {"session_id": "s", "trial_dir": "/t", "added": 1}
    handle = TrialStatus.model_validate(status).handle
    assert handle and handle.trial_dir == "/t"
    future_task = TaskInfo.model_validate(
        {
            "task_id": "future-1",
            "scenario": "dc_clos",
            "resource_class": "gpu_cluster",
            "label": "dc_clos/future",
        }
    )
    assert future_task.resource_class == "gpu_cluster"
    # An engine must refuse a setting it does not know rather than drop it.
    with pytest.raises(ValidationError):
        GatewayRequest.model_validate({"sandbox": True, "policy_mode": "unified"})


def test_stop_accepted_before_deploy_thread_runs_still_drains_deploy_first(
    monkeypatch,
) -> None:
    """P0.4: stop_trial must never overtake an already-accepted start_trial or begin."""
    from nika.benchmark_engine import server

    engine = StubEngine()
    trials = server._Trials(engine)
    captured: list[tuple[Callable, tuple]] = []

    class _CapturedThread:
        def __init__(self, *, target, args=(), **_kwargs):
            self._target = target
            self._args = args

        def start(self) -> None:
            captured.append((self._target, self._args))

    monkeypatch.setattr(server.threading, "Thread", _CapturedThread)

    start_status = trials.start({"request": REQUEST.model_dump(mode="json")})
    assert start_status.state == "deploying"
    stop_status = trials.stop({"handle": HANDLE.model_dump(mode="json")})
    assert stop_status.state == "stopping"
    # Even if captured targets were executed in reverse order, FIFO reservation ensures
    # deploy runs strictly before stop and settles in "stopped" (never "deployed").
    for target, args in reversed(captured):
        target(*args)

    assert [call[0] for call in engine.calls] == ["start_trial", "stop_trial"]
    assert trials.status({"session_id": HANDLE.session_id}).state == "stopped"

    # Also verify stop queued before begin thread runs drains begin then stop.
    engine.calls.clear()
    captured.clear()
    assert (
        trials.start({"request": REQUEST.model_dump(mode="json")}).state == "deploying"
    )
    for target, args in captured:
        target(*args)
    captured.clear()
    assert trials.status({"session_id": HANDLE.session_id}).state == "deployed"
    assert trials.begin({"handle": HANDLE.model_dump(mode="json")}).state == "preparing"
    assert trials.stop({"handle": HANDLE.model_dump(mode="json")}).state == "stopping"
    for target, args in reversed(captured):
        target(*args)
    assert [call[0] for call in engine.calls] == ["start_trial", "begin", "stop_trial"]
    assert trials.status({"session_id": HANDLE.session_id}).state == "stopped"


def test_engine_container_resolves_state_mounts_dynamically_and_bounds_cleanup(
    monkeypatch, tmp_path
) -> None:
    """P0.11 & P1.15a: dynamic state mounts, pipe cleanup in build, bounded docker logs."""
    import subprocess
    from unittest.mock import Mock

    from nika.benchmark_engine import container

    first = tmp_path / "first"
    second = tmp_path / "second"
    monkeypatch.setattr("nika.config.clab_runtime_root", lambda **_: tmp_path / "clab")
    monkeypatch.setattr(
        container,
        "_run",
        lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout="", stderr=""),
    )
    monkeypatch.setenv("NIKA_STATE_DIR", str(first))
    args_first = container._docker_run_args(
        "img", name="e1", run_id="r1", results_root=tmp_path / "res1", port=1, token="t"
    )
    monkeypatch.setenv("NIKA_STATE_DIR", str(second))
    args_second = container._docker_run_args(
        "img", name="e2", run_id="r2", results_root=tmp_path / "res2", port=2, token="t"
    )
    assert f"NIKA_STATE_DIR={first.resolve()}" in args_first
    assert f"NIKA_STATE_DIR={second.resolve()}" in args_second
    assert any(str(second.resolve() / "runtime") in item for item in args_second)
    assert any(str(second.resolve() / ".nika_cache") in item for item in args_second)

    # P1.15a: build_engine_image closes archive.stdout in parent and reaps archive on tar failure.
    monkeypatch.setattr(container, "git_commit", lambda _ref: "a" * 40)
    archive_proc = Mock()
    archive_proc.stdout = Mock()
    archive_proc.poll.return_value = None
    archive_proc.returncode = -15
    tar_proc = Mock()
    tar_proc.returncode = 2
    tar_proc.communicate.return_value = ("", "tar failed")

    popens = iter([archive_proc, tar_proc])
    monkeypatch.setattr(container.subprocess, "Popen", lambda *a, **kw: next(popens))
    with pytest.raises(container.EngineContainerError, match="Could not export"):
        container.build_engine_image("v-test")
    archive_proc.stdout.close.assert_called_once()
    archive_proc.terminate.assert_called_once()
    archive_proc.wait.assert_called()

    # P1.15a: stalled docker logs times out without blocking docker stop / removal check.
    commands: list[tuple[list[str], float | None]] = []

    def fake_run(args, **kw):
        commands.append((list(args), kw.get("timeout")))
        if args[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(args, 0, stdout="cid-123\n", stderr="")
        if args[:2] == ["docker", "logs"]:
            raise subprocess.TimeoutExpired(args, kw.get("timeout", 15.0))
        if args[:2] == ["docker", "stop"]:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(container, "_run", fake_run)
    monkeypatch.setattr(container, "image_id", lambda _img: "sha256:" + "0" * 64)
    monkeypatch.setattr(container, "wait_engine_ready", lambda _c: None)
    results_dir = tmp_path / "res-logs"
    results_dir.mkdir()
    with container.engine_container("img", run_id="r3", results_root=results_dir):
        pass
    log_calls = [(a, t) for a, t in commands if a[:2] == ["docker", "logs"]]
    stop_calls = [a for a, _t in commands if a[:2] == ["docker", "stop"]]
    ps_calls = [a for a, _t in commands if a[:2] == ["docker", "ps"]]
    assert len(log_calls) == 1 and log_calls[0][1] is not None
    assert len(stop_calls) == 1
    assert len(ps_calls) == 1
    assert "timed out" in (results_dir / "benchmark_engine.log").read_text()


def test_benchmark_engine_start_cleanup_and_stop_nested_finally(
    monkeypatch, tmp_path
) -> None:
    """P0.12 & P1.15e: partial deploy cleans up; gateway close failure still closes lab."""
    from unittest.mock import Mock

    from nika.benchmark_engine import engine as engine_mod
    from nika.utils.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    monkeypatch.setattr("nika.utils.session_store.SessionStore", lambda: store)

    eng = engine_mod.BenchmarkEngine()
    closed: list[tuple[str, str]] = []
    monkeypatch.setattr(
        engine_mod,
        "close_session",
        lambda *, session_id, status="finished", **_kw: closed.append(
            (session_id, status)
        ),
    )

    # 1. Partial registration before _deploy raises cleans up the partial session.
    def partial_deploy(request, *_args):
        store.create_session(
            {
                "session_id": request.session_id,
                "agent_session_id": "partial-agent",
                "session_dir": str(tmp_path / "slot"),
                "status": "running",
            }
        )
        raise RuntimeError("deploy boom")

    monkeypatch.setattr(eng, "_deploy", partial_deploy)
    req = TrialRequest(
        task={
            "scenario": "dc_clos",
            "failure": "link_down",
            "topo_size": "s",
            "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
        },
        failures=["link_down"],
        session_id="partial-1",
        trial_dir=str(tmp_path / "slot"),
    )
    with pytest.raises(RuntimeError, match="deploy boom"):
        eng.start_trial(req)
    assert closed == [("partial-1", "error")]

    # 2. FileExistsError must NOT close an existing owner's session.
    closed.clear()
    monkeypatch.setattr(
        eng,
        "_deploy",
        Mock(side_effect=FileExistsError("already exists")),
    )
    with pytest.raises(FileExistsError):
        eng.start_trial(req)
    assert closed == []

    # 3. _stop_trial still calls close_session even if _gateways.close raises.
    closed.clear()
    monkeypatch.setattr(
        eng._gateways,
        "close",
        Mock(side_effect=RuntimeError("gateway stuck")),
    )
    with pytest.raises(RuntimeError, match="gateway stuck"):
        eng._stop_trial(
            TrialHandle(session_id="trial-x", trial_dir=str(tmp_path / "slot")),
            status="finished",
        )
    assert closed == [("trial-x", "finished")]


def test_engine_server_authorized_rejects_empty_and_non_utf8_tokens() -> None:
    from nika.benchmark_engine.server import _authorized
    from nika.engine_protocol import ENGINE_TOKEN_HEADER

    header_key = ENGINE_TOKEN_HEADER.lower().encode()
    assert not _authorized({header_key: b""}, "")
    assert not _authorized({}, "")
    assert not _authorized({header_key: b"\xff\xfe"}, "secret")
    assert _authorized({header_key: b"secret"}, "secret")


def test_engine_server_maps_4xx_5xx_with_error_type_and_reconstructs_conflict() -> None:
    from starlette.testclient import TestClient

    from nika.benchmark_engine.client import TrialConflict, _status_error
    from nika.benchmark_engine.protocol import (
        ENGINE_TOKEN_HEADER,
        EngineError,
        TrialStatus,
    )
    from nika.benchmark_engine.server import create_engine_app
    from nika.utils.errors import NikaEngineError, NikaError
    from tests.benchmark.engine_helpers import TOKEN, StubEngine

    class _ErrorEngine(StubEngine):
        def describe(self, release=None):
            if release == "missing":
                raise FileNotFoundError("no release")
            if release == "conflict":
                raise FileExistsError("already open")
            if release == "bad":
                raise ValueError("bad release")
            if release == "boom":
                raise EngineError("engine broke", outcome="infra_failed")
            return super().describe(release)

    client = TestClient(
        create_engine_app(_ErrorEngine(), token=TOKEN),
        headers={ENGINE_TOKEN_HEADER: TOKEN},
    )
    for release, code, err_type in (
        ("bad", 400, "ValueError"),
        ("missing", 404, "FileNotFoundError"),
        ("conflict", 409, "FileExistsError"),
        ("boom", 500, "EngineError"),
    ):
        resp = client.post("/v1/describe", json={"release": release})
        assert resp.status_code == code, (release, resp.text)
        body = resp.json()
        assert body["error_type"] == err_type
        assert body["outcome"] == "infra_failed"

    reconstructed = _status_error(
        TrialStatus(
            session_id="s1",
            state="failed",
            error="busy",
            error_type="FileExistsError",
            outcome="infra_failed",
        )
    )
    assert isinstance(reconstructed, TrialConflict)
    assert isinstance(reconstructed, FileExistsError)
    assert isinstance(reconstructed, NikaEngineError)
    assert isinstance(reconstructed, NikaError)


def test_engine_server_returns_500_and_logs_traceback_for_unresolved_root_cause(
    caplog,
) -> None:
    import logging

    from starlette.testclient import TestClient

    from nika.benchmark_engine.protocol import ENGINE_TOKEN_HEADER
    from nika.benchmark_engine.server import create_engine_app
    from nika.evaluator.scoring import GradingError
    from nika.failures.rca import UnresolvedRootCauseError
    from nika.failures.support.kubernetes.node_filter import NodeFilterError
    from nika.net_env.synthesis.rendered import StaleRenderedConfigs
    from nika.utils.errors import http_status_for
    from tests.benchmark.engine_helpers import HANDLE, TOKEN, StubEngine

    assert http_status_for(UnresolvedRootCauseError("unresolved")) == 500
    assert http_status_for(NodeFilterError("iptables failed")) == 500
    assert http_status_for(StaleRenderedConfigs("stale configs")) == 500
    assert http_status_for(GradingError("corrupt gt")) == 500

    class _ScoringFailureEngine(StubEngine):
        def score(self, handle, *, infra_evidence=False, release=None):
            raise UnresolvedRootCauseError("cannot derive root cause")

    client = TestClient(
        create_engine_app(_ScoringFailureEngine(), token=TOKEN),
        headers={ENGINE_TOKEN_HEADER: TOKEN},
    )
    with caplog.at_level(logging.ERROR, logger="nika.benchmark_engine"):
        resp = client.post(
            "/v1/score",
            json={"handle": HANDLE.model_dump(mode="json")},
        )
    assert resp.status_code == 500
    body = resp.json()
    assert body["error_type"] == "UnresolvedRootCauseError"
    assert "cannot derive root cause" in body["error"]
    assert any(
        "engine operation score failed" in rec.message and rec.exc_info is not None
        for rec in caplog.records
    )


@pytest.mark.unit
def test_commit_date_prefers_newest_available_parent_for_backdated_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from nika.benchmark_engine import container

    table = {
        "merge": (0, "1797350400 2026-12-15T16:00:00+00:00\n"),
        "base": (128, ""),
        "pr_head": (0, "1798232745 2026-12-25T21:05:45+00:00\n"),
    }
    fetched: list[str] = []

    def fake_run(args: list[str], **_kwargs):
        if args[:3] == ["git", "cat-file", "-p"]:
            return subprocess.CompletedProcess(
                args,
                0,
                stdout="tree deadbeef\nparent base\nparent pr_head\n\nmsg\n",
                stderr="",
            )
        if args[:3] == ["git", "cat-file", "-e"]:
            target = args[3].removesuffix("^{commit}")
            return subprocess.CompletedProcess(
                args, 0 if target == "pr_head" else 1, stdout="", stderr=""
            )
        if args[:2] == ["git", "fetch"]:
            fetched.append(args[-1])
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        code, out = table[args[-1]]
        return subprocess.CompletedProcess(args, code, stdout=out, stderr="")

    monkeypatch.setattr(container, "_run", fake_run)
    assert container._commit_date("merge") == "2026-12-25T21:05:45+00:00"
    assert fetched == ["base"]


@pytest.mark.unit
def test_git_commit_fetches_missing_release_engine_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import subprocess

    from nika.benchmark_engine import container

    sha = "a" * 40
    manifest_dir = tmp_path / "benchmark" / "releases" / "0.3.0"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "RELEASE.yaml").write_text(
        f"version: 0.3.0\nengine:\n  tag: {sha}\n", encoding="utf-8"
    )
    monkeypatch.setattr(container.nika_config, "REPO_ROOT", tmp_path)

    fetched: list[str] = []
    present = False

    def fake_run(args: list[str], **_kwargs):
        nonlocal present
        if args[:3] == ["git", "rev-parse", "--verify"]:
            if present:
                return subprocess.CompletedProcess(
                    args, 0, stdout=f"{sha}\n", stderr=""
                )
            return subprocess.CompletedProcess(args, 128, stdout="", stderr="missing")
        if args[:2] == ["git", "fetch"]:
            fetched.append(args[-1])
            if args[-1] == "refs/heads/release/0.3.0":
                present = True
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(args, 128, stdout="", stderr="failed")
        raise AssertionError(f"unexpected command: {args}")

    monkeypatch.setattr(container, "_run", fake_run)
    assert container.git_commit(sha) == sha
    assert fetched == ["refs/heads/release/0.3.0"]


@pytest.mark.unit
def test_git_commit_fetches_missing_tag_and_reports_release_hint_offline(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import subprocess

    from nika.benchmark_engine import container

    manifest_dir = tmp_path / "benchmark" / "releases" / "0.2.0"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "RELEASE.yaml").write_text(
        "version: 0.2.0\nengine:\n  tag: v0.2.0\n", encoding="utf-8"
    )
    monkeypatch.setattr(container.nika_config, "REPO_ROOT", tmp_path)

    fetched: list[str] = []
    present = False

    def fake_run(args: list[str], **_kwargs):
        nonlocal present
        if args[:3] == ["git", "rev-parse", "--verify"]:
            if present:
                return subprocess.CompletedProcess(
                    args, 0, stdout=f"{'b' * 40}\n", stderr=""
                )
            return subprocess.CompletedProcess(args, 128, stdout="", stderr="missing")
        if args[:2] == ["git", "fetch"]:
            fetched.append(args[-1])
            if args[-1] == "refs/tags/v0.2.0:refs/tags/v0.2.0":
                present = True
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(args, 128, stdout="", stderr="missing")
        raise AssertionError(f"unexpected command: {args}")

    monkeypatch.setattr(container, "_run", fake_run)
    assert container.git_commit("v0.2.0") == "b" * 40
    assert fetched == [
        "refs/heads/release/0.2.0",
        "refs/tags/v0.2.0:refs/tags/v0.2.0",
    ]

    # When offline, the error names the exact release branch to fetch.
    monkeypatch.setattr(
        container,
        "_run",
        lambda args, **_kw: subprocess.CompletedProcess(
            args, 128, stdout="", stderr="offline"
        ),
    )
    with pytest.raises(container.EngineContainerError, match="release/0.2.0"):
        container.git_commit("v0.2.0")
