from __future__ import annotations

import asyncio
import json
import os
import sys
import tomllib

import pytest

from agent.cli.codex.codex_worker import (
    CodexSubprocessStallError,
    CodexWorker,
    _fatal_codex_error_message,
    _is_productive_codex_event,
    _reconnect_transport_failed,
)
from agent.cli.codex.config import build_mcp_toml, write_codex_auth
from agent.cli.worker_common import MaxStepsReached
from agent.protocols import DIAGNOSIS
from tests.agent._assertions import read_messages

pytestmark = pytest.mark.unit


class CodexMcpTomlTest:
    """MCP config TOML generation for Codex CLI."""

    def test_noninteractive_approval_applies_to_all_servers(self):
        headers = {"X.Nika": 'value with "quotes" and a \\backslash'}
        local = {
            "command": "python3",
            "args": ["/path/base.py", 'arg "q"'],
            "env": {"NIKA_SESSION_ID": "sess-123"},
        }
        remote = {
            "transport": "http",
            "url": "http://host.docker.internal:12345/mcp/task/mcp",
        }
        inputs = {
            "kathara_base_mcp_server": local,
            "task_mcp_server": {"command": "python3", "args": ["/path/task.py"]},
            "remote": remote,
            "remote.v1": {**remote, "headers": headers},
        }
        config = tomllib.loads(build_mcp_toml(inputs))
        assert config["approval_policy"] == "never"
        assert config["sandbox_mode"] == "workspace-write"
        assert config["web_search"] == "disabled"
        assert config["sandbox_workspace_write"]["network_access"] is True
        assert "experimental_use_rmcp_client" not in config
        servers = config["mcp_servers"]
        assert servers.keys() == inputs.keys()
        assert all(
            server["default_tools_approval_mode"] == "approve"
            for server in servers.values()
        )
        assert servers["kathara_base_mcp_server"].items() >= local.items()
        for name in ("remote", "remote.v1"):
            assert servers[name]["required"] is True
            assert servers[name]["url"] == remote["url"]
        assert "http_headers" not in servers["remote"]
        assert servers["remote.v1"]["http_headers"] == headers

    def test_registers_custom_model_provider(self, monkeypatch) -> None:
        monkeypatch.setenv("OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
        toml = build_mcp_toml({}, provider="custom")
        assert 'model_provider = "custom_llm"' in toml
        assert "[model_providers.custom_llm]" in toml
        assert 'base_url = "https://openrouter.ai/api/v1"' in toml
        assert 'env_key = "OPENAI_API_KEY"' in toml
        assert 'wire_api = "responses"' in toml

    def test_registers_deepseek_model_provider(self) -> None:
        toml = build_mcp_toml({}, provider="deepseek")
        assert 'model_provider = "deepseek_llm"' in toml
        assert "[model_providers.deepseek_llm]" in toml
        assert "api.deepseek.com" in toml

    def test_openai_provider_skips_custom_block(self) -> None:
        toml = build_mcp_toml({}, provider="openai")
        assert "model_provider" not in toml
        assert "model_providers." not in toml


class CodexProgressDetectionTest:
    """Codex JSONL progress / reconnect stall detection."""

    def test_only_completed_work_extends_the_stall_deadline(self):
        tool = {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "status": "completed"},
        }
        assert _is_productive_codex_event(tool)
        retry = {"type": "error", "message": "Reconnecting... 2/5 (request timed out)"}
        assert not _is_productive_codex_event(retry)
        assert not _reconnect_transport_failed(retry)
        fallback = {
            "type": "item.completed",
            "item": {
                "type": "error",
                "message": "Falling back from WebSockets to HTTPS transport. request timed out",
            },
        }
        assert _reconnect_transport_failed(fallback)
        assert not _is_productive_codex_event(fallback)

    def test_only_real_auth_errors_are_fatal(self) -> None:
        warning = (
            "Under-development features enabled: non_prefixed_mcp_tool_names. To "
            "suppress this warning, set `suppress_unstable_features_warning = true` "
            "in /ws/agent_workspaces/20261020-114015-a-17224f/.codex_home/config.toml."
        )
        assert _fatal_codex_error_message({"type": "error", "message": warning}) is None
        path_401 = "stream error at /tmp/run-114015/x: unexpected EOF"
        assert (
            _fatal_codex_error_message({"type": "error", "message": path_401}) is None
        )
        auth = "unexpected status 401 Unauthorized: invalid token"
        assert _fatal_codex_error_message({"type": "error", "message": auth}) == auth
        for error in (auth, {"message": auth}):
            assert (
                _fatal_codex_error_message({"type": "turn.failed", "error": error})
                == auth
            )
        missing = "404 Not Found: model 'x' does not exist"
        assert (
            _fatal_codex_error_message({"type": "error", "message": missing}) == missing
        )
        busy = "unexpected status 503 Service Unavailable: no healthy backend"
        assert _fatal_codex_error_message({"type": "error", "message": busy}) is None
        assert (
            _fatal_codex_error_message({"type": "turn.failed", "error": busy}) is None
        )

    def test_reconnect_deadline_still_reaps_cli_after_stdout_closes(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            "agent.cli.codex.codex_worker.RECONNECT_STALL_TIMEOUT_S", 0.1
        )
        worker = CodexWorker("s1", str(tmp_path), DIAGNOSIS, llm_provider="openai")
        worker.workspace.mkdir()
        script = """
import os, time
with open("pid", "w") as f:
    f.write(str(os.getpid()))
print('{"type":"error","message":"Reconnecting... 5/5 (request timed out)"}', flush=True)
os.close(1)
time.sleep(3)
"""
        with pytest.raises(CodexSubprocessStallError) as error:
            asyncio.run(worker._run_codex([sys.executable, "-I", "-c", script], {}))
        assert error.value.reconnect_failure
        with pytest.raises(ProcessLookupError):
            os.kill(int((worker.workspace / "pid").read_text()), 0)


class CodexWorkerConfigTest:
    """CodexWorker constructor validation."""

    @pytest.mark.parametrize("sandbox_provider", [False, True])
    def test_writes_only_phase_allowed_mcp_servers(
        self, monkeypatch, tmp_path, phase_server, sandbox_provider
    ):
        phase, server = phase_server
        monkeypatch.setattr(
            "agent.cli.codex.config.prepare_codex_workspace", lambda _path: None
        )
        native_home = tmp_path / "native_codex_home"
        native_home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(native_home))
        if sandbox_provider:
            # A sandbox runtime's own Codex config routes the subscription.
            (native_home / "config.toml").write_text(
                'model_provider = "sandboxd"\n'
                'forced_login_method = "api"\n'
                "[model_providers.sandboxd]\n"
                'name = "Sandbox Proxy"\n'
                'base_url = "https://chatgpt.com/backend-api/codex"\n'
                'experimental_bearer_token = "test-proxy-placeholder"\n'
                "requires_openai_auth = false\n"
                "[mcp_servers.native_server]\n"
                'url = "http://native"\n'
            )
        worker = CodexWorker(
            session_id="sess-123",
            session_dir=tmp_path,
            phase=phase,
            llm_provider="openai",
        )
        worker._setup_workspace()
        config = tomllib.loads((worker._codex_home / "config.toml").read_text())
        assert set(config["mcp_servers"]) == {server}
        # Slow NIKA tools fail as tool errors before the stall timer fires.
        assert {srv["tool_timeout_sec"] for srv in config["mcp_servers"].values()} == {
            120.0
        }
        if sandbox_provider:
            assert config["model_provider"] == "sandboxd"
            assert config["forced_login_method"] == "api"
            assert config["model_providers"]["sandboxd"] == {
                "name": "Sandbox Proxy",
                "base_url": "https://chatgpt.com/backend-api/codex",
                "experimental_bearer_token": "test-proxy-placeholder",
                "requires_openai_auth": False,
            }
        else:
            assert "model_provider" not in config

    @pytest.mark.parametrize("window", [65536, None])
    def test_served_context_limit_reaches_codex_config(
        self, monkeypatch, tmp_path, agent_task, window
    ) -> None:
        from nika.agents import provider_env
        from nika.agents.registry import get_agent_spec
        from nika.agents.sandbox.manager import SandboxManager

        agent_task()
        monkeypatch.setenv("NIKA_CUSTOM_BASE_URL", "http://served.example/v1")
        probe = []

        def served_window(base_url, model):
            probe.append((base_url, model))
            return window

        monkeypatch.setattr(provider_env, "_served_max_model_len", served_window)
        manager = SandboxManager.__new__(SandboxManager)
        env = manager._runtime_env(
            spec=get_agent_spec("cli.codex"),
            model="served-model",
            llm_provider="custom",
            credential_env={},
            sandbox_workspace="/workspace",
        )
        assert probe == [("http://served.example/v1", "served-model")]
        monkeypatch.delenv("MODEL_CONTEXT_WINDOW", raising=False)
        if "MODEL_CONTEXT_WINDOW" in env:
            monkeypatch.setenv("MODEL_CONTEXT_WINDOW", env["MODEL_CONTEXT_WINDOW"])
        worker = CodexWorker(
            session_id="sess-123",
            session_dir=tmp_path,
            phase=DIAGNOSIS,
            model="served-model",
            llm_provider="custom",
        )
        worker._setup_workspace()
        config = tomllib.loads((worker._codex_home / "config.toml").read_text())
        if window is None:
            assert "model_context_window" not in config
            assert "model_auto_compact_token_limit" not in config
        else:
            assert config["model_context_window"] == window
            assert config["model_auto_compact_token_limit"] == window * 9 // 10

    def test_api_key_placeholder_becomes_codex_auth(
        self, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "proxy-managed")
        write_codex_auth(tmp_path / "home")
        auth = json.loads((tmp_path / "home" / "auth.json").read_text())
        assert auth == {"OPENAI_API_KEY": "proxy-managed", "auth_mode": "apikey"}
        # A subscription leaves the key unset: no auth file.
        monkeypatch.delenv("OPENAI_API_KEY")
        write_codex_auth(tmp_path / "other")
        assert not (tmp_path / "other" / "auth.json").exists()


def _diagnosis_worker(tmp_path, session_id: str, **options) -> CodexWorker:
    return CodexWorker(
        session_id=session_id,
        session_dir=str(tmp_path),
        phase=DIAGNOSIS,
        llm_provider="openai",
        stream_output=False,
        **options,
    )


class CodexToolLoggingTest:
    """Canonical messages.jsonl rows for Codex MCP tool calls."""

    def test_mcp_tool_call_emits_tool_events_not_item_mirrors(self, tmp_path) -> None:
        worker = _diagnosis_worker(tmp_path, "sess-log")
        item = {
            "type": "mcp_tool_call",
            "id": "call_1",
            "tool": "show_bgp_summary",
            "arguments": {"device": "router1"},
        }
        result = {"content": [{"type": "text", "text": "neighbor down"}]}
        worker._log_codex_event({"type": "item.started", "item": item})
        worker._log_codex_event(
            {
                "type": "item.completed",
                "item": {**item, "status": "completed", "result": result},
            }
        )
        worker._log_codex_event(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "BGP is down."},
            }
        )
        rows = read_messages(tmp_path)
        rows = [r for r in rows if r["event"] not in {"llm_start", "llm_end"}]
        assert [r["event"] for r in rows] == [
            "tool_start",
            "tool_end",
            "item.completed",
        ]
        assert rows[0]["tool"]["name"] == "show_bgp_summary"
        assert '"device": "router1"' in rows[0]["input"] or rows[0]["input"] == {
            "device": "router1"
        }
        assert "neighbor down" in str(rows[1].get("output"))
        assert rows[2]["codex_event"]["item"]["type"] == "agent_message"
        # UTC-aware timestamps from MessageLogger
        assert rows[0]["timestamp"].endswith("+00:00") or rows[0]["timestamp"].endswith(
            "Z"
        )

    def test_command_execution_emits_bash_tool_events(self, tmp_path) -> None:
        worker = _diagnosis_worker(tmp_path, "sess-bash")
        item = {
            "type": "command_execution",
            "id": "item_2",
            "command": "/bin/bash -lc 'echo hi'",
        }
        worker._log_codex_event(
            {"type": "item.started", "item": {**item, "status": "in_progress"}}
        )
        result = {
            **item,
            "aggregated_output": "hi\n",
            "exit_code": 0,
            "status": "completed",
        }
        worker._log_codex_event({"type": "item.completed", "item": result})
        rows = read_messages(tmp_path)
        assert [r["event"] for r in rows] == ["llm_start", "tool_start", "tool_end"]
        rows = rows[1:]
        assert rows[0]["tool"]["name"] == "bash"
        assert "echo hi" in str(rows[0]["input"])
        assert rows[1]["output"] == "hi\n"


class CodexStepBudgetTest:
    """cli.codex counts model responses like the other agents' max_steps."""

    @staticmethod
    def _tool(event_type: str, item_id: str) -> dict:
        return {
            "type": event_type,
            "item": {
                "type": "mcp_tool_call",
                "id": item_id,
                "tool": "ping_pair",
                "arguments": {},
                "status": "completed",
                "result": {"content": []},
            },
        }

    def test_one_llm_end_per_response_with_turn_usage(self, tmp_path) -> None:
        worker = _diagnosis_worker(tmp_path, "sess-steps", max_steps=5)
        # Response 1: two parallel calls; response 2: one call; response 3: text.
        for event in (
            {"type": "turn.started"},
            self._tool("item.started", "a"),
            self._tool("item.started", "b"),
            self._tool("item.completed", "a"),
            self._tool("item.completed", "b"),
            self._tool("item.started", "c"),
            self._tool("item.completed", "c"),
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "done"},
            },
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 90, "output_tokens": 9},
            },
        ):
            worker._log_codex_event(event)
        rows = read_messages(tmp_path)
        ends = [r for r in rows if r["event"] == "llm_end"]
        assert len(ends) == 3
        assert [r["event"] for r in rows].count("llm_start") == 3
        assert ends[-1]["text"] == "done"
        assert ends[-1]["usage_metadata"]["input_tokens"] == 90
        assert all(r["event"] != "turn.completed" for r in rows)

    def test_response_past_max_steps_stops_codex(self, tmp_path) -> None:
        worker = _diagnosis_worker(tmp_path, "sess-limit", max_steps=1)
        worker._log_codex_event(self._tool("item.started", "a"))
        worker._log_codex_event(self._tool("item.completed", "a"))
        with pytest.raises(MaxStepsReached):
            worker._log_codex_event(self._tool("item.started", "b"))

    def test_host_budget_allows_sequential_tools_past_inferred_limit(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setenv("AGENT_HOST_MODEL_BUDGET", "1")
        worker = _diagnosis_worker(tmp_path, "sess-host-budget", max_steps=1)
        # One API response may issue calls which Codex executes sequentially.
        for item_id in ("a", "b", "c"):
            worker._log_codex_event(self._tool("item.started", item_id))
            worker._log_codex_event(self._tool("item.completed", item_id))
        rows = read_messages(tmp_path)
        assert [r["response"] for r in rows if r["event"] == "llm_start"] == [1, 2, 3]
