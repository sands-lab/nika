"""Run-validity gates: flag trials whose result reflects a harness failure.

A low score can mean the agent was wrong, or that the run never gave the agent a
fair chance (the LLM output was cut off, the lab never started, the fault healed
before grading). This module detects the second kind from artifacts already in
the trial directory, so a run can be audited without re-executing anything.

Flags (a trial may carry several):

- ``no_submission``: no readable ``submission.json`` with a ``root_causes`` list.
- ``empty_report``: the frozen diagnosis report is empty, or only the agent's
  opening narration before its first tool call.
- ``empty_trace``: no model or tool interaction was recorded; always invalid.
- ``truncated_final_turn``: the last LLM turn of a phase stopped on the output
  token limit (``finish_reason == "length"`` / ``stop_reason == "max_tokens"``,
  or output tokens equal ``max_tokens`` with no text).
- ``max_steps_exhausted``: the diagnosis phase hit its step budget.
- ``fault_absent_at_cleanup``: the fault artifact was gone before cleanup, so
  the agent likely mutated the network or the fault self-healed.
- ``infra_error``: the trial failed to start or hit an infrastructure error.

A trial with a fault but no ``before_cleanup`` presence record, because its
engine does not check fault presence, gets ``fault_presence: "unverified"`` in
its details and no flag.

``nika leaderboard validate`` rejects empty trajectories and absent faults and applies
the configured rate limit to ``HARNESS_FLAGS``; other flags produce warnings.
"""

from __future__ import annotations

import ast
import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nika.utils.trace_events import iter_jsonl_dicts

NO_SUBMISSION = "no_submission"
EMPTY_REPORT = "empty_report"
EMPTY_TRACE = "empty_trace"
TRUNCATED_FINAL_TURN = "truncated_final_turn"
MAX_STEPS_EXHAUSTED = "max_steps_exhausted"
FAULT_ABSENT_AT_CLEANUP = "fault_absent_at_cleanup"
INFRA_ERROR = "infra_error"

VALIDITY_FLAGS: tuple[str, ...] = (
    EMPTY_TRACE,
    NO_SUBMISSION,
    EMPTY_REPORT,
    TRUNCATED_FINAL_TURN,
    MAX_STEPS_EXHAUSTED,
    FAULT_ABSENT_AT_CLEANUP,
    INFRA_ERROR,
)

# Flags the harness (not the agent) is responsible for; these gate validation.
HARNESS_FLAGS: tuple[str, ...] = (TRUNCATED_FINAL_TURN, INFRA_ERROR)

DEFAULT_MAX_HARNESS_RATE = 0.05

_TOOL_CALL_FINISH_REASONS = frozenset({"tool_calls", "tool_use", "function_call"})
_TRUNCATION_FINISH_REASONS = frozenset({"length", "max_tokens"})
_SHORT_REPORT_CHARS = 200
_MAX_NESTED_REPR_CHARS = 1_000_000
_FAILED_STATUSES = frozenset({"error", "failed", "aborted", "interrupted"})


@dataclass
class TrialValidity:
    flags: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"validity_flags": list(self.flags), "validity_details": self.details}


def read_optional_artifact(path: Path) -> dict[str, Any]:
    """Read an optional JSON object, treating absent or unreadable evidence as empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def as_dict(value: Any) -> dict[str, Any]:
    """Trace rows may store nested payloads as dicts or as their ``repr``."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped.startswith("{") or len(stripped) > _MAX_NESTED_REPR_CHARS:
            return {}
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            try:
                parsed = ast.literal_eval(stripped)
            except (ValueError, SyntaxError, RecursionError, MemoryError):
                return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class _TraceFacts:
    has_activity: bool = False
    frozen_report: str | None = None
    max_steps: bool = False
    # phase -> (truncated, finish_reason) of the last LLM turn
    last_turn_truncated: dict[str, bool] = field(default_factory=dict)
    pre_tool_texts: set[str] = field(default_factory=set)


def _turn_truncated(row: dict[str, Any], max_tokens: int | None) -> bool:
    info = as_dict(row.get("generation_info"))
    reason = str(info.get("finish_reason") or "").lower()
    if reason in _TRUNCATION_FINISH_REASONS:
        return True
    usage = as_dict(row.get("usage_metadata"))
    out = _int(usage.get("output_tokens"))
    has_text = bool(str(row.get("text") or "").strip())
    return bool(max_tokens and out is not None and out >= max_tokens and not has_text)


def _has_claude_assistant_content(row: dict[str, Any]) -> bool:
    claude = as_dict(row.get("claude_event"))
    message = as_dict(claude.get("message"))
    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return bool(content)
    return False


def _has_agent_activity(row: dict[str, Any]) -> bool:
    event = row.get("event")
    return bool(
        event
        in (
            "llm_start",
            "llm_end",
            "llm_end_error",
            "tool_start",
            "tool_end",
            "tool_result",
            "tool_error",
            "item.completed",
            "result",
        )
        or (row.get("role") in ("assistant", "tool") and row.get("content"))
        or (event == "assistant" and _has_claude_assistant_content(row))
    )


def _read_trace(path: Path, max_tokens: int | None) -> _TraceFacts:
    facts = _TraceFacts()
    for row in iter_jsonl_dicts(path):
        event = row.get("event")
        if _has_agent_activity(row):
            facts.has_activity = True
        phase = str(row.get("phase") or "")
        if event == "llm_end":
            facts.last_turn_truncated[phase] = _turn_truncated(row, max_tokens)
            reason = str(as_dict(row.get("generation_info")).get("finish_reason"))
            text = str(row.get("text") or "").strip()
            if phase == "diagnosis" and text and reason in _TOOL_CALL_FINISH_REASONS:
                facts.pre_tool_texts.add(text)
        elif event == "result":
            # CLI agents report the stop reason once, on the final result event.
            stop = as_dict(row.get("claude_event")).get("stop_reason")
            if str(stop or "").lower() in _TRUNCATION_FINISH_REASONS:
                facts.last_turn_truncated[phase] = True
        elif event == "max_steps_reached" and phase == "diagnosis":
            facts.max_steps = True
        elif event == "diagnosis_frozen":
            facts.frozen_report = str(row.get("report") or "")
    return facts


def has_agent_trace(path: Path) -> bool:
    """Require a recorded model or tool interaction, not just lifecycle rows."""
    return any(_has_agent_activity(row) for row in iter_jsonl_dicts(path))


def _report_is_empty(report: str, pre_tool_texts: set[str]) -> bool:
    text = report.strip()
    if not text:
        return True
    if text in pre_tool_texts:
        return True
    return len(text) < _SHORT_REPORT_CHARS and "#" not in text


def _cleanup_presence(path: Path) -> tuple[bool, list[str]]:
    """Whether cleanup observed a fault state, and the faults it read absent."""
    recorded = False
    absent: list[str] = []
    for row in iter_jsonl_dicts(path):
        if row.get("event") != "fault_presence_recheck":
            continue
        data = as_dict(row.get("data"))
        if data.get("phase") != "before_cleanup":
            continue
        state = data.get("result")
        if state not in {"present", "absent"}:
            continue
        recorded = True
        if state == "absent":
            absent.append(str(data.get("fault") or "unknown"))
    return recorded, absent


def detect_trial_validity(
    session_dir: Path,
    *,
    run_meta: dict[str, Any] | None = None,
    score_status: str | None = None,
) -> TrialValidity:
    """Detect run-validity flags for one trial directory."""
    session_dir = Path(session_dir)
    meta = (
        run_meta
        if run_meta is not None
        else read_optional_artifact(session_dir / "run.json")
    )
    max_tokens = _int(meta.get("max_tokens"))
    result = TrialValidity()
    flags = result.flags

    submission = read_optional_artifact(session_dir / "submission.json")
    if not isinstance(submission.get("root_causes"), list):
        flags.append(NO_SUBMISSION)

    messages = session_dir / "messages.jsonl"
    trace = _read_trace(messages, max_tokens) if messages.is_file() else _TraceFacts()
    if not trace.has_activity:
        flags.append(EMPTY_TRACE)

    report = trace.frozen_report
    if report is None:
        report = submission.get("diagnosis_report")
    if not isinstance(report, str) or _report_is_empty(report, trace.pre_tool_texts):
        flags.append(EMPTY_REPORT)

    truncated = sorted(p for p, hit in trace.last_turn_truncated.items() if hit)
    if truncated:
        flags.append(TRUNCATED_FINAL_TURN)
        result.details["truncated_phases"] = truncated

    if trace.max_steps:
        flags.append(MAX_STEPS_EXHAUSTED)
        result.details["max_steps_wrapup_report"] = EMPTY_REPORT not in flags

    recorded, absent = _cleanup_presence(session_dir / "nika.jsonl")
    if absent:
        flags.append(FAULT_ABSENT_AT_CLEANUP)
        result.details["absent_faults"] = absent
    truth = read_optional_artifact(session_dir / "ground_truth.json")
    if not recorded and truth.get("is_anomaly"):
        result.details["fault_presence"] = "unverified"

    status = score_status or meta.get("score_status")
    failed_start = (
        meta.get("status") in _FAILED_STATUSES
        or not (session_dir / "ground_truth.json").is_file()
    )
    if status == INFRA_ERROR or failed_start:
        flags.append(INFRA_ERROR)

    flags.sort(key=VALIDITY_FLAGS.index)
    return result


def count_validity_flags(flag_lists: Iterable[Iterable[str]]) -> dict[str, int]:
    """Per-flag trial counts, omitting flags that never fired."""
    counts: Counter[str] = Counter()
    for flags in flag_lists:
        counts.update(set(flags))
    return {flag: counts[flag] for flag in VALIDITY_FLAGS if counts[flag]}


def validity_rates(counts: dict[str, int], n_trials: int) -> dict[str, float]:
    denom = max(n_trials, 1)
    return {flag: count / denom for flag, count in counts.items()}


def validity_findings(
    counts: dict[str, int],
    n_trials: int,
    *,
    max_harness_rate: float = DEFAULT_MAX_HARNESS_RATE,
) -> tuple[list[str], list[str]]:
    """Group validity flags into blocking errors and warnings."""
    errors: list[str] = []
    warnings: list[str] = []
    rates = validity_rates(counts, n_trials)
    for flag, count in counts.items():
        message = f"{count}/{n_trials} trials flagged {flag} ({rates[flag]:.1%})"
        if count and flag == EMPTY_TRACE:
            errors.append(message)
        elif flag in HARNESS_FLAGS and rates[flag] > max_harness_rate:
            errors.append(f"{message}; exceeds harness limit {max_harness_rate:.1%}")
        else:
            warnings.append(message)
    return errors, warnings
