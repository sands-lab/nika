"""Agent E2E for multi-fault PMTUD black hole (cli.claude + DeepSeek)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nika.workflows.benchmark.inject_resolve import resolve_multi_inject_params
from nika.workflows.eval.session import run_eval_metrics
from tests.agent._assertions import assert_phase_messages, assert_submission_fields
from tests.support.integration_base import PipelineMixin
from tests.support.integration_pipeline import (
    claude_cli_available,
    deepseek_api_key_available,
    load_test_env,
)

pytestmark = pytest.mark.e2e

load_test_env()

SCENARIO = "dc_clos"
FAILURES = ["mtu_mismatch", "icmp_frag_needed_filter_misconfiguration"]
AGENT_MAX_STEPS = 40


def _assert_multi_root_causes_submitted(
    session_dir: Path, expected_fault_types: set[str]
) -> None:
    assert_submission_fields(session_dir)
    submission = json.loads((session_dir / "submission.json").read_text())
    causes = submission.get("root_causes") or []
    assert causes, "submission root_causes empty"
    submitted_types = {item.get("fault_type") for item in causes}
    assert expected_fault_types.issubset(submitted_types), (
        f"expected fault types {sorted(expected_fault_types)}; "
        f"got {json.dumps(causes, ensure_ascii=False)}"
    )


class _MultiFaultPipeline(PipelineMixin):
    failures: list[str]
    agent_type: str
    model: str
    llm_provider: str | None = None
    max_steps = 20

    def test_multi_fault_diagnosis(self) -> None:
        self.session_id = self._start_env(SCENARIO, ["-s", "s"])
        self._assert_session_ready(self.session_id, SCENARIO)
        params = resolve_multi_inject_params(self.failures, SCENARIO, "s", seed=42)
        self._inject_multi_failure(self.failures, params)
        self._assert_failure_injected(self.failures)
        self.session_dir = Path(self._session_row()["session_dir"])

        self._run_agent(
            agent_type=self.agent_type,
            llm_provider=self.llm_provider,
            model=self.model,
            max_steps=self.max_steps,
        )
        if self.llm_provider:
            assert self._session_row().get("agent_type") == self.agent_type
            assert_phase_messages(
                self._load_jsonl("messages.jsonl"), require_submission_tools=True
            )
        _assert_multi_root_causes_submitted(self.session_dir, set(self.failures))
        self._close_pipeline()
        run_eval_metrics(session_id=self.session_id)
        metrics = self._load_json("eval_metrics.json")
        assert metrics.get("detection_score", 0) >= 1.0
        assert metrics.get("rca_recall", 0) >= 1.0
        if self.llm_provider:
            assert metrics.get("tool_calls", 0) >= 1


@pytest.mark.live
@pytest.mark.sandbox
@pytest.mark.usefixtures("docker_daemon")
@pytest.mark.skipif(
    not (deepseek_api_key_available() and claude_cli_available()),
    reason="DEEPSEEK_API_KEY and Claude CLI required for multi-fault agent e2e",
)
class TestMultiFaultPmtudAgentDeepseek(_MultiFaultPipeline):
    failures = FAILURES
    max_steps = AGENT_MAX_STEPS
    agent_type = "cli.claude"
    llm_provider = "deepseek"
    model = "deepseek-chat"


@pytest.mark.usefixtures("docker_daemon")
class TestMultiFaultStackedLinkHostMockAgent(_MultiFaultPipeline):
    """Mock agent regression for link_down + host_missing_ip."""

    agent_type = "mock"
    model = "mock-v1"
    failures = ["link_down", "host_missing_ip"]
