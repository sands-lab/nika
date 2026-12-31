"""Host-side record of an agent's model calls, and its LLM request budget.

Every model request of a sandboxed agent passes the host model proxy
(:mod:`nika.agents.sandbox.model_proxy`). :class:`ModelCallLog` writes each
exchange to ``model_calls.jsonl`` in the session directory: the request body
exactly as the agent sent it and the response exactly as the agent received it
(the raw server-sent event stream for streamed responses). The sandbox cannot
reach this file, so it is the authoritative record of the run.

The log also enforces ``max_steps`` as a number of LLM requests per phase. Some
harnesses spawn sub-agents whose model calls their own turn limits do not
count; the proxy counts every generation request. Requests the provider could
not serve (rate limits, server errors, an unreachable endpoint or credential,
and 2xx streams that failed or broke off) are not charged; upstream 4xx client
errors are, so a request that fails the same way each time still uses the budget.
The request past the budget is refused, and the host stops the phase (see
:meth:`nika.agents.sandbox.manager.SandboxManager._run_step`).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent.protocols import DIAGNOSIS
from agent.runtime.contract import normalize_usage
from nika.utils.trace_events import MODEL_CALLS_FILENAME as MODEL_CALLS_FILENAME

# Model generation endpoints of the OpenAI and Anthropic APIs. Token counting
# and model listing are not LLM requests.
_GENERATION_SUFFIXES = (
    "/messages",
    "/chat/completions",
    "/responses",
    "/responses/compact",
    "/completions",
)


def is_generation_request(method: str, path: str) -> bool:
    return method.upper() == "POST" and path.rstrip("/").endswith(_GENERATION_SUFFIXES)


def _refunded(status: int, *, completed: bool) -> bool:
    """Whether an LLM request leaves the budget: a provider-side failure.

    429, 5xx (including the proxy's own 502 for transport and credential
    failures), and 2xx replies that failed or were interrupted are refunded.
    Other 4xx replies are deterministic client errors and keep their charge.
    """
    return not completed and (status == 429 or status >= 500 or 200 <= status < 300)


def _uses_tools(request: Any) -> bool:
    """Whether a request body offers tools, as an agent's working loop does.

    Harness side requests (titles, topic checks, summaries) offer none.
    """
    return isinstance(request, dict) and bool(request.get("tools"))


def _json_or_text(raw: bytes | str) -> Any:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    try:
        return json.loads(text.removeprefix("\ufeff"))
    except (ValueError, RecursionError):
        return text


_ERROR_EVENTS = ("error", "response.failed", "response.cancelled")


def _sse_events(text: str) -> Iterator[dict[str, Any]]:
    """Decode one event at a time, including errors without a JSON body."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    for frame in text.split("\n\n"):
        kind = ""
        data = []
        for line in frame.split("\n"):
            field, _, value = line.partition(":")
            if field == "event":
                kind = value.strip()
            elif field == "data":
                data.append(value.removeprefix(" "))
        if kind == "ping" or (not data and kind not in _ERROR_EVENTS):
            continue  # comment or heartbeat
        raw = "\n".join(data)
        if raw.strip() == "[DONE]" and kind not in _ERROR_EVENTS:
            yield {"type": "[DONE]"}
            continue
        payload = _json_or_text(raw)
        if not isinstance(payload, dict):
            yield {"type": "error"}
            continue
        if kind in _ERROR_EVENTS:
            payload["type"] = kind
        elif kind:
            payload.setdefault("type", kind)
        yield payload


def _choice_text(choices: list, field: str) -> str:
    """Chat uses a message or a streamed delta. Completions uses plain text."""
    parts = []
    for choice in choices:
        content = (choice.get(field) or {}).get("content") or choice.get("text")
        if isinstance(content, str):
            parts.append(content)
    return "".join(parts)


def _message_text(body: dict[str, Any]) -> str:
    """Assistant text of one non-streamed Chat, Messages, or Responses reply."""
    if isinstance(body.get("choices"), list):
        return _choice_text(body["choices"], "message")
    if body.get("type") == "message" and isinstance(body.get("content"), list):
        return "".join(
            block.get("text", "")
            for block in body["content"]
            if isinstance(block, dict) and block.get("type") == "text"
        )
    if isinstance(body.get("output"), list):
        return "".join(
            part.get("text", "")
            for item in body["output"]
            if isinstance(item, dict) and item.get("type") == "message"
            for part in item.get("content") or []
            if isinstance(part, dict) and part.get("type") == "output_text"
        )
    return ""


def _failed(body: dict[str, Any]) -> bool:
    return (
        bool(body.get("error"))
        or body.get("type") in _ERROR_EVENTS
        or body.get("status") in ("failed", "cancelled")
    )


def _response_details(body: Any) -> tuple[str, Any, bool]:
    """Return text, usage and failure for a generation, even without SSE headers."""
    if isinstance(body, dict):
        return _message_text(body), body.get("usage"), _failed(body)
    if not isinstance(body, str):
        return "", None, True

    text: list[str] = []
    usage: dict[str, Any] = {}
    failed = finished = False
    pending_choices: set[int] = set()
    terminal = None
    try:
        for event in _sse_events(body):
            # A named error can follow the last output or a terminal event.
            failed |= _failed(event)
            if terminal is not None:
                continue
            kind = event.get("type")
            if event.get("usage"):
                usage.update(event["usage"])
            if kind in (
                "response.completed",
                "response.incomplete",
                "response.failed",
                "response.cancelled",
            ):
                terminal = event.get("response")
                if not isinstance(terminal, dict):
                    return "", usage or None, True
                usage.update(terminal.get("usage") or {})
            elif kind == "content_block_delta":
                delta = event.get("delta")
                if not isinstance(delta, dict):
                    return "", usage or None, True
                if delta.get("type") == "text_delta":
                    text.append(delta.get("text") or "")
            elif kind == "message_start":
                usage.update((event.get("message") or {}).get("usage") or {})
            elif kind == "message_stop":
                finished = True
            elif kind == "[DONE]":
                pending_choices.clear()
            elif "choices" in event:
                choices = event["choices"]
                if not isinstance(choices, list):
                    return "", usage or None, True
                finished |= bool(choices or event.get("usage"))
                text.append(_choice_text(choices, "delta"))
                # Compatible endpoints may omit finish_reason entirely. An
                # explicit null needs a later finish reason or [DONE].
                for choice in choices:
                    index = choice.get("index", 0)
                    if choice.get("finish_reason"):
                        pending_choices.discard(index)
                    elif "finish_reason" in choice:
                        pending_choices.add(index)

        if terminal is not None:
            # Responses repeats the entire reply. Never concatenate it with deltas.
            return _message_text(terminal), usage or None, failed or _failed(terminal)
        return (
            "".join(text),
            usage or None,
            failed or not finished or bool(pending_choices),
        )
    except (AttributeError, TypeError, ValueError):
        # A malformed chunk cannot erase usage reported earlier in the stream.
        return "", usage or None, True


@dataclass
class ModelCallLog:
    """Append-only model call record of one session, with a per-phase budget.

    *max_requests* is the LLM request budget of each phase (``None``: no
    budget). The manager moves the log to the next phase with :meth:`set_phase`.
    """

    path: Path
    max_requests: int | None = None
    expected_model: str | None = field(default=None, kw_only=True)
    phase: str = DIAGNOSIS
    exhausted: threading.Event = field(default_factory=threading.Event)
    _counted: int = 0
    _pending_generations: int = 0
    _seq: int = 0
    _in_flight: int = 0
    # Latest reply text per phase, from requests that offer tools and from any.
    _last_text: dict[tuple[str, bool], str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _idle: threading.Condition = field(init=False)

    def __post_init__(self) -> None:
        self._idle = threading.Condition(self._lock)
        self.path.touch()

    def set_phase(self, phase: str) -> None:
        with self._lock:
            if self.phase == phase:
                return
            self.phase = phase
            self._counted = 0
            self._pending_generations = 0
            self.exhausted.clear()

    def admit(
        self, phase: str, *, generation: bool, reject: bool = False
    ) -> tuple[int, int | None]:
        """Register a request and return its sequence and refusal status.

        Pending generations reserve capacity. Only a spent budget sets
        :attr:`exhausted`. Every admitted request must be :meth:`record`-ed.
        """
        with self._lock:
            self._seq += 1
            if phase != self.phase:
                return self._seq, 409
            refusal = 400 if reject else None
            if generation and refusal is None:
                if self.max_requests is not None and self._counted >= self.max_requests:
                    refusal = 429 if self._pending_generations else 400
                    if refusal == 400:
                        self.exhausted.set()
                else:
                    self._counted += 1
                    self._pending_generations += 1
            if refusal is None:
                self._in_flight += 1
            return self._seq, refusal

    def record(
        self,
        *,
        seq: int,
        phase: str,
        counted: bool,
        method: str,
        path: str,
        request: bytes,
        status: int,
        response: bytes,
        streamed: bool,
        started: float,
        admitted: bool = True,
        interrupted: bool = False,
    ) -> None:
        """Append one exchange; the request and response are kept verbatim.

        *admitted* is ``False`` for a request :meth:`admit` refused.
        """
        body = _json_or_text(response)
        text, tokens, failed = "", None, False
        if counted:
            try:
                text, usage, failed = _response_details(body)
                if usage is not None:
                    tokens = normalize_usage(usage)
            except (AttributeError, OverflowError, TypeError, ValueError):
                # A malformed reply still needs a trace row and a refund.
                failed = True
        completed = 200 <= status < 300 and not (failed or interrupted)
        request_body = _json_or_text(request)
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "seq": seq,
            "phase": phase,
            "llm_request": counted,
            "method": method,
            "path": path,
            "status": status,
            "completed": completed,
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
            "streamed": streamed,
            "usage": tokens,
            "request": request_body,
            "response": body,
        }
        try:
            line = json.dumps(entry, ensure_ascii=False) + "\n"
        except (RecursionError, ValueError):
            # A body near the decoder limit may be too deep inside a trace row.
            entry.update(
                request=request.decode(errors="replace"),
                response=response.decode(errors="replace"),
                usage=None,
                completed=False,
            )
            completed = False
            line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock:
            if counted and completed and text.strip():
                self._last_text[phase, _uses_tools(request_body)] = text
            if admitted:
                if counted and phase == self.phase:
                    self._pending_generations -= 1
                    if _refunded(status, completed=completed):
                        self._counted -= 1
                self._in_flight = max(self._in_flight - 1, 0)
                self._idle.notify_all()
            with self.path.open(
                "a", encoding="utf-8", errors="backslashreplace"
            ) as handle:
                handle.write(line)

    def last_text(self, phase: str, *, wait_sec: float = 30.0) -> str:
        """Assistant text of the latest successful LLM reply in *phase*.

        Waits up to *wait_sec* for requests still in flight. Prefers replies
        to requests that offer tools: the agent's own loop, not side requests.
        """
        with self._idle:
            self._idle.wait_for(lambda: self._in_flight == 0, timeout=wait_sec)
            return self._last_text.get((phase, True)) or self._last_text.get(
                (phase, False), ""
            )


def model_call_metrics(path: Path, *, phase: str | None = DIAGNOSIS) -> dict[str, int]:
    """``steps`` and token counts of *phase* from ``model_calls.jsonl``."""
    steps = in_tokens = out_tokens = reasoning_tokens = 0
    with path.open("rb") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                # A live reader can reach the last row while it is being written.
                if not line.endswith(b"\n"):
                    break
                raise
            if phase is not None and entry.get("phase") != phase:
                continue
            if not entry.get("llm_request") or not (
                200 <= int(entry.get("status") or 0) < 300
            ):
                continue
            steps += int(entry.get("completed", True))
            usage = entry.get("usage") or {}
            in_tokens += int(usage.get("input_tokens") or 0)
            out_tokens += int(usage.get("output_tokens") or 0)
            reasoning_tokens += int(usage.get("reasoning_tokens") or 0)
    return {
        "steps": steps,
        "in_tokens": in_tokens,
        "out_tokens": out_tokens,
        "reasoning_tokens": reasoning_tokens,
    }
