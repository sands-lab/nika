from __future__ import annotations

import json
import os
from pathlib import Path
from typing import ClassVar

from nika.utils.session_store import SessionStore

DEFAULT_SCENARIO = "simple_bgp"
DEFAULT_FAILURE = "link_down"
DEFAULT_INJECT_PARAMS = {"host_name": "pc1", "intf_name": "eth0"}
CLAB_SCENARIO = "min3clos"
CLAB_INJECT_PARAMS = {"host_name": "leaf1", "intf_name": "e1-1"}


def load_test_env() -> None:
    """Load ``.env`` from the repository root (idempotent)."""
    from dotenv import load_dotenv

    repo_root = Path(__file__).resolve().parents[2]
    load_dotenv(repo_root / ".env")


def live_anthropic_test_config() -> tuple[str, str]:
    """Select one provider/model pair for Claude CLI, SDK, and SADE E2E."""
    provider = (
        os.environ.get("NIKA_TEST_ANTHROPIC_PROVIDER", "deepseek").strip().lower()
    )
    if provider not in {"deepseek", "anthropic", "custom"}:
        raise ValueError(
            "NIKA_TEST_ANTHROPIC_PROVIDER must be deepseek, anthropic, or custom"
        )
    model = os.environ.get("NIKA_TEST_ANTHROPIC_MODEL", "").strip()
    if not model:
        if provider != "deepseek":
            raise ValueError(
                "Set NIKA_TEST_ANTHROPIC_MODEL to a model available to your account"
            )
        model = "deepseek-v4-flash"
    return provider, model


def live_custom_base_url() -> str:
    """Endpoint (``agent.base_url``) of the ``custom`` test provider."""
    return os.environ.get("NIKA_TEST_CUSTOM_BASE_URL", "").strip()


def live_codex_test_model() -> str:
    """Keep Codex E2E on OpenAI, with an account-specific model override."""
    return os.environ.get("NIKA_TEST_CODEX_MODEL", "").strip() or "gpt-5-mini"


def live_openai_test_config() -> tuple[str, str]:
    """Provider/model pair for OpenAI-family E2E (Codex and BYO agents).

    ``NIKA_TEST_OPENAI_PROVIDER`` selects ``openai`` (default), ``deepseek``,
    or ``custom`` (``NIKA_TEST_CUSTOM_BASE_URL``); the model is
    ``NIKA_TEST_CODEX_MODEL``.
    """
    provider = os.environ.get("NIKA_TEST_OPENAI_PROVIDER", "openai").strip().lower()
    if provider not in {"openai", "deepseek", "custom"}:
        raise ValueError(
            "NIKA_TEST_OPENAI_PROVIDER must be openai, deepseek, or custom"
        )
    return provider, live_codex_test_model()


def openai_api_key_available() -> bool:
    return bool(os.environ.get("OPENAI_API_KEY"))


def codex_cli_available() -> bool:
    """Codex-family agents: an OpenAI key or NIKA's Codex login on the host."""
    from nika.agents.sandbox.subscription import CodexLogin

    return openai_api_key_available() or CodexLogin.load() is not None


def claude_cli_available() -> bool:
    """Claude-family agents: an Anthropic-compatible key or a Claude token."""
    return any(
        os.environ.get(key, "").strip()
        for key in (
            "ANTHROPIC_API_KEY",
            "DEEPSEEK_API_KEY",
            "CLAUDE_CODE_OAUTH_TOKEN",
        )
    )


def deepseek_api_key_available() -> bool:
    return bool(os.environ.get("DEEPSEEK_API_KEY", "").strip())


def anthropic_api_key_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def tool_text_list(result: object) -> list[str]:
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            return [result]
    if not isinstance(result, list):
        return [str(result)]
    return [
        str(item["text"]) if isinstance(item, dict) and "text" in item else str(item)
        for item in result
    ]


class CommonPipelineSteps:
    """Start a lab, inject a fault and verify the agent run after closure."""

    PIPELINE_SCENARIO: ClassVar[str] = DEFAULT_SCENARIO
    PIPELINE_FAILURE: ClassVar[str] = DEFAULT_FAILURE
    PIPELINE_INJECT_PARAMS: ClassVar[dict[str, str]] = DEFAULT_INJECT_PARAMS

    def _step_start_env(self) -> None:
        self.session_id = self._start_env(self.PIPELINE_SCENARIO)
        self._assert_session_ready(self.session_id, self.PIPELINE_SCENARIO)

    def _step_inject_failure(self) -> None:
        assert self.session_id is not None
        self._inject_failure(self.PIPELINE_FAILURE, self.PIPELINE_INJECT_PARAMS)
        row = SessionStore().get_session(self.session_id)

        assert self.PIPELINE_FAILURE in row.get("problem_names", [])

        assert "task_description" in row
        self.session_dir = Path(row["session_dir"])
        gt = self._load_json("ground_truth.json")

        assert gt["is_anomaly"]

        fault_types = {item.get("fault_type") for item in gt.get("root_causes") or []}
        assert self.PIPELINE_FAILURE in fault_types

    def _step_close_and_verify(self, expected_agent_type: str) -> None:
        assert self.session_id is not None
        self._close_pipeline()
        run = self._load_json("run.json")

        assert run["status"] == "finished"

        assert run["agent_type"] == expected_agent_type


class ClabCommonPipelineSteps(CommonPipelineSteps):
    PIPELINE_SCENARIO = CLAB_SCENARIO
    PIPELINE_FAILURE = DEFAULT_FAILURE
    PIPELINE_INJECT_PARAMS = CLAB_INJECT_PARAMS
