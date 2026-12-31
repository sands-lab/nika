"""Phase validation and the boundary between SDK setup and model requests."""

import asyncio
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent.cli.claude.claude_worker import ClaudeWorker
from agent.cli.codex.codex_worker import CodexWorker
from agent.cli.dsh.dsh_worker import DshWorker
from agent.cli.opencode.opencode_worker import OpenCodeWorker
from agent.sdk.claude_sdk.agent import ClaudeSdkAgent
from agent.sdk.claude_sdk.worker import ClaudeSdkWorker
from agent.sdk.codex_sdk.agent import CodexSdkAgent
from agent.sdk.codex_sdk.worker import CodexSdkWorker
from tests.agent._assertions import read_messages

pytestmark = pytest.mark.unit


def test_claude_sdk_model(agent_task):
    agent_task()
    assert (
        ClaudeSdkAgent("sess", "custom-model", llm_provider="anthropic").model
        == "custom-model"
    )
    with pytest.raises(ValueError, match="no Claude model"):
        ClaudeSdkAgent("sess", "  ", llm_provider="anthropic")


@pytest.mark.parametrize(
    "worker",
    [
        ClaudeWorker,
        ClaudeSdkWorker,
        CodexWorker,
        CodexSdkWorker,
        DshWorker,
        OpenCodeWorker,
    ],
)
def test_unknown_phase_cannot_select_tools(tmp_path, worker):
    with pytest.raises(ValueError, match="phase must be"):
        worker("sess", tmp_path, "other", model="test", llm_provider="custom")


@pytest.mark.parametrize("worker", [CodexWorker, CodexSdkWorker])
def test_codex_effort(tmp_path, worker):
    options = dict(llm_provider="openai", phase="diagnosis")
    assert (
        worker("sess", tmp_path, reasoning_effort="medium", **options).reasoning_effort
        == "medium"
    )
    for bad in ("invalid", "max"):
        with pytest.raises(ValueError, match="reasoning_effort"):
            worker("sess", tmp_path, reasoning_effort=bad, **options)


@pytest.mark.parametrize("agent", [ClaudeSdkAgent, CodexSdkAgent])
@pytest.mark.parametrize("ready", [False, True], ids=["setup-error", "query-error"])
def test_sdk_activity_begins_at_request(agent_task, monkeypatch, agent, ready):
    workspace = agent_task(
        mcp_servers={
            "network": {"transport": "http", "url": "http://gw/mcp", "headers": {}}
        }
    )

    class Client:
        async def get_mcp_status(self):
            return {
                "mcpServers": [
                    {"name": "network", "status": "connected" if ready else "failed"}
                ]
            }

        async def thread_start(self, **kwargs):
            if not ready:
                raise RuntimeError("thread setup failed")
            return self

        async def query(self, prompt):
            raise RuntimeError("query failed")

        turn = query

    def client(**kwargs):
        return nullcontext(Client())

    monkeypatch.setitem(
        sys.modules,
        "claude_agent_sdk",
        SimpleNamespace(
            ClaudeSDKClient=client,
            ClaudeAgentOptions=SimpleNamespace,
            ResultMessage=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "openai_codex",
        SimpleNamespace(
            AsyncCodex=client,
            CodexConfig=SimpleNamespace,
            Sandbox=SimpleNamespace(workspace_write="workspace-write"),
        ),
    )
    monkeypatch.setattr(CodexSdkWorker, "_setup_workspace", lambda self: None)
    harness = agent("sess", "test", llm_provider="custom", stream_output=False)
    with pytest.raises(
        RuntimeError,
        match="query failed" if ready else "network=failed|thread setup failed",
    ):
        asyncio.run(harness.run_diagnosis("task"))
    events = [row["event"] for row in read_messages(workspace)]
    assert events.count("llm_start") == int(ready)
    assert events[-1] == "agent_error"
