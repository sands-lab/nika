"""Unit tests for parent-side sbx cleanup after hard-killed workers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from nika.agents.sandbox.backend import cleanup_sandbox_for_session
from nika.agents.sandbox.sbx.policy import sanitize_sandbox_name
from nika.agents.sandbox.workspace import SandboxWorkspace, opaque_agent_workspace_dir

pytestmark = pytest.mark.unit


@pytest.fixture
def sbx_rm(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "nika.agents.sandbox.workspace.agent_workspaces_root",
        lambda: tmp_path / "workspaces",
    )
    with (
        patch("nika.agents.sandbox.sbx.client.sbx_available", return_value=True),
        patch("nika.agents.sandbox.sbx.client.run_sbx_optional") as rm,
    ):
        yield rm


def test_cleanup_sbx_for_session_targets_only_own_sandbox(
    tmp_path: Path, sbx_rm
) -> None:
    agent_sid = "20260926-120000-a-abcdef"
    sbx_rm.return_value = SimpleNamespace(
        returncode=0, stdout="Sandbox removed\n", stderr=""
    )
    workspace = opaque_agent_workspace_dir(agent_sid)
    workspace.mkdir(parents=True)
    (workspace / "messages.jsonl").write_text("x\n", encoding="utf-8")
    # Sibling workspace from another concurrent trial must stay.
    other_sid = "20260926-120000-a-ffffff"
    other = opaque_agent_workspace_dir(other_sid)
    other.mkdir(parents=True)
    (other / "keep").write_text("1", encoding="utf-8")

    meta = {
        "session_id": "simple_bgp__link_down__t01",
        "agent_session_id": agent_sid,
        "session_dir": str(tmp_path),
        "sandbox_backend": "sbx",
    }
    claimed = SandboxWorkspace(tmp_path, workspace)
    identity = claimed.claim()
    claimed.close()
    assert identity
    for token in (None, [1, 2], identity + "0"):
        assert (
            cleanup_sandbox_for_session(dict(meta, sandbox_workspace_id=token)) is None
        )
    assert workspace.is_dir()
    sbx_rm.assert_not_called()
    result = cleanup_sandbox_for_session(dict(meta, sandbox_workspace_id=identity))

    assert result is not None
    assert result.sandbox_name == sanitize_sandbox_name(agent_sid)
    assert result.removed_sandbox is True
    assert result.removed_workspace is True
    sbx_rm.assert_called_once_with(["rm", "--force", sanitize_sandbox_name(agent_sid)])
    assert not workspace.exists()
    assert other.is_dir()
    assert (other / "keep").read_text() == "1"


def test_cleanup_sbx_for_session_skips_when_already_gone(sbx_rm) -> None:
    agent_sid = "20260926-120000-a-dead01"
    sbx_rm.return_value = SimpleNamespace(
        returncode=0, stdout="", stderr="sandbox not found"
    )
    result = cleanup_sandbox_for_session(
        {"agent_session_id": agent_sid, "sandbox_backend": "sbx"}
    )
    assert result is not None
    assert result.did_work is False
    sbx_rm.assert_called_once_with(["rm", "--force", sanitize_sandbox_name(agent_sid)])
