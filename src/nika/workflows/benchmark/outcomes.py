"""Classify trial failures for scoring, retries, and resume.

Counted outcomes are ``success`` and ``agent_failed``. A failed agent trial
scores zero. Model endpoint and infrastructure failures leave the trial
incomplete so retry passes and ``--resume`` can run it again.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from agent.runtime.contract import MESSAGES_FILENAME
from nika.engine_protocol import EngineError, FailureOutcome
from nika.utils.session_artifacts import SESSION_EVENTS_FILENAME, read_json_record
from nika.utils.trace_events import (
    claude_event,
    claude_has_tool_use,
    claude_is_synthetic,
    claude_message,
    codex_error_message,
    codex_is_error_item,
    iter_jsonl_dicts,
    parse_event_timestamp,
)

COUNTED_OUTCOMES = frozenset({"success", "agent_failed"})
ENDPOINT_FAILED = "endpoint_failed"
INFRA_FAILED = "infra_failed"
# Not scored; ``--resume`` and retry passes clean and re-run these slots.
RETRYABLE_OUTCOMES = frozenset({ENDPOINT_FAILED, INFRA_FAILED})
KNOWN_OUTCOMES = frozenset({*COUNTED_OUTCOMES, *RETRYABLE_OUTCOMES})

# Case-timeout → endpoint_failed when LLM wall time dominates agent wall time
# *and* the kill lands mid-LLM call.
_CASE_TIMEOUT_LLM_FRACTION = 0.8
# Candidate model, tool and diagnosis events. CLI errors can share these names.
_AGENT_ACTIVITY_EVENTS = frozenset(
    {
        "llm_start",
        "llm_end",
        "tool_start",
        "tool_end",
        "assistant",
        "item.started",
        "item.completed",
        "diagnosis_frozen",
    }
)
# Exception class names that almost always mean the model never got a fair turn.
_ENDPOINT_TYPE_NAMES = frozenset(
    {
        "APIConnectionError",
        "APIError",
        "APITimeoutError",
        "APIStatusError",
        "AuthenticationError",
        "ConnectError",
        "ConnectTimeout",
        "ConnectionError",
        "ConnectionResetError",
        "ConnectTimeoutError",
        "HTTPStatusError",
        "InternalServerError",
        "PoolTimeout",
        "ProxyError",
        "RateLimitError",
        "ReadError",
        "ReadTimeout",
        "RemoteProtocolError",
        "ServiceUnavailableError",
        "TimeoutError",
        "WriteError",
        "WriteTimeout",
    }
)

_ENDPOINT_MESSAGE_RE = re.compile(
    r"(?:"
    r"connection refused"
    r"|connection reset"
    r"|connection aborted"
    r"|name or service not known"
    r"|temporary failure in name resolution"
    r"|nodename nor servname"
    r"|max retries exceeded"
    r"|server disconnected"
    r"|cannot connect to host"
    r"|all connection attempts failed"
    r"|failed to establish a new connection"
    r"|network is unreachable"
    r"|remote end closed connection"
    r"|remoteprotocolerror"
    r"|apiconnectionerror"
    r"|apitimeouterror"
    r"|httpx\.(?:connect|read|write|pool|remote)"
    r"|openai\.(?:api(?:connection|timeout)|ratelimit)"
    r"|status(?:\s+code)?\s*[:=]?\s*(?:429|500|502|503|504)\b"
    r"|error code[:\s]+(?:429|500|502|503|504)\b"
    r")",
    re.IGNORECASE,
)

# Statuses agent CLIs retry; exhausting those retries is an endpoint failure.
# A malformed JSON status can be a list or dict. Membership must not require hashing.
_RETRYABLE_HTTP_STATUS = (429, 500, 502, 503, 504, 529)

_MISSING_SUBMISSION_PREFIX = "Agent completed without writing required submission:"
_NO_REPORT_RE = re.compile(
    r"^ERROR: (?:diagnosis|submission) phase (?:produced no output|"
    r"produced an empty report|reached max_steps\b[^\n]*without an assistant report)"
)
# The model rejected the agent's own context: the agent's harness owns the
# outcome (Claude SDK ``is_error`` result "Prompt is too long", OpenAI
# ``context_length_exceeded``, vLLM "maximum context length", and similar).
_CONTEXT_OVERFLOW_RE = re.compile(
    r"prompt is too long"
    r"|context[_ ]length[_ ]exceeded"
    r"|maximum context length"
    r"|exceeds? (?:the )?(?:model'?s? )?context (?:window|length)"
    r"|input is too long",
    re.IGNORECASE,
)
# OpenAI-compatible servers (vLLM) report the requested completion budget next
# to the context limit. A budget that fills the window by itself is an operator
# ``max_tokens`` misconfiguration, which no agent context could avoid.
_COMPLETION_BUDGET_RE = re.compile(
    r"maximum context length is (?P<limit>\d+) tokens\. However, you requested "
    r"\d+ tokens \(\d+ in the messages, (?P<budget>\d+) in the completion\)"
    r"|'?max_(?:completion_)?tokens'?(?: or '?max_completion_tokens'?)? is too "
    r"large: (?P<budget2>\d+)\. This model's maximum context length is "
    r"(?P<limit2>\d+) tokens",
    re.IGNORECASE,
)
_CASE_TIMEOUT_RE = re.compile(
    r"^(?:\[[^\n]+\] )?case exceeded --case-timeout\b"
    r"|^Agent (?:run|observation) exceeded agent\.timeout_sec\b",
    re.IGNORECASE,
)
_WORKER_EXIT_RE = re.compile(r"^(?:\[[^\n]+\] )?trial worker exited with code (-?\d+)")
_AGENT_CLI_EXIT_RE = re.compile(
    r"^ERROR: (?:diagnosis|submission) phase exited with code (-?\d+)\."
)
_SANDBOX_RUNNER_EXIT_RE = re.compile(
    r"^Agent runner \((?:diagnosis|submission)\) exited with code (-?\d+):"
)
_SANDBOX_FAILURE_RE = re.compile(
    r"\b(?:MCP gateway|sandbox command stream failed)\b", re.IGNORECASE
)


def _iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """Visit groups, causes and contexts in precedence order, even for cycles."""
    seen = set()
    pending = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if current.__context__ is not None:
            pending.append(current.__context__)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(reversed(current.exceptions))


def is_endpoint_exception(exc: BaseException) -> bool:
    """Identify provider and transport failures, including nested exceptions."""
    chain = list(_iter_exception_chain(exc))
    if any(
        type(item).__name__ in _ENDPOINT_TYPE_NAMES
        or isinstance(item, (ConnectionError, TimeoutError, BrokenPipeError))
        for item in chain
    ):
        return True
    text = "\n".join(f"{type(item).__name__}\n{item!s}" for item in chain)
    return bool(_ENDPOINT_MESSAGE_RE.search(text))


def _iter_jsonl_events(path: Path) -> Iterator[dict]:
    """Stream physical records. U+0085 and U+2028 inside JSON strings are data."""
    yield from iter_jsonl_dicts(
        path,
        require_event=True,
        sanitize_surrogates=False,
        strict_finite=False,
    )


def _llm_call_spans(
    root: Path,
) -> tuple[float, deque[datetime], datetime | None]:
    """Return completed LLM seconds, start times of unfinished calls, first event.

    Agents that log ``llm_start`` / ``llm_end`` are timed from those. Claude
    Code streams ``assistant`` content blocks and ``user`` tool results
    instead, so a model call runs from the prompt or a tool result until the
    ``assistant`` block that requests a tool, or the final ``result``.
    """
    llm_seconds = 0.0
    open_starts: deque[datetime] = deque()
    first_ts: datetime | None = None
    saw_llm_events = saw_claude = False
    claude_seconds = 0.0
    claude_start: datetime | None = None
    claude_last: datetime | None = None

    for event in _iter_jsonl_events(root / MESSAGES_FILENAME):
        ts = parse_event_timestamp(event.get("timestamp"))
        if ts is None:
            continue
        if first_ts is None or ts < first_ts:
            first_ts = ts
        name = event.get("event")
        if name == "llm_start":
            saw_llm_events = True
            open_starts.append(ts)
        elif name == "llm_end" and open_starts:
            start = open_starts.popleft()
            llm_seconds += max(0.0, (ts - start).total_seconds())
        elif name == "prompt" or (name == "user" and "claude_event" in event):
            if claude_start is not None and claude_last is not None:
                claude_seconds += max(0.0, (claude_last - claude_start).total_seconds())
            claude_start, claude_last = ts, None
        elif name == "assistant" and "claude_event" in event:
            saw_claude = True
            claude_last = ts
            if claude_start is not None and claude_has_tool_use(event):
                claude_seconds += max(0.0, (ts - claude_start).total_seconds())
                claude_start = None
        elif name == "result" and "claude_event" in event and claude_start is not None:
            end = claude_last or ts
            claude_seconds += max(0.0, (end - claude_start).total_seconds())
            claude_start = None
    if saw_llm_events or not saw_claude:
        return llm_seconds, open_starts, first_ts
    # No llm_* markers but Claude Code output: an open call is in flight.
    if claude_start is not None:
        open_starts.append(claude_start)
    return claude_seconds, open_starts, first_ts


def trace_ends_in_llm_call(session_dir: str | Path) -> bool:
    """True when ``messages.jsonl`` ends inside a model call (see :func:`_llm_call_spans`)."""
    return bool(_llm_call_spans(Path(session_dir))[1])


def is_signal_exit_code(code: int | None) -> bool:
    """True for a worker killed by a signal.

    ``multiprocessing`` reports a signal death as ``-signum``; the trial
    worker's SIGTERM handler exits with ``128 + signum``.
    """
    return code is not None and (code < 0 or 128 < code <= 128 + 64)


def _agent_context_overflow(message: str) -> bool:
    if not _CONTEXT_OVERFLOW_RE.search(message):
        return False
    budget = _COMPLETION_BUDGET_RE.search(message)
    if budget is None:
        return True
    try:
        limit = int(budget["limit"] or budget["limit2"])
        return int(budget["budget"] or budget["budget2"]) < limit
    except ValueError:
        return False


def _exit_code(match: re.Match[str]) -> int | None:
    try:
        return int(match[1])
    except ValueError:
        # An unparseable code is not evidence of an agent failure.
        return None


def _agent_failure_evidence(message: str) -> bool:
    if _agent_context_overflow(message):
        return True
    runner_exit = _SANDBOX_RUNNER_EXIT_RE.match(message)
    if runner_exit:
        code = _exit_code(runner_exit)
        if not code or is_signal_exit_code(code):
            return False
        # The sandbox transport can also return a nonzero status on disconnect.
        # Confirm that the Python runner reported its own exception.
        _, marker, message = message.partition("\nAgent runner failed: ")
        if not marker:
            return False
        if not _AGENT_CLI_EXIT_RE.match(message):
            return True
    cli_exit = _AGENT_CLI_EXIT_RE.match(message)
    if cli_exit:
        code = _exit_code(cli_exit)
        return bool(code) and not is_signal_exit_code(code)
    return bool(_NO_REPORT_RE.match(message))


def case_timeout_endpoint_dominated(
    session_dir: str | Path,
    *,
    until: datetime | None = None,
    llm_fraction_threshold: float = _CASE_TIMEOUT_LLM_FRACTION,
) -> bool:
    """Require a pending model call and enough total time spent waiting on models."""
    root = Path(session_dir)
    end = until or datetime.now(UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)

    llm_seconds, open_starts, first_ts = _llm_call_spans(root)
    # Must still be inside an LLM call when the case watchdog fired.
    if not open_starts:
        return False

    for start in open_starts:
        llm_seconds += max(0.0, (end - start).total_seconds())

    for event in _iter_jsonl_events(root / SESSION_EVENTS_FILENAME):
        if event["event"] == "agent_start":
            first_ts = parse_event_timestamp(event.get("timestamp")) or first_ts
            break
    if first_ts is None:
        return False
    span = (end - first_ts).total_seconds()
    return span > 0 and llm_seconds / span >= float(llm_fraction_threshold)


def trace_shows_endpoint_failure(session_dir: str | Path) -> bool:
    """True when the agent CLI gave up waiting on the model endpoint.

    * Codex ``subprocess_stall`` after failed reconnects, or with no tool call
      in flight: the CLI was waiting for a model response. A stall inside a
      tool call stays a capability failure.
    * Codex ``turn.failed`` with an endpoint error (e.g. HTTP 503 after its
      reconnect attempts).
    * Claude Code exhausting its API retries on 429/5xx, or ending on an API
      error without an HTTP status (e.g. "The response stopped arriving"),
      with no real model reply afterwards.
    * Claude Code ending a run successfully on ``stop_reason: tool_use`` with
      an empty result right after an assistant message that holds no
      ``tool_use`` block: the endpoint claimed a tool call it never produced
      (e.g. a serving-side tool-call parse failure), so the agent got no turn
      to act on.
    """
    open_tools = 0
    claude_gave_up = False
    last_claude_reply_requests_tool: bool | None = None
    for event in _iter_jsonl_events(Path(session_dir) / MESSAGES_FILENAME):
        name = event.get("event")
        if name == "thread.started":
            open_tools = 0
        elif name == "tool_start":
            open_tools += 1
        elif name in ("tool_end", "tool_error"):
            open_tools = max(0, open_tools - 1)
        elif name == "subprocess_stall":
            if event.get("reconnect_failure") or open_tools == 0:
                return True
        elif name == "turn.failed":
            message = codex_error_message(event)
            if message is not None and _ENDPOINT_MESSAGE_RE.search(message):
                return True
        elif name == "user":
            # Tool results / continuation turns consume the pending reply.
            last_claude_reply_requests_tool = False
        elif name in ("system", "assistant", "result"):
            claude = claude_event(event)
            if claude is None:
                continue
            if name == "system" and claude.get("subtype") == "init":
                # New ``claude -p`` run (next phase): forget the previous one.
                last_claude_reply_requests_tool = None
            elif claude.get("subtype") == "api_retry":
                attempt, limit = claude.get("attempt"), claude.get("max_retries")
                if (
                    isinstance(attempt, int)
                    and isinstance(limit, int)
                    and attempt >= limit
                    and claude.get("error_status") in _RETRYABLE_HTTP_STATUS
                ):
                    claude_gave_up = True
            elif name == "result":
                status = claude.get("api_error_status")
                if claude.get("terminal_reason") == "api_error" and (
                    status is None or status in _RETRYABLE_HTTP_STATUS
                ):
                    claude_gave_up = True
                elif _claude_result_without_tool_call(
                    claude, last_reply_requests_tool=last_claude_reply_requests_tool
                ):
                    claude_gave_up = True
            elif name == "assistant":
                # Claude Code reports its give-up as a ``<synthetic>`` message.
                if claude_message(event) is not None and not claude_is_synthetic(event):
                    claude_gave_up = False
                    last_claude_reply_requests_tool = claude_has_tool_use(event)
    return claude_gave_up


def _claude_result_without_tool_call(
    result: dict, *, last_reply_requests_tool: bool | None
) -> bool:
    """True for a successful Claude Code result that ends on a phantom tool call.

    The endpoint answered ``stop_reason: tool_use`` but the preceding assistant
    message carries no ``tool_use`` block and the result text is empty, so the
    CLI exits without the agent ever acting on that turn.
    """
    if result.get("subtype") != "success" or result.get("is_error"):
        return False
    if result.get("stop_reason") != "tool_use":
        return False
    text = result.get("result")
    if isinstance(text, str) and text.strip():
        return False
    # ``None``: no assistant message at all in this run, so no tool call either.
    return last_reply_requests_tool is not True


def agent_demonstrably_started(session_dir: str | Path) -> bool:
    """True when the agent got a turn: ``agent_start`` plus agent activity.

    Requires ``agent_start`` in ``nika.jsonl`` and at least one event from
    model, tool, or diagnosis activity in ``messages.jsonl``.
    """
    root = Path(session_dir)
    if not any(
        event.get("event") == "agent_start"
        for event in _iter_jsonl_events(root / SESSION_EVENTS_FILENAME)
    ):
        return False
    for event in _iter_jsonl_events(root / MESSAGES_FILENAME):
        # Both CLIs can report setup errors before the model gets a turn.
        if (
            event.get("event") == "assistant" and claude_is_synthetic(event)
        ) or codex_is_error_item(event):
            continue
        if event["event"] in _AGENT_ACTIVITY_EVENTS:
            return True
    return False


def classify_trial_failure(
    exc: BaseException,
    *,
    session_dir: str | Path | None = None,
    until: datetime | None = None,
) -> FailureOutcome:
    """Count only failures with evidence that the agent owns the outcome.

    A worker's exit code says how the worker stopped. The agent's harness
    reports the agent process exit separately. The worker's last logged error
    can help identify an endpoint failure but cannot establish an agent exit.

    ``until`` is the time used to attribute an in-flight model call on timeout.
    """
    for item in _iter_exception_chain(exc):
        if isinstance(item, EngineError):
            return item.outcome
    from nika.execution.schedule import ScheduleError

    if isinstance(exc, ScheduleError):
        return INFRA_FAILED
    if session_dir is not None:
        status_path = Path(session_dir) / "schedule-status.json"
        if status_path.is_file():
            status = read_json_record(status_path)
            if status is None or status.get("error"):
                return INFRA_FAILED
    message = str(exc)
    if session_dir is not None and trace_shows_endpoint_failure(session_dir):
        return ENDPOINT_FAILED
    if _SANDBOX_FAILURE_RE.search(message):
        return INFRA_FAILED

    worker_exit = _WORKER_EXIT_RE.match(message)
    exit_code = _exit_code(worker_exit) if worker_exit else None
    if isinstance(exc, SystemExit) and isinstance(exc.code, int):
        exit_code = exc.code
    if is_signal_exit_code(exit_code):
        if session_dir is not None and trace_ends_in_llm_call(session_dir):
            return ENDPOINT_FAILED
        return INFRA_FAILED
    if (
        worker_exit
        or isinstance(exc, SystemExit)
        or (session_dir is not None and not agent_demonstrably_started(session_dir))
    ):
        return ENDPOINT_FAILED if is_endpoint_exception(exc) else INFRA_FAILED
    if message.startswith(_MISSING_SUBMISSION_PREFIX):
        return "agent_failed"
    if _CASE_TIMEOUT_RE.match(message):
        if session_dir is not None and case_timeout_endpoint_dominated(
            session_dir, until=until
        ):
            return ENDPOINT_FAILED
        return "agent_failed"
    if is_endpoint_exception(exc):
        return ENDPOINT_FAILED
    if any(_agent_failure_evidence(str(item)) for item in _iter_exception_chain(exc)):
        return "agent_failed"
    return INFRA_FAILED
