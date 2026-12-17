from __future__ import annotations

import asyncio
import json

import pytest

from agent.cli.opencode.opencode_worker import (
    OpenCodeWorker,
    build_mcp_section,
    build_opencode_config,
    build_provider_section,
    map_opencode_variant,
    opencode_model_ref,
)
from agent.cli.worker_common import MaxStepsReached
from agent.protocols import DIAGNOSIS
from tests.agent._assertions import read_messages

pytestmark = pytest.mark.unit


def test_remote_servers_keep_separate_urls_and_headers():
    headers = {"X-Session-Id": "sess", "X-Session-Token": "tok"}
    url = "http://gw:9000/mcp/kathara_base_mcp_server/mcp"
    mcp = build_mcp_section(
        {
            "kathara_base_mcp_server": {
                "transport": "http",
                "url": url,
                "headers": headers,
            },
            "task_mcp_server": {"transport": "http", "url": "http://gw/task"},
        }
    )
    assert set(mcp) == {"kathara_base_mcp_server", "task_mcp_server"}
    assert all(s["type"] == "remote" and s["enabled"] is True for s in mcp.values())
    assert mcp["kathara_base_mcp_server"]["url"] == url
    assert mcp["kathara_base_mcp_server"]["headers"] == headers
    assert mcp["task_mcp_server"]["url"] == "http://gw/task"
    assert "headers" not in mcp["task_mcp_server"]


class OpenCodeProviderConfigTest:
    """Custom ``endpoint`` provider routing through sandbox model variables."""

    @pytest.fixture(autouse=True)
    def _clear_provider_env(self, monkeypatch) -> None:
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)

    @pytest.mark.parametrize("provider", ["openai", "deepseek", "custom"])
    def test_openai_compatible_providers_use_openai_sdk(
        self, monkeypatch, provider: str
    ) -> None:
        monkeypatch.setenv("OPENAI_BASE_URL", "http://proxy/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "placeholder")
        section = build_provider_section(
            llm_provider=provider, model="deepseek-v4-flash"
        )
        endpoint = section["endpoint"]
        assert endpoint["npm"] == "@ai-sdk/openai-compatible"
        assert endpoint["name"] == "endpoint"
        assert endpoint["options"]["baseURL"] == "http://proxy/v1"
        assert endpoint["options"]["apiKey"] == "placeholder"
        assert "deepseek-v4-flash" in endpoint["models"]

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://proxy", "http://proxy/v1"),
            ("http://proxy/anthropic/v1", "http://proxy/anthropic/v1"),
        ],
    )
    def test_anthropic_uses_anthropic_sdk(self, monkeypatch, url, expected):
        monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
        endpoint = build_provider_section(
            llm_provider="anthropic", model="claude-sonnet"
        )["endpoint"]
        assert endpoint["npm"] == "@ai-sdk/anthropic"
        assert endpoint["options"]["baseURL"] == expected
        assert endpoint["options"]["apiKey"] == "placeholder"

    def test_max_tokens_sets_context_and_output_limits(self, monkeypatch) -> None:
        monkeypatch.setenv("OPENAI_BASE_URL", "http://proxy/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "placeholder")
        section = build_provider_section(
            llm_provider="custom", model="Qwen3.6-35B-A3B-FP8", max_tokens=32768
        )
        limit = section["endpoint"]["models"]["Qwen3.6-35B-A3B-FP8"]["limit"]
        assert limit["context"] == 128000
        assert limit["output"] == 32768

    def test_model_ref_is_endpoint_prefixed(self) -> None:
        assert opencode_model_ref("deepseek-v4-flash") == "endpoint/deepseek-v4-flash"
        assert opencode_model_ref("endpoint/m1") == "endpoint/m1"

    def test_custom_model_uses_served_context_and_high_variant(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv("OPENAI_BASE_URL", "http://proxy/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "placeholder")
        monkeypatch.setattr(
            "agent.cli.opencode.opencode_worker.model_context_window",
            lambda *args: 1_000_000,
        )
        config = build_opencode_config(
            {},
            llm_provider="custom",
            model="custom-model",
            max_tokens=8192,
            reasoning_effort="high",
        )
        model = config["provider"]["endpoint"]["models"]["custom-model"]
        assert model["limit"] == {"context": 1_000_000, "output": 8192}
        assert model["reasoning"] is True
        assert model["variants"]["high"] == {"reasoningEffort": "high"}

    def test_maps_reasoning_effort_to_variant(self) -> None:
        assert map_opencode_variant(None) is None
        assert map_opencode_variant("none") is None
        assert map_opencode_variant("medium") == "medium"
        assert map_opencode_variant("xhigh") == "max"
        assert map_opencode_variant("max") == "max"
        with pytest.raises(ValueError):
            map_opencode_variant("turbo")

    def test_config_disables_autoupdate_and_allows_permissions(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv("OPENAI_BASE_URL", "http://proxy/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "k")
        config = build_opencode_config(
            {},
            llm_provider="openai",
            model="m1",
        )
        assert config["autoupdate"] is False
        assert config["model"] == "endpoint/m1"
        assert config["permission"] == {"*": "allow"}
        assert "endpoint" in config["provider"]


def test_opencode_mcp_config(tmp_path, phase_server):
    phase, server = phase_server
    worker = OpenCodeWorker(
        "sess", tmp_path, phase, "test-model", llm_provider="openai"
    )
    worker._setup_workspace()
    mcp = json.loads(worker._config_path.read_text())["mcp"]
    assert set(mcp) == {server}
    assert mcp[server]["type"] == "remote"
    assert mcp[server]["enabled"] is True
    assert mcp[server]["url"] and mcp[server]["headers"]
    assert mcp[server]["timeout"] == 120_000


def test_opencode_installs_skills(tmp_path, agent_task):
    agent_task(enable_skills=True)
    _diagnosis_worker(tmp_path, "sess")._setup_workspace()
    workspace = tmp_path / "opencode_workspace"
    assert (workspace / ".opencode" / "skills").is_dir()
    assert not (workspace / "AGENTS.md").exists()


def _diagnosis_worker(tmp_path, session_id: str, **options) -> OpenCodeWorker:
    return OpenCodeWorker(
        session_id=session_id,
        session_dir=str(tmp_path),
        phase=DIAGNOSIS,
        llm_provider="openai",
        model="m1",
        stream_output=False,
        **options,
    )


class OpenCodeStepBudgetTest:
    """cli.opencode counts ``step_start`` events as max_steps model responses."""

    @staticmethod
    def _step_start(message_id: str = "msg_1") -> dict:
        return {
            "type": "step_start",
            "part": {"type": "step-start", "messageID": message_id},
        }

    def test_one_llm_end_per_step_with_usage(self, tmp_path) -> None:
        worker = _diagnosis_worker(tmp_path, "sess-steps", max_steps=5)
        for event in (
            self._step_start("msg_a"),
            {"type": "text", "part": {"type": "text", "text": "checking bgp"}},
            {
                "type": "step_finish",
                "part": {
                    "type": "step-finish",
                    "reason": "stop",
                    "tokens": {"input": 10, "output": 4, "reasoning": 0},
                },
            },
        ):
            worker._handle_stdout_line(json.dumps(event))
        rows = read_messages(tmp_path)
        events = [r["event"] for r in rows]
        assert events == ["llm_start", "llm_end"]
        assert rows[1]["text"] == "checking bgp"
        assert rows[1]["usage_metadata"]["input_tokens"] == 10
        assert rows[1]["usage_metadata"]["output_tokens"] == 4

    def test_response_past_max_steps_stops_opencode(self, tmp_path) -> None:
        worker = _diagnosis_worker(tmp_path, "sess-limit", max_steps=1)
        worker._handle_stdout_line(json.dumps(self._step_start()))
        worker._handle_stdout_line(json.dumps({"type": "text", "part": {"text": "hi"}}))
        worker._handle_stdout_line(json.dumps({"type": "tool_use"}))
        with pytest.raises(MaxStepsReached):
            worker._handle_stdout_line(json.dumps(self._step_start("msg_b")))

    @pytest.mark.parametrize(
        ("statuses", "steps"),
        [
            pytest.param(["completed"], 1, id="completed-only"),
            pytest.param(["running", "completed"], 1, id="running-first"),
            pytest.param(
                ["running", "completed", "completed"], 1, id="replayed-completion"
            ),
            pytest.param(["running", "completed", "completed"], 2, id="reused-call-id"),
        ],
    )
    def test_tool_use_emits_one_pair_of_events(self, tmp_path, statuses, steps):
        worker = _diagnosis_worker(tmp_path, "sess-tools")
        call_id = "call_0" if steps > 1 else "call_1"
        outputs = ["neighbor down", "neighbor up"][:steps]
        for i, output in enumerate(outputs, 1):
            part = {"type": "tool", "tool": "show_bgp_summary", "callID": call_id}
            if steps > 1:
                part.update(messageID=f"msg_{i}", id=f"part_{i}")
                worker._handle_stdout_line(
                    json.dumps(self._step_start(part["messageID"]))
                )
            for status in statuses:
                state = {"status": status, "input": {"device": f"router{i}"}}
                if status == "completed":
                    state["output"] = output
                worker._handle_stdout_line(
                    json.dumps({"type": "tool_use", "part": {**part, "state": state}})
                )
        rows = read_messages(tmp_path)
        if steps > 1:
            rows = [row for row in rows if row["event"] not in {"llm_start", "llm_end"}]
        assert [r["event"] for r in rows] == ["tool_start", "tool_end"] * steps
        assert all(r["tool"]["name"] == "show_bgp_summary" for r in rows)
        assert all(r["tool_call_id"] == call_id for r in rows)
        for i, (start, end) in enumerate(zip(rows[::2], rows[1::2], strict=True), 1):
            assert (
                json.loads(start["input"])
                == json.loads(end["input"])
                == {"device": f"router{i}"}
            )
            assert end["output"] == outputs[i - 1]

    @pytest.mark.parametrize(
        "report", ["BGP is down.", ""], ids=["recovery", "failure"]
    )
    def test_stream_error_recovers_only_captured_text(
        self, tmp_path, agent_task, monkeypatch, report
    ):
        agent_task()
        worker = _diagnosis_worker(tmp_path, "sess")
        error = "No healthy backend"

        async def run_cli(cmd, *, env, cwd, handle_line):
            if report:
                handle_line(json.dumps(self._step_start("msg_a")))
                handle_line(
                    json.dumps(
                        {"type": "text", "part": {"type": "text", "text": report}}
                    )
                )
            handle_line(json.dumps({"type": "error", "error": {"message": error}}))
            return 1, error

        monkeypatch.setattr("agent.cli.opencode.opencode_worker.run_cli", run_cli)
        monkeypatch.setattr("shutil.which", lambda cmd, **kwargs: cmd)
        result = asyncio.run(worker.run("Check BGP"))
        events = [row["event"] for row in read_messages(tmp_path)]
        if report:
            assert result == report
            assert events[-2:] == ["llm_end", "subprocess_nonzero_recovered"]
            assert "subprocess_error" not in events
        else:
            assert result == f"ERROR: diagnosis phase {error}"
            assert events[-1] == "subprocess_error"
