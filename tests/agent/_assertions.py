from __future__ import annotations

import json
from pathlib import Path

from agent.protocols import DIAGNOSIS, SUBMISSION


def read_messages(workspace: Path) -> list[dict]:
    with (workspace / "messages.jsonl").open(encoding="utf-8") as trace:
        return [json.loads(line) for line in trace]


def assert_phase_messages(
    messages: list[dict],
    *,
    require_diagnosis_tools: bool = True,
    require_submission_tools: bool = True,
) -> None:
    phases = {e["phase"] for e in messages}
    assert DIAGNOSIS in phases
    if require_submission_tools:
        assert SUBMISSION in phases

    if require_diagnosis_tools:
        diag_tools = [
            name
            for e in messages
            if e["phase"] == DIAGNOSIS
            for name in _extract_tool_names(e)
        ]
        assert diag_tools, "diagnosis phase must call at least one MCP tool"

    if require_submission_tools:
        sub_tools = [
            name
            for e in messages
            if e["phase"] == SUBMISSION
            for name in _extract_tool_names(e)
        ]
        assert any("submit" in name for name in sub_tools), sub_tools


def assert_submission_fields(session_dir: Path) -> None:
    submission = json.loads((session_dir / "submission.json").read_text())
    assert "is_anomaly" in submission
    assert isinstance(submission.get("root_causes"), list)
    for item in submission["root_causes"]:
        assert item.get("resource_id") or (item.get("resource") or {}).get("id")
        assert item.get("fault_type")


def assert_no_cli_native_mirrors(messages: list[dict]) -> None:
    """OpenCode/dsh mapped stream events must not appear beside tool_*/llm_*."""
    native = {
        "step_start",
        "step_finish",
        "tool_use",
        "text",
        "thinking",
        "status",
        "final",
    }
    found = [e.get("event") for e in messages if e.get("event") in native]
    assert not found, (
        f"found native CLI stream events {found}; workers should emit "
        "canonical llm_start/llm_end/tool_start/tool_end only"
    )


def assert_no_codex_tool_item_mirrors(messages: list[dict]) -> None:
    """Codex tools must be tool_* only — not also item.started/completed rows."""
    has_tool_start = any(e.get("event") == "tool_start" for e in messages)
    if not has_tool_start:
        return
    tool_item_types = {"mcp_tool_call", "command_execution"}
    mirrors = [
        e
        for e in messages
        if e.get("event") in {"item.started", "item.completed"}
        and isinstance((e.get("codex_event") or {}).get("item"), dict)
        and (e.get("codex_event") or {}).get("item", {}).get("type") in tool_item_types
    ]
    assert not mirrors, (
        f"found {len(mirrors)} Codex tool item.* mirrors alongside tool_*; "
        "workers should emit canonical tool_start/tool_end only"
    )


def _is_skill_tool(name: str) -> bool:
    """Claude Code uses ``Skill``; OpenCode and dsh use lowercase ``skill``."""
    return name.lower() == "skill"


def _extract_tool_names(entry: dict) -> list[str]:
    names: list[str] = []
    if entry.get("event") == "tool_start" and "tool" in entry:
        names.append(str(entry["tool"].get("name", "")))

    claude_event = entry.get("claude_event")
    if isinstance(claude_event, dict) and claude_event.get("type") == "assistant":
        message = claude_event.get("message") or {}
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                names.append(str(block.get("name", "")))

    codex_event = entry.get("codex_event")
    if isinstance(codex_event, dict):
        item = codex_event.get("item") or {}
        if item.get("type") == "mcp_tool_call":
            names.append(str(item.get("tool", "")))

    return names


def _message_text(entry: dict) -> str:
    parts: list[str] = []
    if entry.get("event") == "llm_end":
        parts.append(str(entry.get("text", "")))
    if entry.get("event") == "tool_start":
        parts.append(str(entry.get("input", "")))
    claude_event = entry.get("claude_event")
    if isinstance(claude_event, dict):
        parts.append(json.dumps(claude_event, ensure_ascii=False))
    codex_event = entry.get("codex_event")
    if isinstance(codex_event, dict):
        parts.append(json.dumps(codex_event, ensure_ascii=False))
    return "\n".join(parts)


def skill_invoked(
    messages: list[dict], skill_name: str = "skill-loading-check"
) -> bool:
    """Return True if messages show the named skill was invoked."""
    skill_markers = (
        skill_name,
        f"${skill_name}",
        "Launching skill:",
    )
    for entry in messages:
        if entry.get("event") == "tool_start":
            tool = entry.get("tool") or {}
            if _is_skill_tool(str(tool.get("name") or "")) and skill_name in str(
                entry.get("input", "")
            ):
                return True
        claude_event = entry.get("claude_event")
        if isinstance(claude_event, dict) and claude_event.get("type") == "assistant":
            message = claude_event.get("message") or {}
            for block in message.get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                if _is_skill_tool(str(block.get("name") or "")) and skill_name in (
                    json.dumps(block.get("input") or {}, ensure_ascii=False)
                ):
                    return True
        text = _message_text(entry)
        if any(marker in text for marker in skill_markers):
            return True
    return False


def marker_before_first_mcp_tool(
    messages: list[dict],
    marker: str = "SKILL_LOADING_CHECK_ACTIVE",
) -> bool:
    """Return True when marker text appears before the first non-Skill MCP tool call."""
    for entry in messages:
        text = _message_text(entry)
        if marker in text:
            return True
        for tool_name in _extract_tool_names(entry):
            if tool_name and not _is_skill_tool(tool_name):
                return False
    return False
