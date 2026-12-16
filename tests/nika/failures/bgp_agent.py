"""Run a live BGP diagnosis as one test, including cleanup and scoring."""

import json
import time
from collections.abc import Callable
from pathlib import Path

from agent.protocols import DIAGNOSIS
from nika.workflows.eval.session import run_eval_metrics
from tests.agent._assertions import (
    _extract_tool_names,
    assert_phase_messages,
    assert_submission_fields,
)
from tests.support.integration_base import IntegrationTestCase


class BgpAgentCase(IntegrationTestCase):
    def diagnose(
        self,
        scenario: str,
        env_args: list[str],
        *,
        settle: int,
        failure: str,
        params: dict[str, str],
        nodes: set[str],
        check_tools: Callable[[list[dict], set[str]], None],
    ) -> dict:
        sid = self._start_env(scenario, env_args)
        try:
            self._assert_session_ready(sid, scenario)
            time.sleep(settle)
            self._inject_failure(failure, params, session_id=sid)
            self._assert_failure_injected(failure, session_id=sid)
            directory = Path(self._session_row(sid)["session_dir"])
            self._run_agent(
                agent_type="byo.mcp_agent",
                llm_provider="deepseek",
                model="deepseek-chat",
                max_steps=40,
                session_id=sid,
            )
            assert self._session_row(sid).get("agent_type") == "byo.mcp_agent"

            with (directory / "messages.jsonl").open(encoding="utf-8") as trace:
                messages = [json.loads(line) for line in trace if line.strip()]
            assert_phase_messages(messages, require_submission_tools=True)
            tools = {
                name
                for entry in messages
                if entry["phase"] == DIAGNOSIS
                for name in _extract_tool_names(entry)
                if name
            }
            assert tools, "diagnosis phase must call MCP tools"
            check_tools(messages, tools)

            assert_submission_fields(directory)
            causes = json.loads((directory / "submission.json").read_text())[
                "root_causes"
            ]
            assert causes, "submission root_causes empty"
            matches = {
                item.get("resource_id") or item["resource"]["id"]
                for item in causes
                if item["fault_type"] == failure
            }
            assert matches, f"expected fault_type {failure}, got {causes}"
            assert matches & {f"node/{node}" for node in nodes}, (nodes, causes)
        finally:
            self._close_session(sid)

        run_eval_metrics(session_id=sid)
        metrics = json.loads((directory / "eval_metrics.json").read_text())
        assert metrics.get("detection_score", 0) >= 1.0
        assert metrics.get("tool_calls", 0) >= 1
        return metrics
