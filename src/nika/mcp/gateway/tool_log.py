"""Host-side record of an agent's MCP tool calls (``tool_calls.jsonl``).

The gateway sees every tool call of a session, so it writes each call, its
arguments, and the result the agent received into the session directory. The
agent cannot reach this file; with the model proxy's ``model_calls.jsonl`` it
is the authoritative record of a run (see :mod:`nika.evaluator.trace_parser`).
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika.runtime.shared.execution import is_timeout_output

TOOL_CALLS_FILENAME = "tool_calls.jsonl"

_lock = threading.Lock()


def _jsonrpc_payload(body: bytes, content_type: str) -> dict[str, Any] | None:
    """The JSON-RPC response in a JSON or server-sent event body."""
    text = body.decode("utf-8", errors="replace")
    candidates = (
        [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
        if "event-stream" in content_type
        else [text]
    )
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict) and ("result" in value or "error" in value):
            return value
    return None


def is_tool_timeout(output: Any) -> bool:
    """Recognize runtime timeout output in MCP results and trace records."""
    if isinstance(output, list):
        return any(
            is_tool_timeout(block.get("text"))
            for block in output
            if isinstance(block, dict) and block.get("type") == "text"
        )
    if isinstance(output, dict):
        if isinstance(output.get("content"), list):
            return is_tool_timeout(output["content"])
        return output.get("error") == "tool_execution_error" and is_tool_timeout(
            output.get("details")
        )
    if not isinstance(output, str):
        return False
    output = output.strip()
    if output.startswith("{"):
        try:
            value = json.loads(output)
        except ValueError:
            pass
        else:
            return is_tool_timeout(value) if isinstance(value, dict) else False
    return is_timeout_output(output)


def tool_result(body: bytes, content_type: str) -> tuple[bool, str]:
    """``(is_error, text)`` of a ``tools/call`` response body."""
    payload = _jsonrpc_payload(body, content_type)
    if payload is None:
        return True, body.decode("utf-8", errors="replace")
    if "error" in payload:
        error = payload["error"] or {}
        return True, str(error.get("message") if isinstance(error, dict) else error)
    result = payload.get("result") or {}
    content = result.get("content") or []
    text = "\n".join(
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )
    return bool(result.get("isError")) or is_tool_timeout(content), text


def record_tool_call(
    session_dir: str,
    *,
    phase: str,
    server: str,
    tool: str,
    arguments: dict[str, Any],
    is_error: bool,
    output: str,
    denied: str = "",
    call_id: str | None = None,
    elapsed_ms: float | None = None,
    raw_output: str | None = None,
) -> None:
    """Append one tool call to the session's ``tool_calls.jsonl``."""
    if not session_dir:
        return
    entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "call_id": call_id,
        "duration_ms": elapsed_ms,
        "raw_output": raw_output,
        "phase": phase,
        "server": server,
        "tool": tool,
        "arguments": arguments,
        "is_error": is_error,
        "denied": denied or None,
        "output": output,
    }
    line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
    path = Path(session_dir) / TOOL_CALLS_FILENAME
    with _lock, path.open("a", encoding="utf-8") as handle:
        handle.write(line)
