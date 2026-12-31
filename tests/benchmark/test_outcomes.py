"""Tests for counted vs retryable trial failure outcomes."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from nika.benchmark_engine.protocol import EngineError
from nika.workflows.benchmark.outcomes import (
    case_timeout_endpoint_dominated,
    classify_trial_failure,
    is_endpoint_exception,
)
from nika.workflows.benchmark.trials import (
    expand_trials,
    heal_trial_outcome,
    is_finalized_failure,
    is_valid_trial,
    scan_trials,
)
from tests.benchmark.trial_helpers import ROW_A, run_offline_trial

pytestmark = pytest.mark.unit


_START = datetime(2026, 9, 23, 22, tzinfo=UTC)
_MISSING = "Agent completed without writing required submission: /tmp/x/submission.json"
_CLI_EXIT = "ERROR: diagnosis phase exited with code 1."


def _write_jsonl(path: Path, events: Iterable[dict]) -> None:
    path.write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
        encoding="utf-8",
    )


def _write_agent_start(session_dir: Path) -> None:
    _write_jsonl(
        session_dir / "nika.jsonl",
        [{"timestamp": _START.isoformat(), "event": "agent_start"}],
    )


@pytest.fixture
def classify(tmp_path: Path):
    """Classify one failure after agent_start against a fresh message trace."""
    _write_agent_start(tmp_path)

    def run(error: BaseException, *events: dict, until: datetime | None = None):
        _write_jsonl(tmp_path / "messages.jsonl", events)
        return classify_trial_failure(error, session_dir=tmp_path, until=until)

    return run


def _chained(exc: Exception, cause: Exception) -> Exception:
    exc.__cause__ = cause
    return exc


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (RuntimeError(_MISSING), "agent_failed"),
        (
            RuntimeError(
                "[t01] case exceeded --case-timeout (2400s) and was killed. "
                "Its lab may be leaked — check `nika session ps`."
            ),
            "agent_failed",
        ),
        (ConnectionError("Connection refused"), "endpoint_failed"),
        (
            RuntimeError("Error code: 502 — Bad Gateway from vLLM endpoint"),
            "endpoint_failed",
        ),
        (RuntimeError("unexpected failure"), "infra_failed"),
    ],
    ids=["missing-submission", "case-timeout", "refused", "http-502", "unknown"],
)
def test_failure_without_session_evidence(error, outcome):
    assert classify_trial_failure(error) == outcome


@pytest.mark.parametrize(
    ("agent_started", "event", "outcome"),
    [
        (False, "tool_start", "infra_failed"),
        (True, "subprocess_start", "infra_failed"),
        (True, "subprocess_stall", "endpoint_failed"),
        (True, "tool_start", "agent_failed"),
    ],
    ids=["no-start", "no-turn", "stalled", "tool"],
)
def test_missing_submission_uses_session_evidence(
    tmp_path: Path, agent_started: bool, event: str, outcome: str
) -> None:
    if agent_started:
        _write_agent_start(tmp_path)
    _write_jsonl(tmp_path / "messages.jsonl", [{"event": event}])
    err = RuntimeError(_MISSING)
    assert classify_trial_failure(err, session_dir=tmp_path) == outcome


def _timeline(events):
    return [
        {
            "timestamp": (_START + timedelta(seconds=seconds)).isoformat(),
            "event": event,
            "phase": "diagnosis",
        }
        for seconds, event in events
    ]


@pytest.mark.parametrize(
    ("events", "elapsed", "timeout", "outcome"),
    [
        (
            [
                (0, "llm_start"),
                (30, "llm_end"),
                (40, "tool_start"),
                (2000, "tool_end"),
            ],
            2000,
            2400,
            "agent_failed",
        ),
        (
            [(1, "llm_start"), (1800, "llm_end"), (1801, "llm_start")],
            2400,
            2400,
            "endpoint_failed",
        ),
        (
            [(0, "llm_start"), (2000, "llm_end"), (2001, "tool_start")],
            2400,
            2400,
            "agent_failed",
        ),
        ([(500, "llm_start")], 2500, 2500, "endpoint_failed"),
        (
            [(0, "tool_start"), (1000, "tool_end"), (1000, "llm_start")],
            2500,
            2500,
            "agent_failed",
        ),
    ],
    ids=[
        "tool-heavy",
        "waiting-on-model",
        "model-heavy-killed-in-tool",
        "exactly-80-percent",
        "model-below-threshold",
    ],
)
def test_timeout_depends_on_duration_and_inflight_call(
    tmp_path: Path, events, elapsed, timeout, outcome
) -> None:
    _write_agent_start(tmp_path)
    _write_jsonl(tmp_path / "messages.jsonl", _timeline(events))
    until = _START + timedelta(seconds=elapsed)
    err = RuntimeError(
        f"[t01] case exceeded --case-timeout ({timeout}s) and was killed."
    )
    assert case_timeout_endpoint_dominated(tmp_path, until=until) is (
        outcome == "endpoint_failed"
    )
    assert classify_trial_failure(err, session_dir=tmp_path, until=until) == outcome


def test_nested_failure_priority():
    nested = ExceptionGroup(
        "TaskGroup", [ConnectionError("All connection attempts failed")]
    )
    assert is_endpoint_exception(nested)
    assert classify_trial_failure(nested) == "endpoint_failed"

    # Deeply wrapped engine outcomes take precedence over transport errors.
    error = EngineError("engine failure", outcome="infra_failed")
    for _ in range(1200):
        error = _chained(RuntimeError("wrapped"), error)
    group = ExceptionGroup("TaskGroup", [nested, error])
    assert classify_trial_failure(group) == "infra_failed"
    nested.__context__ = nested
    assert classify_trial_failure(nested) == "endpoint_failed"


def test_failure_before_agent_turn(tmp_path):
    err = RuntimeError("NIKA_MCP_GATEWAY_AGENT_URL was not set for sandbox execution")
    assert classify_trial_failure(err, session_dir=tmp_path) == "infra_failed"
    _write_agent_start(tmp_path)
    _write_jsonl(tmp_path / "messages.jsonl", _timeline([(0, "subprocess_start")]))
    assert classify_trial_failure(err, session_dir=tmp_path) == "infra_failed"
    timeout = RuntimeError("[t01] case exceeded --case-timeout (2400s)")
    assert classify_trial_failure(timeout, session_dir=tmp_path) == "infra_failed"
    assert (
        classify_trial_failure(
            ConnectionError("Connection refused"), session_dir=tmp_path
        )
        == "endpoint_failed"
    )


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("MCP gateway rejected the session"),
        ConnectionError("MCP gateway: connection refused"),
        RuntimeError("Agent runner (diagnosis) exited with code 1:\nconnection closed"),
    ],
    ids=["gateway", "refused", "disconnected"],
)
def test_gateway_or_sandbox_failure_after_agent_turn(classify, error):
    assert classify(error, *_timeline([(0, "assistant")])) == "infra_failed"


@pytest.mark.parametrize(
    ("message", "outcome"),
    [
        (
            "ERROR: diagnosis phase exited with code 1. stderr: bad config",
            "agent_failed",
        ),
        (
            "Agent runner (diagnosis) exited with code 1:\nAgent runner failed: bad config",
            "agent_failed",
        ),
        (
            "ERROR: diagnosis phase exited with code -9. stderr: killed",
            "infra_failed",
        ),
        ("Agent runner (diagnosis) exited with code 137:\nKilled", "infra_failed"),
        (
            "Agent runner (diagnosis) exited with code 1:\nAgent runner failed: ERROR: diagnosis phase exited with code 137.",
            "infra_failed",
        ),
    ],
    ids=["cli", "runner", "killed", "signal", "nested-signal"],
)
def test_agent_process_exit(classify, message, outcome):
    assert classify(RuntimeError(message), {"event": "tool_start"}) == outcome


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RuntimeError("ERROR: Prompt is too long"), "agent_failed"),
        (
            _chained(
                RuntimeError("diagnosis failed"),
                ValueError(
                    "Error code: 400 - {'error': {'code': 'context_length_exceeded'}}"
                ),
            ),
            "agent_failed",
        ),
        (
            RuntimeError(
                "This model's maximum context length is 32768 tokens. However, you requested 33792 tokens (32768 in the messages, 1024 in the completion)."
            ),
            "agent_failed",
        ),
        (
            RuntimeError(
                "This model's maximum context length is 8192 tokens. However, you requested 8292 tokens (100 in the messages, 8192 in the completion)."
            ),
            "infra_failed",
        ),
        (
            RuntimeError(
                "'max_tokens' or 'max_completion_tokens' is too large: 16384. This model's maximum context length is 8192 tokens and your request has 100 input tokens (16384 > 8192 - 100)."
            ),
            "infra_failed",
        ),
    ],
    ids=[
        "claude",
        "openai",
        "message-overflow",
        "budget-equals-window",
        "budget-exceeds-window",
    ],
)
def test_context_overflow_distinguishes_operator_budget(classify, error, expected):
    assert classify(error, {"event": "llm_end"}) == expected


def test_agent_turn_survives_malformed_lines_and_unicode_separators(
    tmp_path: Path,
) -> None:
    _write_agent_start(tmp_path)
    # Ignore invalid records. NEL/LS inside a JSON string are data.
    lines = [
        '{"event":[]}',
        '{"event":"system","claude_event":{"subtype":"api_retry","attempt":2,"max_retries":2,"error_status":[]}}',
        '{"event":"result","claude_event":{"terminal_reason":"api_error","api_error_status":{}}}',
        "[" * 10_000 + "]" * 10_000,
        "1" * 5001,
        '{"event":"assistant","text":"a\x85b\u2028c"}',
    ]
    (tmp_path / "messages.jsonl").write_text("\n".join(lines), encoding="utf-8")
    err = RuntimeError(_CLI_EXIT)
    assert classify_trial_failure(err, session_dir=tmp_path) == "agent_failed"


@pytest.mark.parametrize(
    ("error", "in_call"),
    [
        (RuntimeError("[t01] trial worker exited with code -15"), "endpoint_failed"),
        (RuntimeError("[t01] trial worker exited with code 143"), "endpoint_failed"),
        (
            RuntimeError("[t01] trial worker exited with code -9: connection refused"),
            "endpoint_failed",
        ),
        (SystemExit(143), "endpoint_failed"),
        (RuntimeError("[t01] trial worker exited with code 1"), "infra_failed"),
        (RuntimeError("trial worker exited with code " + "4" * 5000), "infra_failed"),
    ],
    ids=[
        "signal",
        "shell-status",
        "killed",
        "system-exit",
        "unknown-crash",
        "invalid-code",
    ],
)
def test_worker_exit_in_model_call_or_tool(classify, error, in_call):
    events = _timeline(
        [
            (0, "llm_start"),
            (5, "llm_end"),
            (6, "tool_start"),
            (7, "tool_end"),
            (8, "llm_start"),
        ]
    )
    assert classify(error, *events) == in_call
    assert classify(error, *events[:3]) == "infra_failed"


def test_codex_stall_checks_tool_in_flight(classify):
    err = RuntimeError(_MISSING)
    thread = {"event": "thread.started"}
    tool = {"event": "tool_start"}
    diagnosis = [thread, tool, {"event": "tool_end"}]
    stall = {"event": "subprocess_stall", "stall_s": 300, "reconnect_failure": False}
    assert (
        classify(err, *diagnosis, tool, {"event": "tool_error"}, stall)
        == "endpoint_failed"
    )
    assert classify(err, *diagnosis, thread, stall) == "endpoint_failed"
    assert classify(err, *diagnosis, tool, stall) == "agent_failed"
    assert (
        classify(err, *diagnosis, tool, dict(stall, reconnect_failure=True))
        == "endpoint_failed"
    )


def test_codex_exit_requires_agent_activity(classify):
    def turn_failed(message):
        return {
            "event": "turn.failed",
            "codex_event": {"type": "turn.failed", "error": {"message": message}},
        }

    err = RuntimeError(_CLI_EXIT)
    errors = [
        {"event": name, "codex_event": {"item": {"type": "error"}}}
        for name in ("item.started", "item.completed")
    ]
    reasoning = {
        "event": "item.completed",
        "codex_event": {"item": {"type": "reasoning"}},
    }
    tool = {"event": "tool_start"}
    unavailable = turn_failed(
        "unexpected status 503 Service Unavailable: No healthy backend"
    )
    rejected = turn_failed("unexpected status 400 Bad Request")
    assert classify(err, *errors) == "infra_failed"
    assert classify(err, reasoning, *errors) == "agent_failed"
    assert classify(err, tool, {"event": "tool_end"}, unavailable) == "endpoint_failed"
    assert classify(err, tool, rejected) == "agent_failed"


def _reply(*blocks: dict, model="m"):
    return {
        "event": "assistant",
        "claude_event": {"message": {"model": model, "content": list(blocks)}},
    }


def test_claude_exit_requires_agent_activity(classify):
    def result(status):
        return {
            "event": "result",
            "claude_event": {
                "subtype": "success",
                "is_error": True,
                "terminal_reason": "api_error",
                "api_error_status": status,
                "result": "API Error: The response stopped arriving.",
            },
        }

    reply, synthetic = _reply(), _reply(model="<synthetic>")
    err = RuntimeError(_CLI_EXIT)
    assert classify(err, synthetic) == "infra_failed"
    assert classify(err, reply, synthetic) == "agent_failed"
    assert classify(err, synthetic, result(503)) == "endpoint_failed"
    assert classify(err, reply, result(None)) == "endpoint_failed"
    assert classify(err, reply, result(400)) == "agent_failed"


def test_claude_phantom_tool_use_result(classify):
    def result(stop_reason="tool_use", text=""):
        return {
            "event": "result",
            "claude_event": {
                "subtype": "success",
                "is_error": False,
                "terminal_reason": "completed",
                "stop_reason": stop_reason,
                "result": text,
            },
        }

    thinking = _reply({"type": "thinking", "thinking": "let me check"})
    tool = _reply({"type": "tool_use", "id": "t", "name": "exec", "input": {}})
    err = RuntimeError("ERROR: diagnosis phase produced no output")
    assert classify(err, thinking, result()) == "endpoint_failed"
    assert classify(err, tool, result()) == "agent_failed"
    assert classify(err, thinking, result("end_turn")) == "agent_failed"
    assert classify(err, thinking, result(text="done")) == "agent_failed"
    # A tool result or a new Claude phase consumes the pending tool request.
    user = {
        "event": "user",
        "claude_event": {
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t"}]}
        },
    }
    init = {"event": "system", "claude_event": {"subtype": "init"}}
    assert classify(err, tool, user, result()) == "endpoint_failed"
    assert (
        classify(err, tool, result("end_turn", "report"), init, result())
        == "endpoint_failed"
    )


def test_claude_timeout_mid_model_call(classify):
    def at(minute, event):
        return {**event, "timestamp": (_START + timedelta(minutes=minute)).isoformat()}

    prompt = at(0, {"event": "prompt"})
    tool = _reply({"type": "tool_use"})
    user = {"event": "user", "claude_event": {"type": "user"}}
    thinking = _reply({"type": "thinking"})
    turns = [prompt, at(50, tool), at(51, user), at(100, tool), at(101, user)]
    err = RuntimeError("agent run exceeded agent.timeout_sec (7200s)")
    kill = _START + timedelta(minutes=120)
    assert classify(err, *turns, until=kill) == "endpoint_failed"
    assert classify(err, *turns, at(110, thinking), until=kill) == "endpoint_failed"
    assert classify(err, *turns, at(110, tool), until=kill) == "agent_failed"
    assert (
        classify(err, prompt, at(5, tool), at(100, user), until=kill) == "agent_failed"
    )


def test_claude_retry_exhaustion_and_recovery(classify):
    def retry(attempt, status=503):
        return {
            "event": "system",
            "claude_event": {
                "subtype": "api_retry",
                "attempt": attempt,
                "max_retries": 10,
                "error_status": status,
            },
        }

    reply = _reply(model="Qwen3.8-27B-FP8")
    err = RuntimeError(_CLI_EXIT)
    gave_up = [reply, retry(9), retry(10), _reply(model="<synthetic>")]
    assert classify(err, *gave_up) == "endpoint_failed"
    assert classify(err, *gave_up, reply) == "agent_failed"
    assert classify(err, reply, retry(9)) == "agent_failed"
    assert classify(err, reply, retry(10, 400)) == "agent_failed"


@pytest.mark.parametrize(
    ("error", "after_turn", "schedule", "outcome"),
    [
        (ConnectionError("Connection refused"), False, None, "endpoint_failed"),
        (
            RuntimeError("Docker Sandboxes CLI (sbx) is not available."),
            False,
            None,
            "infra_failed",
        ),
        (
            ValueError("frontend could not serialize the trial"),
            True,
            None,
            "infra_failed",
        ),
        *[
            (RuntimeError("model request stalled"), False, raw, "infra_failed")
            for raw in (b"[]", b"\xff", b"[" * 12000 + b"]" * 12000)
        ],
    ],
    ids=[
        "endpoint",
        "sandbox",
        "frontend-after-turn",
        "list",
        "invalid-encoding",
        "nested",
    ],
)
def test_retryable_failure_preserves_error_and_resumes(
    tmp_path, error, after_turn, schedule, outcome
):
    def agent(path):
        if schedule is not None:
            (path / "schedule-status.json").write_bytes(schedule)
            _write_jsonl(path / "messages.jsonl", [{"event": "subprocess_stall"}])
        elif after_turn:
            _write_agent_start(path)
            _write_jsonl(path / "messages.jsonl", [{"event": "tool_start"}])
        raise error

    with pytest.raises(type(error)) as failure:
        run_offline_trial(tmp_path, agent)
    assert str(failure.value) == str(error)
    path = next((tmp_path / "run" / "trials").iterdir())
    meta = json.loads((path / "run.json").read_text())
    assert not is_valid_trial(path) and is_finalized_failure(path)
    assert meta["outcome"] == outcome and meta["status"] == "error"
    assert meta["agent_error"] == str(error)
    if outcome == "infra_failed":
        assert meta["score_status"] == "infra_error"
    assert not (path / "eval_metrics.json").exists()

    # Use the actual failed trial and its recorded session ID for resume.
    assert heal_trial_outcome(path) is False
    trials = expand_trials([ROW_A], n_trials=1)
    with patch("nika.workflows.benchmark.trials.cleanup_benchmark_session") as cleanup:
        assert scan_trials(trials=trials, result_dir=tmp_path / "run", resume=True) == (
            1,
            [0],
        )
    cleanup.assert_called_once_with(meta["session_id"], path)


def test_valid_submission_then_timeout_is_success(tmp_path: Path) -> None:
    """Worker and resume heal agree: a submission means the agent finished."""

    def agent(session_path: Path) -> None:
        (session_path / "submission.json").write_text(
            json.dumps({"is_anomaly": True, "root_causes": []}), encoding="utf-8"
        )
        raise RuntimeError("agent run exceeded agent.timeout_sec (1800s)")

    _, session_path = run_offline_trial(tmp_path, agent)
    assert is_valid_trial(session_path)
    run_meta = json.loads((session_path / "run.json").read_text(encoding="utf-8"))
    assert run_meta["outcome"] == "success"
    assert "timeout_sec" in run_meta["agent_error"]
    assert run_meta["end_time"]
