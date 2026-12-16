"""Parametrized host-side agent pipeline contract (BYO agents).

Includes background traffic before the live agent so diagnosis runs under load.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from nika.cli.main import app
from nika.run_config.loader import set_run_config
from nika.run_config.schema import RunConfig
from tests.agent._assertions import assert_phase_messages
from tests.support.integration_base import PipelineMixin
from tests.support.integration_pipeline import (
    ClabCommonPipelineSteps,
    CommonPipelineSteps,
    deepseek_api_key_available,
    load_test_env,
)

load_test_env()
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.live,
    pytest.mark.usefixtures("docker_daemon"),
    pytest.mark.skipif(
        not deepseek_api_key_available(),
        reason="DEEPSEEK_API_KEY required for BYO agent live e2e",
    ),
]

DEEPSEEK_FLASH = "deepseek-v4-flash"
BYO_MAX_STEPS = 20
_TRAFFIC_ARGS = [
    "traffic",
    "run",
    "od",
    "--mesh-mbps",
    "1",
    "--interval",
    "3",
    "--background",
]


class _ByoAgentPipeline(PipelineMixin):
    agent_type: str

    def test_agent_under_background_traffic(self) -> None:
        set_run_config(
            RunConfig.model_validate(
                {
                    "agent": {
                        "type": self.agent_type,
                        "provider": "deepseek",
                        "model": DEEPSEEK_FLASH,
                        "max_steps": BYO_MAX_STEPS,
                        "base_url": None,
                    }
                }
            )
        )

        self._step_start_env()
        self._step_inject_failure()
        assert self.session_id is not None
        result = CliRunner().invoke(
            app, _TRAFFIC_ARGS, env={"NIKA_SESSION_ID": self.session_id}
        )
        assert result.exit_code == 0, result.output

        self._run_agent(agent_type=self.agent_type)
        row = self._session_row()
        assert row.get("agent_type") == self.agent_type
        assert row.get("model") == DEEPSEEK_FLASH

        assert_phase_messages(
            self._load_jsonl("messages.jsonl"),
            require_submission_tools=False,
        )
        self._step_close_and_verify(self.agent_type)


class LanggraphKatharaPipelineTest(CommonPipelineSteps, _ByoAgentPipeline):
    agent_type = "byo.langgraph"


class McpAgentKatharaPipelineTest(CommonPipelineSteps, _ByoAgentPipeline):
    agent_type = "byo.mcp_agent"


class AutogenKatharaPipelineTest(CommonPipelineSteps, _ByoAgentPipeline):
    agent_type = "byo.autogen"


@pytest.mark.usefixtures("require_containerlab")
class McpAgentClabPipelineTest(ClabCommonPipelineSteps, _ByoAgentPipeline):
    agent_type = "byo.mcp_agent"
