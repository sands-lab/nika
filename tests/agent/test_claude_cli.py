from __future__ import annotations

import asyncio
import json
import os
import unittest.mock

import pytest

from agent.cli.claude.claude_worker import ClaudeWorker, _build_mcp_json
from agent.cli.claude.config import claude_env, use_bare_claude_mode

pytestmark = pytest.mark.unit


class ClaudeConfigTest:
    """Claude Code settings from the sandbox environment."""

    def test_api_key_mode_is_bare_and_aliases_the_auth_token(self) -> None:
        with unittest.mock.patch.dict(
            os.environ, {"ANTHROPIC_API_KEY": "placeholder"}, clear=True
        ):
            assert use_bare_claude_mode()
            env = claude_env(max_tokens=512)
        assert env["ANTHROPIC_AUTH_TOKEN"] == "placeholder"
        assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "512"
        assert env["DISABLE_AUTOUPDATER"] == "1"

    def test_subscription_mode_disables_bare(self) -> None:
        with unittest.mock.patch.dict(
            os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "proxy-token-x"}, clear=True
        ):
            assert not use_bare_claude_mode()
            assert "ANTHROPIC_AUTH_TOKEN" not in claude_env()
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            assert not use_bare_claude_mode()


def test_stdio_servers_keep_separate_arguments_and_environment():
    base = {
        "command": "python3",
        "args": ["/path/base.py"],
        "env": {"SESSION": "sess-abc"},
    }
    task = {"command": "python3", "args": ["/path/task.py"]}
    config = json.loads(
        _build_mcp_json({"kathara_base_mcp_server": base, "task_mcp_server": task})
    )
    assert config["mcpServers"] == {
        "kathara_base_mcp_server": {"type": "stdio", **base},
        "task_mcp_server": {"type": "stdio", **task},
    }


def test_claude_mcp_config(tmp_path, phase_server):
    phase, server = phase_server
    worker = ClaudeWorker(
        "sess", tmp_path, phase, "test-model", llm_provider="anthropic"
    )
    worker._setup_workspace()
    config = json.loads(worker._mcp_config_path.read_text())
    assert set(config["mcpServers"]) == {server}


def test_claude_runs_with_only_its_mcp_tools(tmp_path, agent_task) -> None:
    """``claude -p`` loads only its MCP config and no network built-ins."""
    agent_task()
    worker = ClaudeWorker(
        "sess", tmp_path, "diagnosis", "test-model", llm_provider="anthropic"
    )
    captured: dict = {}

    async def fake_exec(*cmd, env, **_kwargs):
        captured.update(cmd=list(cmd), env=env)
        raise FileNotFoundError

    with unittest.mock.patch(
        "asyncio.create_subprocess_exec",
        side_effect=fake_exec,
    ):
        asyncio.run(worker.run("prompt"))

    cmd = captured["cmd"]
    assert "--strict-mcp-config" in cmd
    assert "--disallowedTools=WebSearch,WebFetch" in cmd
    assert cmd[-1] == "prompt"
    assert captured["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert captured["env"]["MCP_TOOL_TIMEOUT"] == "300000"
    assert captured["env"]["CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS"] == "0"
