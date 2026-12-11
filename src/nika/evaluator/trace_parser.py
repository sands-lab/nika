"""Extract agent trace metrics of a session.

The parser reads the session message trace (``messages.jsonl``) and optionally
filters by the ``phase`` field; metrics cover the diagnosis phase by default
(``phase_filter=DIAGNOSIS``). The agent writes that trace in its sandbox, so
the host's own records win when the session has them: steps and tokens come
from the model proxy (``model_calls.jsonl``, one step per completed generation) and tool
calls from the MCP gateway (``tool_calls.jsonl``). Timing stays with the trace.
Without a proxy log, a legacy Claude Code trace counts distinct main-agent
``message.id`` values per phase; ``steps`` is ``None`` when a Claude phase has
none.
"""

import json
from datetime import datetime
from pathlib import Path

from agent.protocols import DIAGNOSIS
from nika.agents.sandbox.model_calls import MODEL_CALLS_FILENAME, model_call_metrics
from nika.evaluator.usage import normalize_usage
from nika.mcp.gateway.tool_log import TOOL_CALLS_FILENAME, is_tool_timeout


class AgentTraceParser:
    def __init__(self, trace_path: str, phase_filter: str | None = DIAGNOSIS) -> None:
        self.trace_path = trace_path
        self.phase_filter = phase_filter
        self.in_tokens = 0
        self.out_tokens = 0
        self.reasoning_tokens = 0
        self.steps = 0
        self.tool_calls = 0
        self.tool_errors = 0
        self.time_taken = 0
        # Main-agent Claude reply IDs per phase of a legacy stream-json trace.
        self._claude_reply_ids: dict[str | None, set[str]] = {}

    def _add_usage(self, usage: dict | None) -> None:
        tokens = normalize_usage(usage)
        self.in_tokens += tokens["input_tokens"]
        self.out_tokens += tokens["output_tokens"]
        self.reasoning_tokens += tokens["reasoning_tokens"]

    def _record_event(self, entry: dict, *, host_models: bool) -> None:
        event = entry.get("event")
        if host_models and event in ("llm_end", "turn.completed", "result"):
            return
        if event == "tool_start":
            self.tool_calls += 1
        elif event == "tool_error" or (
            event == "tool_end" and is_tool_timeout(entry.get("output"))
        ):
            self.tool_errors += 1
        elif event == "llm_end":
            self.steps += 1
            self._add_usage(entry.get("usage_metadata"))
        elif event == "item.started":
            codex_item = (entry.get("codex_event") or {}).get("item") or {}
            if codex_item.get("type") == "mcp_tool_call":
                self.tool_calls += 1
        elif event == "item.completed":
            codex_item = (entry.get("codex_event") or {}).get("item") or {}
            if codex_item.get("type") == "mcp_tool_call" and (
                codex_item.get("status") == "failed"
                or is_tool_timeout(codex_item.get("result"))
            ):
                self.tool_errors += 1
        elif event == "turn.completed":
            self.steps += 1
            self._add_usage((entry.get("codex_event") or {}).get("usage"))
        elif event == "assistant" and "claude_event" in entry:
            # Claude Code emits one assistant event per content block; the blocks
            # of one reply share message.id. Sub-agent replies carry
            # parent_tool_use_id and stay out of the count, as in Inspect.
            claude_event = entry.get("claude_event") or {}
            message = claude_event.get("message") or {}
            reply_ids = self._claude_reply_ids.setdefault(entry.get("phase"), set())
            message_id = message.get("id")
            if (
                isinstance(message_id, str)
                and message_id
                and not claude_event.get("parent_tool_use_id")
            ):
                reply_ids.add(message_id)
            self.tool_calls += sum(
                1
                for b in message.get("content") or []
                if isinstance(b, dict) and b.get("type") == "tool_use"
            )
        elif event == "user":
            content = ((entry.get("claude_event") or {}).get("message") or {}).get(
                "content"
            ) or []
            self.tool_errors += sum(
                1
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "tool_result"
                and (block.get("is_error") or is_tool_timeout(block.get("content")))
            )
        elif event == "result" and "claude_event" in entry:
            # num_turns includes tool results, so it is not a model call count.
            self._claude_reply_ids.setdefault(entry.get("phase"), set())
            claude_event = entry.get("claude_event") or {}
            if (
                not claude_event.get("is_error")
                or claude_event.get("subtype") == "error_max_turns"
            ):
                self._add_usage(claude_event.get("usage"))

    def _apply_host_records(
        self, model_calls: Path | None, tool_calls: Path | None
    ) -> None:
        """Replace counts with the host's records of the session, if any."""
        if model_calls is not None:
            metrics = model_call_metrics(model_calls, phase=self.phase_filter)
            self.steps = metrics["steps"]
            self.in_tokens = metrics["in_tokens"]
            self.out_tokens = metrics["out_tokens"]
            self.reasoning_tokens = metrics["reasoning_tokens"]
        if tool_calls is not None:
            self.tool_calls = self.tool_errors = 0
            with tool_calls.open(encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    entry = json.loads(line)
                    if self.phase_filter and entry.get("phase") != self.phase_filter:
                        continue
                    self.tool_calls += 1
                    self.tool_errors += int(
                        bool(entry.get("is_error"))
                        or is_tool_timeout(entry.get("output"))
                    )

    def parse_trace(self) -> dict:
        time_start: datetime | None = None
        time_end: datetime | None = None
        trace_path = Path(self.trace_path)
        session_dir = trace_path.parent
        model_calls = session_dir / MODEL_CALLS_FILENAME
        tool_calls = session_dir / TOOL_CALLS_FILENAME
        host_models = model_calls.is_file()
        host_tools = tool_calls.is_file()

        try:
            trace = trace_path.open("rb")
        except FileNotFoundError:
            if not (host_models or host_tools):
                raise
        else:
            with trace as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                        if (
                            self.phase_filter
                            and entry.get("phase") != self.phase_filter
                        ):
                            continue
                        self._record_event(entry, host_models=host_models)
                        raw_ts = entry.get("timestamp")
                        # Lab-host rows use a separate clock.
                        if raw_ts and entry.get("origin") != "remote":
                            cur_time = datetime.fromisoformat(raw_ts)
                            if time_start is None or cur_time < time_start:
                                time_start = cur_time
                            if time_end is None or cur_time > time_end:
                                time_end = cur_time
                    except (AttributeError, TypeError, ValueError):
                        if not (host_models or host_tools):
                            raise

        self.time_taken = (
            (time_end - time_start).total_seconds() if time_start and time_end else 0
        )
        steps: int | None = self.steps
        if not host_models and self._claude_reply_ids:
            if all(self._claude_reply_ids.values()):
                steps += sum(len(ids) for ids in self._claude_reply_ids.values())
            else:
                # A Claude phase without main-agent reply IDs has no countable unit.
                steps = None
        self._apply_host_records(
            model_calls if host_models else None, tool_calls if host_tools else None
        )
        return {
            "in_tokens": self.in_tokens,
            "out_tokens": self.out_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "steps": self.steps if host_models else steps,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "time_taken": self.time_taken,
        }
