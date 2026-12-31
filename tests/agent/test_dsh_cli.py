from __future__ import annotations

import os
import unittest.mock

import pytest
import yaml

from agent.cli.dsh.config import dsh_env, map_dsh_effort
from agent.cli.dsh.dsh_worker import (
    MCP_TOOL_TIMEOUT_MS,
    DshWorker,
    build_headless_patch,
    sanitize_mcp_server_name,
)
from agent.cli.worker_common import MaxStepsReached
from agent.protocols import DIAGNOSIS
from tests.agent._assertions import read_messages

pytestmark = pytest.mark.unit


class DshMcpPatchTest:
    """Headless-profile patch generation for DeepSeek Harness MCP clients."""

    @pytest.mark.parametrize(
        ("effort", "native", "window"),
        [("xhigh", "max", None), ("high", "high", 1_000_000)],
    )
    def test_proxy_reasoning_and_context(self, monkeypatch, effort, native, window):
        monkeypatch.setattr(
            "agent.cli.dsh.dsh_worker.model_context_window", lambda *args: window
        )
        patch = build_headless_patch(
            {},
            model="custom-model",
            base_url="http://proxy/v1",
            reasoning_effort=effort,
            max_tokens=8192,
        )
        ops = yaml.safe_load(patch)
        config = next(row["config"] for row in ops if row.get("id") == "llm-pi-ai")
        provider = config["providers"]["proxy"]
        model = {"id": "custom-model", "reasoningEfforts": {native: effort}}
        if window is not None:
            model["contextWindow"] = window
        assert provider["models"] == [model]
        assert provider["reasoning"] == native
        assert provider["defaultMaxTokens"] == 8192

    def test_http_servers_become_streamable_http_entries(self) -> None:
        headers = {
            "X-Session-Id": "sess",
            "X-Session-Token": "tok",
            "true": "bool",
            "123": "integer",
            "null": "missing",
            "#test": "comment",
        }
        patch = build_headless_patch(
            {
                "kathara_base_mcp_server": {
                    "transport": "http",
                    "url": "http://gw:9000/mcp/kathara_base_mcp_server/mcp",
                    "headers": headers,
                }
            },
            model="deepseek-v4-flash",
            base_url="http://127.0.0.1:9",
        )
        ops = yaml.safe_load(patch)
        inserted = next(op["insert"] for op in ops if "insert" in op)
        assert len(inserted) == 1
        row = inserted[0]
        assert row["id"] == "mcp-kathara_base"
        assert row["name"] == "@deepseek-ai/dsh-mcp-client"
        assert row["config"]["serverName"] == "kathara_base"
        assert len(row["config"]["serverName"]) <= 32
        assert row["config"]["transport"] == "streamable-http"
        assert row["config"]["url"] == "http://gw:9000/mcp/kathara_base_mcp_server/mcp"
        assert row["config"]["headers"] == headers
        assert row["config"]["toolCallTimeoutMs"] == MCP_TOOL_TIMEOUT_MS
        assert row["config"]["failOnStartupError"] is True

    def test_server_names_are_unique_after_sanitize(self) -> None:
        used: set[str] = set()
        first = sanitize_mcp_server_name("kathara_base_mcp_server", used)
        second = sanitize_mcp_server_name("kathara_base", used)
        assert first == "kathara_base"
        assert second != first
        assert len(second) <= 32

    def test_points_llm_plugins_at_proxy_not_public_api(self) -> None:
        patch = build_headless_patch(
            {},
            model="deepseek-v4-flash",
            base_url="http://127.0.0.1:18080/v1",
            reasoning_effort="medium",
        )
        assert "api.deepseek.com" not in patch
        ops = yaml.safe_load(patch)
        by_id = {op["id"]: op for op in ops if "id" in op}
        assert "baseURL" not in by_id["llm-deepseek"]["config"]
        assert by_id["llm-deepseek"]["config"]["apiKeyEnv"] == "DEEPSEEK_API_KEY"
        proxy = by_id["llm-pi-ai"]["config"]["providers"]["proxy"]
        assert proxy["api"] == "openai-completions"
        assert proxy["baseURL"] == "http://127.0.0.1:18080/v1"
        assert proxy["apiKeyEnv"] == "DEEPSEEK_API_KEY"
        assert proxy["models"] == [
            {"id": "deepseek-v4-flash", "reasoningEfforts": {"high": "high"}}
        ]
        assert by_id["agent-default-model"]["config"]["provider"] == "proxy"
        assert by_id["agent-default-model"]["config"]["model"] == "deepseek-v4-flash"
        assert by_id["agent-default-model"]["config"]["reasoningEffort"] == "high"

    @pytest.mark.parametrize("effort", [None, "none"], ids=["unset", "none"])
    def test_omits_reasoning_when_unset_or_none(self, effort) -> None:
        patch = build_headless_patch({}, model="m", reasoning_effort=effort)
        ops = yaml.safe_load(patch)
        by_id = {op["id"]: op for op in ops if "id" in op}
        assert "reasoningEffort" not in by_id["llm-deepseek"]["config"]
        assert "reasoningEffort" not in by_id["agent-default-model"]["config"]


class DshEnvTest:
    """Credential aliases and constructor validation."""

    def test_aliases_openai_credentials_for_dsh(self, tmp_path) -> None:
        with unittest.mock.patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "proxy-token",
                "OPENAI_BASE_URL": "http://127.0.0.1:9",
            },
            clear=True,
        ):
            env = dsh_env(dsh_home=tmp_path / "home", session_dir=tmp_path)
        assert env["DEEPSEEK_API_KEY"] == "proxy-token"
        assert env["DEEPSEEK_BASE_URL"] == "http://127.0.0.1:9"
        assert env["DSH_HOME"] == str(tmp_path / "home")
        assert env["DSH_PERMISSION_MODE"] == "danger-full-access"
        assert env["DSH_TELEMETRY_DISABLED"] == "1"
        assert str(tmp_path / ".npm-prefix" / "bin") in env["PATH"].split(os.pathsep)

    @pytest.mark.parametrize("model", [None, "  "])
    def test_rejects_missing_model(self, tmp_path, model) -> None:
        with pytest.raises(ValueError, match="DeepSeek Harness model"):
            DshWorker(
                "session", tmp_path, DIAGNOSIS, model=model, llm_provider="custom"
            )

    def test_maps_reasoning_effort(self) -> None:
        assert map_dsh_effort(None) is None
        assert map_dsh_effort("none") is None
        assert map_dsh_effort("low") == "low"
        assert map_dsh_effort("medium") == "high"
        assert map_dsh_effort("xhigh") == "max"
        assert map_dsh_effort("max") == "max"
        with pytest.raises(ValueError):
            map_dsh_effort("turbo")


def test_dsh_mcp_config(tmp_path, phase_server):
    phase, server = phase_server
    worker = DshWorker(
        "sess", tmp_path, phase, "deepseek-v4-flash", llm_provider="deepseek"
    )
    worker._setup_workspace()
    worker._write_profile_patch()
    ops = yaml.safe_load(worker._patch_path.read_text())
    inserted = next(op["insert"] for op in ops if "insert" in op)
    [entry] = inserted
    name = server.removesuffix("_mcp_server")
    assert entry["config"]["serverName"] == name
    assert entry["id"] == f"mcp-{name}"


def test_dsh_installs_codex_skill_layout(tmp_path, agent_task):
    agent_task(enable_skills=True)
    _diagnosis_worker(tmp_path, "sess")._setup_workspace()
    workspace = tmp_path / "dsh_workspace"
    assert (workspace / ".agents" / "skills").is_dir()
    assert (workspace / "AGENTS.md").is_file()


def _diagnosis_worker(tmp_path, session_id: str, **options) -> DshWorker:
    return DshWorker(
        session_id=session_id,
        session_dir=str(tmp_path),
        phase=DIAGNOSIS,
        llm_provider="deepseek",
        model="deepseek-v4-flash",
        stream_output=False,
        **options,
    )


class DshStepBudgetTest:
    """cli.dsh counts model responses like the other agents' max_steps."""

    @pytest.mark.parametrize("turns", [False, True], ids=["steps-only", "with-turns"])
    def test_only_step_start_spends_the_budget(self, tmp_path, turns):
        worker = _diagnosis_worker(tmp_path, "sess-limit", max_steps=1)
        if turns:
            worker._log_dsh_event({"type": "status", "phase": "turn_start"})
        worker._log_dsh_event({"type": "status", "phase": "step_start"})
        worker._log_dsh_event({"type": "text", "text": "partial"})
        worker._log_dsh_event({"type": "status", "phase": "step_end"})
        if turns:
            worker._log_dsh_event({"type": "status", "phase": "turn_end"})
            worker._log_dsh_event({"type": "status", "phase": "turn_start", "turn": 2})
        with pytest.raises(MaxStepsReached):
            worker._log_dsh_event(
                {"type": "status", "phase": "step_start", "turn": 2, "step": 1}
            )
        start, end = read_messages(tmp_path)
        assert start["event"] == "llm_start"
        assert end["event"] == "llm_end" and end["text"] == "partial"

    def test_one_llm_end_per_step(self, tmp_path) -> None:
        worker = _diagnosis_worker(tmp_path, "sess-steps", max_steps=5)
        worker._log_dsh_event(
            {"type": "status", "phase": "step_start", "turn": 1, "step": 1}
        )
        worker._log_dsh_event(
            {
                "type": "tool_call",
                "callId": "c1",
                "tool": "show_bgp_summary",
                "input": {"device": "r1"},
            }
        )
        worker._log_dsh_event(
            {
                "type": "tool_result",
                "callId": "c1",
                "tool": "show_bgp_summary",
                "status": "ok",
                "result": "neighbor down",
            }
        )
        worker._log_dsh_event(
            {"type": "status", "phase": "step_end", "turn": 1, "step": 1}
        )
        worker._log_dsh_event(
            {"type": "status", "phase": "step_start", "turn": 1, "step": 2}
        )
        worker._log_dsh_event({"type": "text", "text": "BGP is down."})
        worker._log_dsh_event(
            {"type": "status", "phase": "turn_end", "usage": {"input_tokens": 9}}
        )
        rows = read_messages(tmp_path)
        assert [r["event"] for r in rows] == [
            "llm_start",
            "tool_start",
            "tool_end",
            "llm_end",
            "llm_start",
            "llm_end",
        ]
        assert rows[1]["tool"]["name"] == "show_bgp_summary"
        assert rows[1]["tool_call_id"] == rows[2]["tool_call_id"] == "c1"
        assert rows[1]["input"] == rows[2]["input"]
        assert rows[2]["output"] == "neighbor down"
        assert rows[-1]["text"] == "BGP is down."
        assert rows[-1]["usage_metadata"]["input_tokens"] == 9
