"""Per-session message logger for agent conversations.

Writes every LLM and tool event as a JSON line to::

    {session_dir}/messages.jsonl

Both diagnosis and submission pipeline phases are persisted. The final
submission is also represented by ``submission.json``; the host records
system events separately.

Lifecycle event contract
------------------------
Two layers (keep names stable so inspect can match uniformly):

* **Session** (written by the host):
  ``agent_start`` → ``agent_end`` | ``agent_error``
  Covers the whole agent run for one trial.

* **Phase** (``messages.jsonl``, written by every agent implementation):
  ``agent_start`` → ``agent_done`` | ``agent_error``
  One pair per pipeline phase (diagnosis / submission).

Every agent emits the phase bookends through
:class:`~agent.base.DiagnosisAgent` (which calls
:meth:`MessageLogger.log_agent_start` / :meth:`MessageLogger.log_agent_done` /
:meth:`MessageLogger.log_agent_error`), so inspect pairing stays agent-agnostic.
Workers log one ``llm_end`` per model response (the ``max_steps`` unit).

Extending
---------
Add new event types by calling ``log(event_type, payload)`` directly.
Additional top-level fields can be included in ``payload``; they pass through
unchanged to the JSONL record.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent.runtime.contract import MESSAGES_FILENAME
from agent.utils.display import display_agent_event


def message_text(message: Any) -> str:
    """Text content of a model message (text blocks joined by newlines)."""
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text", "")) if isinstance(block, dict) else str(block)
            for block in content
            if not isinstance(block, dict) or block.get("type") == "text"
        )
    return str(content)


def normalize_tool_input(value: Any) -> str:
    """Serialize tool arguments for stable ``messages.jsonl`` correlation."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except TypeError:
        return str(value)


def tool_event_payload(
    *,
    name: str | None = None,
    input: Any = None,
    tool_call_id: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Build a normalized tool event payload for ``messages.jsonl``."""
    payload: dict[str, Any] = dict(fields)
    if name:
        payload["tool"] = {"name": name}
    if input is not None:
        payload["input"] = normalize_tool_input(input)
    if tool_call_id:
        payload["tool_call_id"] = str(tool_call_id)
    return payload


class PendingToolCallTracker:
    """Correlate tool_start and tool_end when IDs are missing or only on one side."""

    def __init__(self) -> None:
        self._by_id: dict[str, dict[str, str]] = {}
        self._queues: dict[str, list[dict[str, str]]] = {}

    def register(
        self,
        *,
        name: str,
        input: Any = None,
        tool_call_id: str | None = None,
    ) -> dict[str, Any]:
        input_str = normalize_tool_input(input) if input is not None else ""
        if tool_call_id:
            self._by_id[str(tool_call_id)] = {"name": name, "input": input_str}
        else:
            self._queues.setdefault(name, []).append({"name": name, "input": input_str})
        return tool_event_payload(name=name, input=input, tool_call_id=tool_call_id)

    def resolve(
        self,
        *,
        name: str | None = None,
        tool_call_id: str | None = None,
        input: Any = None,
    ) -> dict[str, str]:
        if tool_call_id and str(tool_call_id) in self._by_id:
            return self._by_id.pop(str(tool_call_id))
        if name and self._queues.get(name):
            return self._queues[name].pop(0)
        if input is not None:
            return {"name": name or "", "input": normalize_tool_input(input)}
        return {"name": name or "", "input": ""}


def tool_output_content(output: Any) -> Any:
    """Tool result body for ``messages.jsonl`` (not the ``ToolMessage`` repr).

    Text-only content blocks are joined into one string; other content is kept
    as-is for JSON serialization.
    """
    content = getattr(output, "content", output)
    if isinstance(content, list) and all(
        isinstance(block, dict) and block.get("type") == "text" for block in content
    ):
        return "\n".join(str(block.get("text", "")) for block in content)
    return content


def render_prompt(turns: Iterable[tuple[str, str | None]]) -> str:
    """Role-labelled plain text of a phase's initial model input (``prompt`` row)."""
    return "\n\n".join(f"[{role}]\n{content}" for role, content in turns)


class MessageLogger:
    """Writes structured JSONL message events for one agent phase.

    Parameters
    ----------
    phase:
        Name tag written to every entry (e.g. :data:`~agent.protocols.DIAGNOSIS`).
    session_dir:
        Path to the session results directory (must already exist or be
        creatable).
    """

    def __init__(self, phase: str, session_dir: str) -> None:
        self.phase = phase
        self._path = Path(session_dir) / MESSAGES_FILENAME
        os.makedirs(session_dir, exist_ok=True)

    def log(self, event_type: str, payload: dict[str, Any]) -> None:
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "phase": self.phase,
            "event": event_type,
            **payload,
        }
        with open(self._path, "a", encoding="utf-8", errors="backslashreplace") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        display_agent_event(event_type, payload)

    def log_agent_start(self, **fields: Any) -> None:
        """Phase bookend: phase work is beginning."""
        self.log("agent_start", fields)

    def log_agent_done(self, **fields: Any) -> None:
        """Phase bookend: phase work finished successfully."""
        self.log("agent_done", fields)

    def log_agent_error(self, error: Any, **fields: Any) -> None:
        """Phase bookend: phase work failed."""
        try:
            self.log("agent_error", {"error": str(error), **fields})
        except OSError as exc:
            if not isinstance(error, BaseException):
                raise
            error.add_note(f"Could not record agent_error: {exc}")
