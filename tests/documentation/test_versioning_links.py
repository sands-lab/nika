"""Check that guides explain the published engines' tool-call limit restriction."""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "guide", ["agents/agent-reference.md", "operations/configuration.md"]
)
def test_phase_limits_explain_published_engine_restriction(guide):
    text = (REPO_ROOT / "docs" / guide).read_text(encoding="utf-8")
    assert any(
        all(
            term in line.lower()
            for term in (
                "agent.tool_call_limits",
                "0.1.0",
                "0.2.0",
                "all agents",
                "empty",
            )
        )
        for line in text.splitlines()
    )
