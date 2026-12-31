"""Inspect trace adapters, timeline ordering and model request timing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nika.inspect.adapters import (
    adapt_agent_event,
    adapt_nika_event,
    llm_request_durations,
    load_agent_events,
    load_nika_events,
)
from nika.inspect.models import CanonicalTraceEvent
from nika.inspect.timeline import merge_timelines
from tests.nika.inspect.artifacts import (
    claude_reply,
    trace_row,
    write_json,
    write_jsonl,
)

pytestmark = pytest.mark.unit


def _agent(index: int, event: str, **fields) -> CanonicalTraceEvent:
    return adapt_agent_event(trace_row(index, event, **fields), index=index)


def _claude_block(
    index: int, event: str, block: dict, **message
) -> CanonicalTraceEvent:
    return _agent(
        index,
        event,
        phase="diagnosis",
        claude_event={"type": event, "message": {"content": [block], **message}},
    )


def test_tool_events_preserve_plain_text_and_decode_json():
    for name, args, result in [
        ("exec", "vtysh -c 'show ip bgp'", "BGP table"),
        (
            "run_pingmesh_snapshot",
            {"count": 2, "targets": ["dhcp_server"]},
            {"endpoints": {"dhcp_server": "10.0.0.1"}},
        ),
    ]:
        tool = dict(phase="diagnosis", tool={"name": name}, tool_call_id="t1")
        start = _agent(
            0,
            "tool_start",
            input=args if isinstance(args, str) else json.dumps(args),
            **tool,
        )
        end = _agent(
            1,
            "tool_end",
            output=result if isinstance(result, str) else json.dumps(result),
            **tool,
        )
        assert (start.source, start.kind, end.kind) == (
            "agent",
            "tool_call",
            "tool_result",
        )
        assert start.tool.name == name
        assert start.tool.input == args
        assert end.tool.output == result


def test_llm_retry_and_end_error_are_llm_kind() -> None:
    retry = _agent(
        0,
        "llm_retry",
        phase="diagnosis",
        error="Request timed out.",
        failed_attempt=1,
        next_attempt=2,
        max_retries=2,
        run_id="r1",
    )
    assert retry.kind == "llm"
    assert retry.event == "llm_retry"
    assert "timed out" in retry.summary.lower()

    err = _agent(
        1, "llm_end_error", phase="diagnosis", error="APITimeoutError", run_id="r1"
    )
    assert err.kind == "llm"
    assert err.event == "llm_end_error"


def test_codex_mcp_item_without_tool_start_keeps_arguments() -> None:
    start = _agent(
        0,
        "item.started",
        codex_event={
            "item": {
                "type": "mcp_tool_call",
                "tool": "run_pingmesh_snapshot",
                "arguments": {"count": 2, "targets": ["a"]},
            }
        },
    )
    assert start.kind == "tool_call"
    assert start.tool is not None
    assert start.tool.name == "run_pingmesh_snapshot"
    assert start.tool.input == {"count": 2, "targets": ["a"]}


def test_load_agent_events_keeps_tool_and_message_rows(tmp_path: Path) -> None:
    tool = {"name": "run_pingmesh_snapshot"}
    rows = [
        trace_row(0, "tool_start", tool=tool, input='{"count": 1}'),
        trace_row(1, "tool_end", tool=tool, output='{"ok": true}'),
        trace_row(
            2,
            "item.completed",
            codex_event={"item": {"type": "agent_message", "text": "hello"}},
        ),
        trace_row(
            3,
            "item.completed",
            codex_event={"item": {"type": "reasoning", "text": "thinking"}},
        ),
    ]
    write_jsonl(tmp_path / "messages.jsonl", rows)
    events = load_agent_events(tmp_path)
    assert [e.event for e in events] == [
        "tool_start",
        "tool_end",
        "item.completed",
        "item.completed",
    ]
    assert events[0].tool is not None
    assert events[0].tool.input == {"count": 1}
    assert events[1].tool is not None
    assert events[1].tool.output == {"ok": True}
    assert events[2].kind == "llm"
    assert events[3].kind == "llm"
    assert events[3].title == "reasoning"


def test_codex_error_summarizes_without_embedded_transcript() -> None:
    """Provider errors that echo the full chat must not blow up the timeline."""
    messages = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "x" * 200}],
        }
        for _ in range(50)
    ]
    inner = (
        "197 validation errors:\n"
        "  {'type': 'string_type', 'loc': ('body', 'input', 'str'), "
        "'msg': 'Input should be a valid string', 'input': " + repr(messages) + "}"
    )
    blob = json.dumps({"error": {"message": inner, "type": "invalid_request_error"}})
    assert len(blob) > 5_000

    event = _agent(
        0,
        "error",
        phase="diagnosis",
        codex_event={"type": "error", "message": blob},
    )
    assert event.event == "error"
    assert "197 validation errors" in event.summary
    assert "Input should be a valid string" in event.summary
    assert "input_text" not in event.summary
    raw_msg = (event.raw.get("codex_event") or {}).get("message")
    assert isinstance(raw_msg, str)
    assert len(raw_msg) < len(blob)
    assert "chars total]" in raw_msg

    failed = _agent(
        1,
        "turn.failed",
        phase="diagnosis",
        codex_event={"type": "turn.failed", "error": {"message": blob}},
    )
    assert failed.event == "turn.failed"
    assert "Input should be a valid string" in failed.summary


def test_codex_turn_failed_is_llm_kind() -> None:
    started = _agent(
        0, "turn.started", phase="diagnosis", codex_event={"type": "turn.started"}
    )
    assert started.kind == "llm"
    assert started.event == "turn.started"

    failed = _agent(
        1,
        "turn.failed",
        phase="diagnosis",
        codex_event={
            "type": "turn.failed",
            "error": {"message": "stream disconnected before completion"},
        },
    )
    assert failed.kind == "llm"
    assert failed.event == "turn.failed"
    assert "stream disconnected" in failed.summary


def test_codex_bookkeeping_and_reconnect_are_system() -> None:
    for name, payload, title, detail in [
        ("mcp_config", {}, "mcp_config", ""),
        ("subprocess_start", {}, "subprocess_start", ""),
        ("thread.started", {}, "thread started", ""),
        (
            "item.completed",
            {
                "item": {
                    "type": "error",
                    "message": "Model metadata for qwen-local not found.",
                }
            },
            "warning",
            "qwen-local",
        ),
        (
            "error",
            {"type": "error", "message": "Reconnecting... 1/5 (stream disconnected)"},
            "error",
            "Reconnecting",
        ),
    ]:
        event = _agent(0, name, phase="diagnosis", codex_event=payload)
        assert (event.kind, event.title) == ("system", title), name
        if detail:
            assert detail in event.summary

    sub = _agent(
        2,
        "subprocess_error",
        phase="diagnosis",
        returncode=1,
        stderr="Reading additional input from stdin...\n2026-01-01T12:00:02Z ERROR codex_core::tools::router: error=unsupported call: frr_show_ip_route\n",
    )
    assert sub.kind == "system"
    assert sub.title == "subprocess_error"
    assert "unsupported call: frr_show_ip_route" in sub.summary
    assert "Reading additional input" not in sub.summary


def test_claude_stream_json_tool_and_text() -> None:
    text = _claude_block(
        0,
        "assistant",
        {"type": "text", "text": "Checking link state"},
        model="claude-test",
    )
    assert text.kind == "llm"
    assert "Checking link state" in text.summary

    args = {"host_name": "s1", "intf_name": "eth0"}
    name = "mcp__kathara__ethtool"
    start = _claude_block(
        1,
        "assistant",
        {"type": "tool_use", "id": "call_1", "name": name, "input": args},
    )
    assert start.kind == "tool_call"
    assert (start.tool.name, start.tool.tool_call_id, start.tool.input) == (
        name,
        "call_1",
        args,
    )
    for call, output, kind in [
        ("call_1", "Link detected: no", "tool_result"),
        ("call_2", "NIKA access denied", "tool_error"),
    ]:
        block = {"type": "tool_result", "tool_use_id": call, "content": output}
        if kind == "tool_error":
            block["is_error"] = True
        result = _claude_block(2, "user", block, role="user")
        assert result.kind == kind
        assert result.tool.tool_call_id == call
        assert result.tool.output == output
        if kind == "tool_error":
            assert result.tool.error == output


def test_claude_string_message_tool_result() -> None:
    """Claude sometimes logs tool errors as a string message + tool_use_result."""
    end = _agent(
        0,
        "user",
        phase="diagnosis",
        claude_event={
            "type": "user",
            "message": "Error executing tool frr_show_ip_route: Session 'x' is not running.",
            "parent_tool_use_id": None,
            "tool_use_result": "Error: Error executing tool frr_show_ip_route: Session 'x' is not running.",
        },
        timestamp="2026-09-21T15:47:41.860823+00:00",
    )
    assert end.kind == "tool_error"
    assert end.tool is not None
    assert end.tool.output is not None
    assert "frr_show_ip_route" in str(end.tool.output)
    assert end.tool.error is not None


def test_claude_request_duration_spans_response_blocks(tmp_path: Path) -> None:
    init = trace_row(
        0,
        "system",
        phase="diagnosis",
        claude_event={"type": "system", "subtype": "init"},
    )
    thinking = {"type": "thinking", "thinking": "plan"}
    text = {"type": "text", "text": "done"}
    tool = {"type": "tool_use", "id": "t", "name": "ping", "input": {}}
    result = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "t"}]},
    }
    path = tmp_path / "messages.jsonl"
    # Multiple blocks of one response count as one request.
    write_jsonl(
        path, [init, claude_reply(3, "m1", thinking), claude_reply(5, "m1", text)]
    )
    assert llm_request_durations(load_agent_events(tmp_path)) == [5000]
    write_jsonl(
        path,
        [
            init,
            claude_reply(3, "m1", thinking),
            claude_reply(5, "m1", tool),
            trace_row(6, "user", phase="diagnosis", claude_event=result),
            claude_reply(7, "m1", tool),
            trace_row(10, "user", phase="diagnosis", claude_event=result),
            claude_reply(12, "m2", tool),
            trace_row(13, "user", phase="diagnosis", claude_event=result),
            claude_reply(14, "m3", text),
        ],
    )
    events = load_agent_events(tmp_path)
    durations = {e.id: e.duration_ms for e in events if e.duration_ms}
    # m1: init 12:00:00 → last block 12:00:07; m2 has no llm row;
    # m3: tool result 12:00:13 → 12:00:14.
    assert durations == {"agent-1": 7000.0, "agent-8": 1000.0}
    # Each block starts where the previous block of its response ended.
    starts = {e.id: e.start_timestamp for e in events if e.start_timestamp}
    assert starts == {
        "agent-1": "2026-01-01T12:00:00+00:00",
        "agent-2": "2026-01-01T12:00:03+00:00",
        "agent-4": "2026-01-01T12:00:05+00:00",
        "agent-6": "2026-01-01T12:00:10+00:00",
        "agent-8": "2026-01-01T12:00:13+00:00",
    }


def test_phase_prompt_is_first_llm_turn_input(tmp_path: Path) -> None:
    prompts = {p: f"{p} instructions\n\nTask: " + "x" * 5000 for p in "abcd"}
    tool_use = {
        "event": "assistant",
        "claude_event": {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "ping"}]},
        },
    }
    rows: list[dict] = []
    for phase, prompt in prompts.items():
        rows.append({"phase": phase, "event": "prompt", "text": prompt})
        if phase == "b":
            continue  # failed before reaching the model
        if phase == "c":
            rows.append({"phase": phase, **tool_use})
        rows += [
            {"phase": phase, "event": "llm_start"},
            {"phase": phase, "event": "llm_end", "text": "ok"},
        ]
    write_jsonl(tmp_path / "messages.jsonl", rows)

    events = load_agent_events(tmp_path)
    assert events[0].kind == "system"
    # Full prompt (not slimmed) on the phase's first model output, and
    # only when that output is an LLM turn of the same phase.
    assert {e.id: e.raw["prompt"] for e in events if "prompt" in e.raw} == {
        "agent-1": prompts["a"],
        "agent-9": prompts["d"],
    }


def test_nika_lifecycle_event() -> None:
    event = adapt_nika_event(
        {
            "timestamp": "2026-01-01T12:00:00",
            "event": "failure_injected",
            "message": "done",
            "duration_ms": "NaN",
            "data": {"problem": "mtu_mismatch"},
        },
        index=0,
    )
    assert event.source == "nika"
    assert event.kind == "lifecycle"
    # Ledger row reads exactly like the CLI line; data stays in raw.
    assert event.duration_ms is None
    assert event.title == "failure_injected"
    assert event.summary == "done"
    assert event.raw["data"] == {"problem": "mtu_mismatch"}


def test_nika_progress_runs_fold_into_one_row(tmp_path: Path) -> None:
    rows = [
        ("env_preload_progress", "importing images on node0", "12:00:00"),
        ("env_preload_progress", "importing images on node1", "12:00:30"),
        ("env_preload_progress", "preload complete", "12:01:30"),
        ("env_start", "Started network environment", "12:02:00"),
    ]
    write_jsonl(
        tmp_path / "nika.jsonl",
        [
            {
                "timestamp": f"2026-01-01T{ts}",
                "level": "INFO",
                "event": event,
                "message": message,
            }
            for event, message, ts in rows
        ],
    )
    events = load_nika_events(tmp_path)
    assert [e.title for e in events] == ["env_preload_progress", "env_start"]
    progress = events[0]
    assert progress.summary == "preload complete"
    assert progress.duration_ms == 90_000
    assert [step["message"] for step in progress.raw["steps"]] == [
        message for _, message, _ in rows[:3]
    ]


def test_merge_preserves_source_order_for_ties_and_undated_events():
    def row(source, index, stamp):
        return CanonicalTraceEvent(
            id=f"{source}-{index}",
            timestamp=stamp,
            source=source,
            kind="lifecycle",
            title="event",
        )

    t = "2026-01-01T12:01:"
    nika = [
        row("nika", 0, t + "08"),
        row("nika", 1, None),
        row("nika", 2, t + "14+00:00"),
    ]
    agent = [
        row("agent", 0, t + "12"),
        row("agent", 1, t + "08"),
        row("agent", 2, t + "15"),
        row("agent", 3, "invalid"),
    ]
    merged = merge_timelines(agent, nika)
    assert merged == [nika[0], agent[1], agent[0], nika[2], agent[2], nika[1], agent[3]]


def test_llm_request_durations_pair_retries_and_superseded_starts() -> None:
    rows = [
        # run_id pairing: 10 s request.
        (0, "llm_start", "a"),
        (10, "llm_end", "a"),
        # HTTP retry inside one run: two attempts (5 s failed, 7 s ok).
        (10, "llm_start", "b"),
        # The concurrent request ends first, without a retry.
        (14, "llm_start", "c"),
        (15, "llm_retry", "b"),
        (16, "llm_end", "c"),
        (22, "llm_end", "b"),
        # Start without an end, superseded by the next start 3 s later.
        (22, "llm_start", None),
        (25, "llm_start", None),
        (31, "llm_end", None),
        # Codex turn bookends: 4 s.
        (31, "turn.started", None),
        (35, "turn.completed", None),
        # Trailing unfinished request contributes nothing.
        (35, "llm_start", "z"),
    ]
    events = []
    for i, (second, event, run_id) in enumerate(rows):
        row = trace_row(second, event, phase="diagnosis")
        if run_id:
            row["run_id"] = run_id
        if event == "llm_retry":
            row["error"] = "timeout"
        events.append(adapt_agent_event(row, index=i))
    assert llm_request_durations(events) == [
        10_000,
        5_000,
        7_000,
        2_000,
        3_000,
        6_000,
        4_000,
    ]


def test_timeline_places_lab_host_rows_on_the_host_clock(tmp_path: Path) -> None:
    """A lab restored from a VM snapshot runs behind; its rows must not jump back."""
    from nika.inspect.timeline import build_session_timeline

    write_json(tmp_path / "run.json", {"remote_clock_offset_sec": 3600})
    nika = [
        {
            "timestamp": "2026-10-14T12:00:10+00:00",
            "event": "failure_inject_complete",
            "origin": "remote",
        },
        {"timestamp": "2026-10-14T13:00:20+00:00", "event": "agent_start"},
    ]
    messages = [
        {
            "timestamp": "2026-10-14T13:00:30+00:00",
            "phase": "diagnosis",
            "event": "agent_start",
        },
        {
            "timestamp": "2026-10-14T12:01:00+00:00",
            "phase": "diagnosis",
            "event": "diagnosis_frozen",
            "origin": "remote",
            "report": "r",
        },
    ]
    for name, rows in (("nika.jsonl", nika), ("messages.jsonl", messages)):
        write_jsonl(tmp_path / name, rows)

    timeline = build_session_timeline(tmp_path)
    order = [(e.source, e.event) for e in timeline]
    assert order.index(("nika", "failure_inject_complete")) < order.index(
        ("nika", "agent_start")
    )
    assert order[-1][1] == "diagnosis_frozen"  # 12:01 lab = 13:01 host
    assert timeline[-1].raw["lab_timestamp"] == "2026-10-14T12:01:00+00:00"
