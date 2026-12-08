"""The benchmark frontend passes only the opaque session ID to agents."""

import asyncio
import json
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from agent.cli.claude.claude_worker import ClaudeWorker
from agent.protocols import DIAGNOSIS, SUBMISSION
from agent.runtime.contract import ENV_WORKSPACE, RUNTIME_ENV_FILENAME, TASK_FILENAME
from nika.agents.mcp_config import MCPServerConfig, agent_facing_mcp_session_id
from nika.agents.sandbox.config import ENV_GATEWAY_URL
from nika.agents.sandbox.manager import SandboxManager
from nika.agents.sandbox.sbx import backend as sbx
from nika.benchmark_engine import use_engine
from nika.benchmark_engine.client import EngineClient
from nika.benchmark_engine.engine import BenchmarkEngine
from nika.benchmark_engine.protocol import GatewayRequest, TrialHandle
from nika.remote import handlers, workflows
from nika.remote.client import RemoteClient
from nika.remote.config import RemoteConfig, remote_override
from nika.remote.protocol import McpAttachRequest, McpAttachResponse
from nika.run_config import default_run_config, reset_run_config, set_run_config
from nika.utils import session, session_store
from nika.workflows.agent import run as agent_run

pytestmark = pytest.mark.unit

INTERNAL_ID = "campus_lan__device_forwarding__t01"
AGENT_ID = "20260101-120000-a-c0ffee"


@pytest.fixture
def trial(tmp_path, monkeypatch):
    store = session_store.SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    monkeypatch.setattr(session_store, "SessionStore", lambda: store)
    monkeypatch.setattr(session, "SessionStore", lambda: store)
    monkeypatch.setattr(handlers, "SessionStore", lambda: store)
    config = default_run_config()
    config.nika.sandbox.backend = "sbx"
    set_run_config(config)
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
    try:
        yield store, row
    finally:
        reset_run_config()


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
    store, row = trial
    row.pop("agent_session_id")
    store.create_session(row | identity)
    gateway = Mock()
    sandbox_backend = Mock()
    constructor = Mock()
    monkeypatch.setattr(agent_run, "engine_gateway", gateway)
    monkeypatch.setattr(agent_run, "get_backend", sandbox_backend)
    monkeypatch.setattr(agent_run, "create_agent", constructor)

    with pytest.raises(ValueError, match="agent_session_id"):
        agent_run.start_agent(agent_type, session_id=INTERNAL_ID, stream_output=False)

    gateway.assert_not_called()
    sandbox_backend.assert_not_called()
    constructor.assert_not_called()
    assert not Path(row["session_dir"], "run.json").exists()


@pytest.mark.parametrize("agent_session_id", [None, "  "])
def test_gateway_agent_entry_points_reject_legacy_id(
    trial, monkeypatch, agent_session_id
):
    store, row = trial
    store.create_session(row | {"agent_session_id": agent_session_id})
    handle = TrialHandle(session_id=INTERNAL_ID, trial_dir=row["session_dir"])
    with pytest.raises(ValueError, match="agent_session_id"):
        BenchmarkEngine().agent_endpoints(handle, GatewayRequest())
    with pytest.raises(ValueError, match="agent_session_id"):
        handlers.handle_mcp_attach(INTERNAL_ID, McpAttachRequest())

    monkeypatch.setenv(ENV_GATEWAY_URL, "http://localhost:8800")
    with pytest.raises(ValueError, match="agent_session_id"):
        agent_facing_mcp_session_id(INTERNAL_ID)
    [host_config] = MCPServerConfig(INTERNAL_ID).load_http_config(["test"]).values()
    assert host_config["headers"]["X-Session-Id"] == INTERNAL_ID


@pytest.mark.parametrize("agent_type", ["mock", "oracle"])
def test_native_agent_uses_opaque_id_and_host_artifacts(trial, monkeypatch, agent_type):
    store, row = trial
    store.create_session(row)
    spec = agent_run.get_agent_spec(agent_type)
    agent_class = spec.load_class()
    submit = Mock(ainvoke=AsyncMock(return_value="Submission success"))
    submit.name = "submit"
    tools = AsyncMock(return_value=[submit])
    mcp_client = Mock(return_value=Mock(get_tools=tools))
    monkeypatch.setattr(f"{agent_class.__module__}.MultiServerMCPClient", mcp_client)
    if agent_type == "mock":
        monkeypatch.setattr(
            f"{agent_class.__module__}._session_device_names", lambda _: []
        )

    def inspect_agent(agent, description, *, host_session_id, **kwargs):
        assert host_session_id == INTERNAL_ID
        assert agent.session_id == AGENT_ID
        assert agent.trace_dir == row["session_dir"]
        report = asyncio.run(agent.diagnose(description))
        asyncio.run(agent.submit(report, {"resources": [], "fault_ontology": []}))

    monkeypatch.setattr(agent_run, "run_agent", inspect_agent)
    with use_engine(BenchmarkEngine()):
        agent_run.start_agent(agent_type, session_id=INTERNAL_ID, stream_output=False)

    assert mcp_client.call_count == 2
    for call in mcp_client.call_args_list:
        config = call.kwargs["connections"]
        assert config
        assert INTERNAL_ID not in json.dumps(config)
        assert all(
            server["headers"]["X-Session-Id"] == AGENT_ID for server in config.values()
        )
    assert Path(row["session_dir"], "messages.jsonl").is_file()


@pytest.mark.parametrize(
    "mode", ["sandbox", "engine-container", "remote", "firecracker"]
)
def test_sandbox_launch_inputs_use_opaque_id(trial, tmp_path, monkeypatch, mode):
    store, row = trial
    store.create_session(row)
    engine = BenchmarkEngine()
    runtime_engine = engine
    remote = nullcontext()
    expected_port = None
    if mode == "engine-container":
        # Keep the engine RPC serialization and the shared session store.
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
            session_token="trial-token",
        )
        remote_request = Mock(return_value=attach.model_dump())
        monkeypatch.setattr(RemoteClient, "_request", remote_request)
        monkeypatch.setattr(workflows, "follow_remote_logs", lambda *_: nullcontext())
        monkeypatch.setattr(workflows, "pull_session_artifacts", Mock())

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
    for name in ("ensure_available", "stage_workspace"):
        monkeypatch.setattr(sbx.SbxBackend, name, Mock())
    monkeypatch.setattr(sbx.SbxBackend, "prepare_templates", Mock(return_value=[]))
    monkeypatch.setattr(
        sbx.SbxBackend,
        "prepare_host",
        Mock(return_value={"ANTHROPIC_API_KEY": "test-key"}),
    )
    monkeypatch.setattr(sbx, "needs_agent_venv", lambda _: False)
    monkeypatch.setattr(
        "nika.agents.sandbox.workspace.agent_workspaces_root",
        lambda: tmp_path / "workspaces",
    )

    def inspect_launch(*, sandbox_session, **kwargs):
        workspace = sandbox_session.workspace_dir
        task_text = (workspace / TASK_FILENAME).read_text()
        env_text = (workspace / RUNTIME_ENV_FILENAME).read_text()
        assert task_text and env_text
        assert INTERNAL_ID not in task_text + env_text + str(workspace)
        assert workspace.name == AGENT_ID
        assert sandbox_session.sandbox_name == f"agent-{AGENT_ID}"
        assert create.call_args.args[0][2] == sandbox_session.sandbox_name
        task = json.loads(task_text)
        assert task["session_id"] == AGENT_ID
        assert task["mcp_servers"]
        assert all(
            server["headers"]["X-Session-Id"] == AGENT_ID
            for server in task["mcp_servers"].values()
        )
        if expected_port is not None:
            assert sandbox_session.gateway_port == expected_port
        env = json.loads(env_text)
        assert env[ENV_WORKSPACE] == str(workspace)
        with monkeypatch.context() as child:
            child.setenv(ENV_WORKSPACE, env[ENV_WORKSPACE])
            for phase in (DIAGNOSIS, SUBMISSION):
                worker = ClaudeWorker(
                    AGENT_ID,
                    str(workspace),
                    phase,
                    model=task["model"],
                    llm_provider="anthropic",
                    stream_output=False,
                )
                worker.workspace.mkdir(exist_ok=True)
                worker._write_mcp_config()
                data = (worker.workspace / f"{phase}_mcp_config.json").read_text()
                assert AGENT_ID in data
                assert INTERNAL_ID not in data

    inspect = Mock(side_effect=inspect_launch)
    monkeypatch.setattr(SandboxManager, "_run_in_sandbox", inspect)
    with ExitStack() as stack:
        stack.enter_context(remote)
        stack.enter_context(use_engine(runtime_engine))
        agent_run.start_agent(
            "cli.claude",
            llm_provider="anthropic",
            model="claude-test",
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
