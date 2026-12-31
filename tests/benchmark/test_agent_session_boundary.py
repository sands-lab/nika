"""The benchmark frontend passes only the opaque session ID to agents."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.cli.claude.claude_worker import ClaudeWorker
from agent.protocols import DIAGNOSIS, SUBMISSION
from agent.runtime.contract import (
    ENV_WORKSPACE,
    RUNTIME_ENV_FILENAME,
    SUBMISSION_SERVER,
    TASK_FILENAME,
)
from nika.agents.mcp_config import MCPServerConfig, agent_facing_mcp_session_id
from nika.agents.sandbox.manager import SandboxManager
from nika.agents.sandbox.sbx import backend as sbx
from nika.benchmark_engine import use_engine
from nika.benchmark_engine.client import EngineClient
from nika.benchmark_engine.container import EngineContainer
from nika.benchmark_engine.engine import BenchmarkEngine
from nika.benchmark_engine.protocol import EngineError, GatewayRequest, TrialHandle
from nika.remote import handlers, workflows
from nika.remote.client import RemoteClient
from nika.remote.config import RemoteConfig, remote_override
from nika.remote.protocol import McpAttachRequest, McpAttachResponse
from nika.run_config import default_run_config
from nika.run_config.loader import get_run_config, use_run_config
from nika.utils.session_store import SessionStore
from nika.workflows.agent import run as agent_run

pytestmark = pytest.mark.unit

INTERNAL_ID = "campus_lan__device_forwarding__t01"
AGENT_ID = "20260101-120000-a-c0ffee"


@pytest.fixture
def trial(tmp_path):
    config = default_run_config()
    config.nika.sandbox.backend = "sbx"
    directory = tmp_path / "trials" / INTERNAL_ID
    directory.mkdir(parents=True)
    row = {
        "session_id": INTERNAL_ID,
        "agent_session_id": AGENT_ID,
        "session_dir": str(directory),
        "scenario_name": "campus_lan",
        "backend": "kathara",
        "task_description": "Diagnose the network.",
    }
    with use_run_config(config):
        yield row


@pytest.fixture
def running_trial(trial):
    SessionStore().create_session(trial)
    return trial


@pytest.mark.parametrize("agent_type", ["mock", "cli.claude"])
@pytest.mark.parametrize(
    "identity",
    [
        {},
        {"agent_session_id": None},
        {"agent_session_id": ""},
        {"agent_session_id": " \t "},
        {"agent_session_id": INTERNAL_ID},
    ],
)
def test_missing_agent_id_stops_launch(trial, monkeypatch, agent_type, identity):
    trial.pop("agent_session_id")
    SessionStore().create_session(trial | identity)
    launch = Mock()
    for name in ("engine_gateway", "get_backend", "create_agent"):
        monkeypatch.setattr(agent_run, name, launch)
    with pytest.raises(ValueError, match="agent_session_id"):
        agent_run.start_agent(agent_type, session_id=INTERNAL_ID, stream_output=False)
    launch.assert_not_called()
    assert not Path(trial["session_dir"], "run.json").exists()


@pytest.mark.parametrize("agent_session_id", [None, "  ", INTERNAL_ID])
def test_gateway_agent_entry_points_reject_invalid_agent_id(trial, agent_session_id):
    SessionStore().create_session(trial | {"agent_session_id": agent_session_id})
    handle = TrialHandle(session_id=INTERNAL_ID, trial_dir=trial["session_dir"])
    with pytest.raises(ValueError, match="agent_session_id"):
        BenchmarkEngine().agent_endpoints(handle, GatewayRequest())
    with pytest.raises(ValueError, match="agent_session_id"):
        handlers.handle_mcp_attach(INTERNAL_ID, McpAttachRequest())

    with pytest.raises(ValueError, match="agent_session_id"):
        agent_facing_mcp_session_id(INTERNAL_ID)
    for for_agent in (False, True):
        with pytest.raises(ValueError, match="agent_session_id"):
            MCPServerConfig(INTERNAL_ID, for_agent=for_agent).load_http_config(
                ["test"], base_url="http://localhost:8800"
            )


@pytest.fixture
def oracle_engine(running_trial, tmp_path, monkeypatch):
    """Replace docker exec with a fresh interpreter, keeping the real worker pipes."""
    get_run_config().agent.timeout_sec = 37
    container = EngineContainer(
        "engine", "id", "image", "digest", "http://local", "secret-token"
    )
    monkeypatch.setenv("PYTHONPATH", str(Path(agent_run.__file__).resolve().parents[3]))
    popen = subprocess.Popen

    def run(release, python_args, *, cancel=False):
        children = []

        def launch(command, **kwargs):
            assert command[:2] == ["docker", "exec"]
            assert container.token not in " ".join(command)
            args = [sys.executable, *python_args(command[-1])]
            # The engine keeps its own state directory, apart from the frontend's.
            env = {**os.environ, "NIKA_STATE_DIR": str(tmp_path / "engine-state")}
            child = popen(args, cwd=tmp_path, env=env, **kwargs)
            children.append(child)
            return child

        monkeypatch.setattr(subprocess, "Popen", launch)
        try:
            with pytest.raises(KeyboardInterrupt) if cancel else nullcontext():
                agent_run.start_agent(
                    "oracle", session_id=INTERNAL_ID, diagnosis_ready=release
                )
        finally:
            (worker,) = children
            assert worker.poll() is not None
        assert (worker.returncode != 0) is cancel

    with use_engine(
        EngineClient(container.base_url, token=container.token, container=container)
    ):
        yield run


@pytest.mark.parametrize("cancel", [False, True])
def test_engine_oracle_waits_for_scheduled_diagnosis(
    running_trial, oracle_engine, tmp_path, cancel
):
    from nika.benchmark_engine import benchmark_engine

    benchmark_engine().api_version = 2
    released = tmp_path / "released"
    worker = f"""
row = {running_trial!r}
from pathlib import Path
from nika.utils.session_store import SessionStore
from nika.workflows.agent import run
from nika.execution.schedule import scheduler_for
from nika.run_config.loader import get_run_config
from nika import engine_protocol
from nika.benchmark_engine import benchmark_engine
engine_protocol.SUPPORTED_API_VERSIONS = (1, 2)
SessionStore().create_session(row)
def diagnose(kind, *, session_id, diagnosis_ready, **kwargs):
    assert kind == 'oracle' and scheduler_for(session_id) is not None
    assert benchmark_engine().api_version == 2
    assert get_run_config().agent.timeout_sec == 37
    assert kwargs['task_description'] == row['task_description']
    Path('ready').touch()
    diagnosis_ready()
    assert Path('released').exists()
run.start_agent = diagnose
"""

    def release():
        assert (tmp_path / "ready").is_file()
        if cancel:
            raise KeyboardInterrupt
        released.touch()

    oracle_engine(release, lambda source: ["-u", "-c", worker + source], cancel=cancel)
    assert released.exists() is not cancel


@pytest.mark.parametrize(
    "reply, wait_for_eof, expected",
    [
        (None, False, "infra_failed"),
        ("unknown", False, "infra_failed"),
        ("endpoint_failed", False, "endpoint_failed"),
        ("endpoint_failed", True, "infra_failed"),
    ],
)
def test_oracle_reply_before_release(
    oracle_engine, monkeypatch, reply, wait_for_eof, expected
):
    failure = reply and dict(error_type="EngineError", message="failed", outcome=reply)
    script = "import sys; sys.stdin.readline(); print(sys.argv[1], flush=True)"
    if wait_for_eof:
        monkeypatch.setattr(
            "nika.workflows.benchmark.engine_lifecycle._ORACLE_EXIT_TIMEOUT_SEC", 0.2
        )
        script += "; sys.stdin.read()"

    release = Mock()
    with pytest.raises(EngineError) as error:
        oracle_engine(release, lambda _: ["-IS", "-c", script, json.dumps(failure)])
    release.assert_not_called()
    assert error.value.outcome == expected


def _assert_agent_servers(servers):
    assert servers and INTERNAL_ID not in json.dumps(servers)
    for server in servers.values():
        assert server["headers"]["X-Session-Id"] == AGENT_ID


@pytest.mark.parametrize("agent_type", ["mock", "oracle"])
def test_native_agent_uses_opaque_id_and_host_artifacts(
    running_trial, monkeypatch, agent_type
):
    monkeypatch.setenv("NIKA_CUSTOM_MODEL", "caller-model")
    agent_class = agent_run.get_agent_spec(agent_type).load_class()

    def tool(name, result):
        return SimpleNamespace(name=name, ainvoke=AsyncMock(return_value=result))

    submit = tool("submit", "Submission success")
    mesh = tool("prometheus_query", '[{"value": 0}]')
    mcp_client = Mock(
        return_value=Mock(get_tools=AsyncMock(return_value=[submit, mesh]))
    )
    monkeypatch.setattr(f"{agent_class.__module__}.MultiServerMCPClient", mcp_client)
    if agent_type == "mock":
        monkeypatch.setattr(
            f"{agent_class.__module__}._session_device_names", lambda _: []
        )

    def inspect_agent(agent, description, *, host_session_id, **kwargs):
        assert host_session_id == INTERNAL_ID
        assert agent.session_id == AGENT_ID
        assert agent.trace_dir == running_trial["session_dir"]
        report = asyncio.run(agent.diagnose(description))
        asyncio.run(agent.submit(report, {"resources": [], "fault_ontology": []}))

    monkeypatch.setattr(agent_run, "run_agent", inspect_agent)
    with use_engine(BenchmarkEngine()):
        agent_run.start_agent(agent_type, session_id=INTERNAL_ID, stream_output=False)

    assert os.environ["NIKA_CUSTOM_MODEL"] == "caller-model"
    if agent_type == "oracle":
        mesh.ainvoke.assert_awaited_once()
        submit.ainvoke.assert_awaited_once()
    assert mcp_client.call_count == 2
    for call in mcp_client.call_args_list:
        _assert_agent_servers(call.kwargs["connections"])
    assert Path(running_trial["session_dir"], "messages.jsonl").is_file()


@pytest.fixture
def sandbox_create(tmp_path, monkeypatch):
    """Keep workspace generation and sandbox naming, with no external sbx calls."""
    create = Mock()
    monkeypatch.setattr(sbx, "run_sbx_checked", create)
    for name in (
        "run_sbx_optional",
        "allow_network_hosts",
        "revoke_network_hosts",
        "deny_network_resources",
        "install_agent_packages_in_sandbox",
        "allow_mcp_gateway",
        "deny_mcp_gateway",
    ):
        monkeypatch.setattr(sbx, name, Mock())
    monkeypatch.setattr(sbx, "sandbox_network_lockdown", lambda *_, **__: ((), ()))
    monkeypatch.setattr(sbx, "sbx_host_lock", lambda _: nullcontext())
    for name, result in {
        "ensure_available": None,
        "stage_workspace": None,
        "prepare_templates": [],
        "prepare_host": {"ANTHROPIC_API_KEY": "test-key"},
    }.items():
        monkeypatch.setattr(sbx.SbxBackend, name, Mock(return_value=result))
    monkeypatch.setattr(sbx, "needs_agent_venv", lambda _: False)
    monkeypatch.setattr(
        "nika.agents.sandbox.workspace.agent_workspaces_root",
        lambda: tmp_path / "workspaces",
    )

    return create


@pytest.mark.parametrize(
    "mode", ["sandbox", "engine-container", "remote", "firecracker"]
)
def test_sandbox_launch_inputs_use_opaque_id(
    trial, tmp_path, monkeypatch, mode, sandbox_create
):
    prompt = "Inspect loss at the branch.\n  Compare both paths.\n"
    trial["expected_root_causes"] = [{"resource_id": "node/hidden-target"}]
    SessionStore().create_session(trial)
    monkeypatch.setattr(
        "nika.mcp.gateway.phase.phase_advance_token", lambda _: "host-only-secret"
    )
    runtime_engine = BenchmarkEngine()
    remote = nullcontext()
    expected_port = None
    if mode == "engine-container":
        # Keep the engine RPC serialization and the shared session store.
        engine = runtime_engine
        runtime_engine = EngineClient("http://localhost:8080", token="test-token")

        def call(operation, payload):
            handle = TrialHandle.model_validate(payload["handle"])
            if operation == "agent_endpoints":
                request = GatewayRequest.model_validate(payload["request"])
                return engine.agent_endpoints(handle, request).model_dump()
            assert operation == "close_agent_endpoints"
            engine.close_agent_endpoints(handle)

        monkeypatch.setattr(runtime_engine, "_call", call)
    elif mode in {"remote", "firecracker"}:
        # Firecracker uses the remote client with a forwarded guest port.
        forwarded_ports = {8800: 18800} if mode == "firecracker" else {}
        expected_port = forwarded_ports.get(8800, 8800)
        remote = remote_override(
            RemoteConfig(
                enabled=True,
                url="http://localhost:8700",
                artifact_root="",
                gateway_ports=forwarded_ports,
                disposable_lab=mode == "firecracker",
            )
        )
        attach = McpAttachResponse(
            session_id=INTERNAL_ID,
            gateway_port=8800,
            gateway_base_url="http://0.0.0.0:8800",
            phase_token="host-only-secret",
            session_token="trial-token",
        )
        remote_request = Mock(return_value=attach.model_dump())
        monkeypatch.setattr(RemoteClient, "_request", remote_request)
        monkeypatch.setattr(workflows, "follow_remote_logs", lambda *_: nullcontext())
        monkeypatch.setattr(workflows, "pull_session_artifacts", Mock())

    def inspect_launch(*, sandbox_session, **kwargs):
        workspace = sandbox_session.workspace_dir
        task_text = (workspace / TASK_FILENAME).read_text()
        env_text = (workspace / RUNTIME_ENV_FILENAME).read_text()
        assert task_text and env_text
        artifacts = task_text + env_text
        assert INTERNAL_ID not in artifacts + str(workspace)
        assert "host-only-secret" not in artifacts
        assert "hidden-target" not in artifacts
        assert workspace.name == AGENT_ID
        assert sandbox_session.sandbox_name == f"agent-{AGENT_ID}"
        assert sandbox_create.call_args.args[0][2] == sandbox_session.sandbox_name
        task = json.loads(task_text)
        assert task["session_id"] == AGENT_ID
        assert task["task_description"] == prompt
        _assert_agent_servers(task["mcp_servers"])
        if expected_port is not None:
            assert sandbox_session.gateway_port == expected_port
        env = json.loads(env_text)
        assert env[ENV_WORKSPACE] == str(workspace)
        with monkeypatch.context() as child:
            child.setenv(ENV_WORKSPACE, env[ENV_WORKSPACE])
            for phase, expected in [
                (DIAGNOSIS, set(task["mcp_servers"]) - {SUBMISSION_SERVER}),
                (SUBMISSION, {SUBMISSION_SERVER}),
            ]:
                worker = ClaudeWorker(
                    AGENT_ID,
                    str(workspace),
                    phase,
                    model=task["model"],
                    llm_provider="anthropic",
                    stream_output=False,
                )
                worker._setup_workspace()
                data = (worker.workspace / f"{phase}_mcp_config.json").read_text()
                assert AGENT_ID in data
                assert INTERNAL_ID not in data
                assert "host-only-secret" not in data
                assert set(json.loads(data)["mcpServers"]) == expected

    inspect = Mock(side_effect=inspect_launch)
    monkeypatch.setattr(SandboxManager, "_run_in_sandbox", inspect)
    with remote, use_engine(runtime_engine):
        agent_run.start_agent(
            "cli.claude",
            llm_provider="anthropic",
            model="claude-test",
            task_description=prompt,
            session_id=INTERNAL_ID,
            stream_output=False,
            sandbox_keep_container=False,
        )
    inspect.assert_called_once()
    if expected_port is not None:
        assert (
            remote_request.call_args_list[0].args[1]
            == f"/v1/sessions/{INTERNAL_ID}/mcp/attach"
        )
    assert not (tmp_path / "workspaces" / AGENT_ID).exists()


@pytest.fixture
def watch(running_trial, monkeypatch):
    presence = Mock()
    monkeypatch.setattr("nika.execution.presence.PresenceWatch", lambda *_: presence)
    return presence


def test_schedule_interrupt_before_release_cancels_pending_checks(monkeypatch, watch):
    """Cancellation before the first diagnosis must not count as an agent turn."""
    events = Mock()
    monkeypatch.setattr(agent_run, "engine_gateway", lambda *_: nullcontext())
    monkeypatch.setattr(agent_run, "create_agent", lambda *a, **kw: object())
    monkeypatch.setattr(
        agent_run, "run_agent", lambda *a, **kw: pytest.fail("diagnosis started")
    )
    for name in ("log_event", "log_error_event"):
        monkeypatch.setattr(agent_run, name, events)

    with pytest.raises(KeyboardInterrupt):
        agent_run.start_agent(
            "mock",
            session_id=INTERNAL_ID,
            stream_output=False,
            diagnosis_ready=Mock(side_effect=KeyboardInterrupt),
            check_fault_presence=True,
        )
    assert [e.args[0] for e in events.call_args_list] == ["agent_preparing"]
    watch.start.assert_not_called()
    watch.finish.assert_not_called()
    watch.cancel.assert_called_once()


@pytest.mark.parametrize("failure", ["start", "print", "interrupt"])
def test_startup_failure_stops_presence_checks(monkeypatch, watch, failure):
    monkeypatch.setenv("NIKA_CUSTOM_MODEL", "caller-model")
    error = KeyboardInterrupt() if failure == "interrupt" else BrokenPipeError("closed")
    if failure == "start":
        watch.start.side_effect = error
    else:
        monkeypatch.setattr("builtins.print", Mock(side_effect=error))
    log = Mock(side_effect=OSError("log unavailable"))
    monkeypatch.setattr(agent_run, "log_error_event", log)
    watch.finish.side_effect = RuntimeError("check failed")

    with pytest.raises(type(error)) as caught:
        agent_run.start_agent("mock", session_id=INTERNAL_ID, check_fault_presence=True)
    assert os.environ["NIKA_CUSTOM_MODEL"] == "caller-model"
    assert caught.value is error
    watch.start.assert_called_once()
    if failure == "interrupt":
        log.assert_not_called()
        watch.cancel.assert_called_once()
        watch.finish.assert_not_called()
    else:
        assert log.call_args.args[0] == "agent_error"
        watch.finish.assert_called_once()
        assert len(error.__notes__) == 2


def test_missing_custom_url_stops_before_sandbox_preparation(
    running_trial, monkeypatch
):
    config = get_run_config()
    config.agent.provider = "custom"
    config.agent.base_url = None
    monkeypatch.setenv("NIKA_CUSTOM_BASE_URL", "http://stale.invalid/v1")
    prepare = Mock()
    monkeypatch.setattr(agent_run._AgentLaunch, "prepare", prepare)
    with pytest.raises(ValueError, match="agent.base_url"):
        agent_run.start_agent("cli.codex", model="example", session_id=INTERNAL_ID)
    prepare.assert_not_called()


def test_direct_start_agent_preflights_pinned_engine_capabilities(
    running_trial, monkeypatch
):
    from nika.release.catalog import ReleaseError

    run_oracle_mock = Mock()
    monkeypatch.setattr(
        "nika.workflows.benchmark.engine_lifecycle.run_oracle", run_oracle_mock
    )
    container_010 = EngineContainer(
        "engine-010",
        "id-010",
        "nika/benchmark-engine:489acb5e74e4",
        "digest",
        "http://local",
        "secret-token",
    )
    with use_engine(
        EngineClient(
            container_010.base_url,
            token=container_010.token,
            container=container_010,
        )
    ):
        with pytest.raises(ReleaseError, match=r"489acb5e74e4.*nika\.agents\.oracle"):
            agent_run.start_agent("oracle", session_id=INTERNAL_ID, stream_output=False)
    run_oracle_mock.assert_not_called()

    gateway_mock = Mock()
    monkeypatch.setattr(agent_run, "engine_gateway", gateway_mock)
    container_020 = EngineContainer(
        "engine-020",
        "id-020",
        "nika/benchmark-engine:5abbbbc3d90f",
        "digest",
        "http://local",
        "secret-token",
    )
    cfg = default_run_config()
    cfg.agent.tool_call_limits = {"diagnosis": 3}
    with (
        use_run_config(cfg),
        use_engine(
            EngineClient(
                container_020.base_url,
                token=container_020.token,
                container=container_020,
            )
        ),
    ):
        with pytest.raises(ReleaseError, match=r"5abbbbc3d90f.*tool_call_limits"):
            agent_run.start_agent("oracle", session_id=INTERNAL_ID, stream_output=False)
        with pytest.raises(ReleaseError, match=r"5abbbbc3d90f.*tool_call_limits"):
            agent_run.start_agent("mock", session_id=INTERNAL_ID, stream_output=False)
        from nika.engine_protocol import EngineDescription

        client = EngineClient(
            container_020.base_url, token=container_020.token, container=container_020
        )
        client.release_description = EngineDescription(
            api_versions=[1],
            release_id="nika-bench",
            release_version="0.2.0",
            capabilities={"tool_call_limits": True, "native_oracle": True},
        )
        with use_engine(client):
            agent_run.start_agent("oracle", session_id=INTERNAL_ID, stream_output=False)
    run_oracle_mock.assert_called_once()
    gateway_mock.assert_not_called()


def test_host_deployment_projection_preserves_unknown_fields(trial):
    from nika.utils.session import Session
    from nika.workflows.benchmark.trial_record import TrialRecord
    from nika.workflows.eval.session import TrialChanged

    row = dict(trial, unknown={"opaque": "value"})
    store = SessionStore()
    store.create_session(row)
    runtime = Session().load_running_session(session_id=row["session_id"])
    handle = TrialHandle(
        session_id=row["session_id"],
        trial_dir=row["session_dir"],
        agent_session_id=row["agent_session_id"],
    )
    record = TrialRecord.create(handle, engine={}, facts=row)
    for obj in (runtime, record):
        projection = obj.deployment()
        assert projection["unknown"] is obj.unknown
        assert obj.resolve_agent_session_id() == row["agent_session_id"]
        assert "store" not in projection and not any(
            k.startswith("_owner_") for k in projection
        )
        projection.clear()
        assert obj.unknown == row["unknown"]
    record.update_session(sandbox_backend="sbx")
    assert "sandbox_backend" not in store.get_session(row["session_id"])
    (handle.trial_path / "run.json").write_text('{"agent_session_id":"replacement"}')
    with pytest.raises(TrialChanged):
        record.update_session(ready=True)


def test_engine_gateway_propagates_agent_session_id_on_handle(trial):
    from nika.agents.mcp_config import engine_gateway
    from nika.engine_protocol import AgentEndpoints, GatewayRequest

    seen: list[tuple[str, TrialHandle]] = []

    class _FakeEngine:
        def agent_endpoints(
            self, handle: TrialHandle, request: GatewayRequest
        ) -> AgentEndpoints:
            seen.append(("open", handle))
            return AgentEndpoints(
                gateway_url="http://127.0.0.1:9999/mcp",
                agent_url="http://127.0.0.1:9999/mcp",
                session_token="sess-tok",
                phase_token="tok",
                servers=["pingmesh_mcp_server"],
            )

        def close_agent_endpoints(self, handle: TrialHandle) -> None:
            seen.append(("close", handle))

    with (
        use_engine(_FakeEngine()),
        engine_gateway(
            trial["session_id"],
            trial["session_dir"],
            GatewayRequest(),
            trial["agent_session_id"],
        ),
    ):
        pass

    assert [(op, h.session_id, h.agent_session_id) for op, h in seen] == [
        ("open", trial["session_id"], trial["agent_session_id"]),
        ("close", trial["session_id"], trial["agent_session_id"]),
    ]


def test_agent_spec_rejects_a_class_that_is_not_an_agent():
    from dataclasses import replace

    from nika.agents.registry import get_agent_spec

    spec = replace(get_agent_spec("mock"), class_path="pathlib:Path")
    with pytest.raises(ValueError, match="not a DiagnosisAgent"):
        spec.load_class()
