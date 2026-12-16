"""Unit tests for shared physical-line JSONL reading and harness event helpers."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from nika.utils.trace_events import (
    claude_content_blocks,
    claude_event,
    claude_event_type,
    claude_has_tool_use,
    claude_is_synthetic,
    claude_text_parts,
    claude_tool_result,
    codex_error_message,
    codex_event,
    codex_is_error_item,
    codex_item,
    decode_json_record,
    decode_jsonl_bytes,
    event_harness,
    event_name,
    extract_text,
    format_event_timestamp,
    iter_jsonl_dicts,
    iter_jsonl_records,
    iter_physical_lines,
    parse_event_timestamp,
    split_mcp_tool_name,
    tool_name,
)

pytestmark = pytest.mark.unit


def test_physical_lines_preserve_unicode_separators_and_crlf(tmp_path: Path) -> None:
    path = tmp_path / "messages.jsonl"
    raw_bytes = (
        b"\xef\xbb\xbf"
        + '{"event":"assistant","text":"a\x85b\u2028c\u2029d"}\r\n'.encode()
        + b"{broken json\n"
        + b'["not a dict"]\n'
        + b'{"event":"llm_end","text":"ok"}\n'
    )
    path.write_bytes(raw_bytes)

    lines = list(iter_physical_lines(path))
    assert len(lines) == 4
    assert lines[0][0] == 1 and not lines[0][1].startswith("\ufeff")

    errors: list[tuple[int, str]] = []
    records = list(
        iter_jsonl_records(path, on_error=lambda no, raw: errors.append((no, raw)))
    )
    assert [(no, row["event"]) for no, _, row in records] == [
        (1, "assistant"),
        (4, "llm_end"),
    ]
    assert records[0][2]["text"] == "a\x85b\u2028c\u2029d"
    assert errors == [(2, "{broken json")]


def test_iter_jsonl_dicts_filters_require_event_and_handles_missing_file(
    tmp_path: Path,
) -> None:
    assert list(iter_jsonl_dicts(tmp_path / "missing.jsonl")) == []

    path = tmp_path / "events.jsonl"
    path.write_text(
        '{"not_an_event": 1}\n{"event": "llm_start"}\n{"event": 123}\n\n',
        encoding="utf-8",
    )
    assert len(list(iter_jsonl_dicts(path))) == 3
    assert list(iter_jsonl_dicts(path, require_event=True)) == [{"event": "llm_start"}]


def test_decode_json_record_handles_surrogates_non_finite_and_recursion() -> None:
    # Lone surrogate replaced with U+FFFD; valid pair (emoji) and literal escape kept.
    payload = r'{"bad": "\ud800", "emoji": "\ud83d\ude00", "lit": "\\ud800"}'
    decoded = decode_json_record(payload)
    assert decoded == {"bad": "\ufffd", "emoji": "😀", "lit": r"\ud800"}

    # Non-finite numbers rejected when strict_finite=True, accepted when False.
    assert decode_json_record('{"x": NaN}', strict_finite=True) is None
    assert decode_json_record('{"x": Infinity}', strict_finite=True) is None
    non_finite = decode_json_record('{"x": NaN}', strict_finite=False)
    assert isinstance(non_finite, dict) and "x" in non_finite

    # Deep recursion returns fallback instead of raising.
    deep = "[" * 20_000 + "]" * 20_000
    assert decode_json_record(deep, fallback="bad") == "bad"


def test_decode_jsonl_bytes_handles_bom_invalid_utf8_and_non_dicts() -> None:
    assert decode_jsonl_bytes(b'\xef\xbb\xbf{"event":"llm_start"}\r') == {
        "event": "llm_start"
    }
    assert decode_jsonl_bytes(b"\xff\xfe") is None
    assert decode_jsonl_bytes(b"[1, 2, 3]") is None
    assert decode_jsonl_bytes(b"   ") is None


def test_harness_classification_and_claude_helpers() -> None:
    claude_row = {
        "event": "assistant",
        "claude_event": {
            "type": "assistant",
            "message": {
                "model": "claude-sonnet",
                "content": [
                    {"type": "thinking", "thinking": "plan"},
                    {"type": "text", "text": "calling tool"},
                    {
                        "type": "tool_use",
                        "id": "call-1",
                        "name": "mcp__srv__ping",
                        "input": {"host": "r1"},
                    },
                ],
            },
        },
    }
    assert event_harness(claude_row) == "claude"
    assert claude_event(claude_row) is claude_row["claude_event"]
    assert claude_event_type(claude_row) == "assistant"
    assert claude_has_tool_use(claude_row) is True
    assert claude_is_synthetic(claude_row) is False
    blocks = claude_content_blocks(claude_row)
    assert claude_text_parts(blocks) == "plan\ncalling tool"
    assert tool_name(claude_row) == "mcp__srv__ping"
    assert split_mcp_tool_name("mcp__srv__ping") == ("srv", "ping")
    assert split_mcp_tool_name("exec_shell") == ("", "exec_shell")

    # String content wrapped only when requested.
    str_row = {"claude_event": {"type": "assistant", "message": {"content": "hi"}}}
    assert claude_content_blocks(str_row) == []
    assert claude_content_blocks(str_row, wrap_string=True) == [
        {"type": "text", "text": "hi"}
    ]

    # Synthetic Claude message.
    synthetic = {
        "event": "assistant",
        "claude_event": {"type": "assistant", "message": {"model": "<synthetic>"}},
    }
    assert claude_is_synthetic(synthetic) is True

    # Structured and alternate tool_result shapes.
    structured_res = {
        "event": "user",
        "claude_event": {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "call-1",
                        "content": "pong",
                        "is_error": False,
                    }
                ]
            },
        },
    }
    assert claude_tool_result(structured_res) == ("pong", "call-1", False)

    alt_res = {
        "event": "user",
        "claude_event": {
            "type": "user",
            "tool_use_id": "call-2",
            "tool_use_result": "Error: timeout",
        },
    }
    assert claude_tool_result(alt_res) == ("Error: timeout", "call-2", True)


def test_codex_and_langgraph_helpers() -> None:
    codex_row = {
        "event": "item.completed",
        "codex_event": {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "tool": "show_routes"},
        },
    }
    assert event_harness(codex_row) == "codex"
    assert codex_event(codex_row) is codex_row["codex_event"]
    assert codex_item(codex_row) == {"type": "mcp_tool_call", "tool": "show_routes"}
    assert tool_name(codex_row) == "show_routes"
    assert codex_is_error_item(codex_row) is False

    codex_err = {
        "event": "item.started",
        "codex_event": {
            "item": {"type": "error"},
            "error": {"message": "503 unavailable"},
        },
    }
    assert codex_is_error_item(codex_err) is True
    assert codex_error_message(codex_err) == "503 unavailable"

    lg_row = {"event": "tool_start", "tool": {"name": "exec_shell"}}
    assert event_harness(lg_row) == "langgraph"
    assert event_name(lg_row) == "tool_start"
    assert tool_name(lg_row) == "exec_shell"
    assert event_harness({"event": "custom_unknown"}) == "unknown"


def test_timestamps_and_extract_text() -> None:
    ts = parse_event_timestamp("2026-01-02T03:04:05Z")
    assert ts == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert parse_event_timestamp("2026-01-02T03:04:05") == datetime(
        2026, 1, 2, 3, 4, 5, tzinfo=UTC
    )
    assert parse_event_timestamp("not-a-date") is None

    assert format_event_timestamp("2026-01-02T03:04:05Z") == "2026-01-02T03:04:05Z"
    assert format_event_timestamp(0) == "1970-01-01T00:00:00+00:00"
    assert format_event_timestamp(True) is None

    assert extract_text([{"text": "a"}, {"content": "b"}]) == "a\nb"
    assert extract_text({"k": 1}) == json.dumps({"k": 1})
    assert extract_text(None) == ""


def test_iter_jsonl_records_strict_open_and_on_non_dict(tmp_path: Path) -> None:
    missing = tmp_path / "missing.jsonl"
    assert list(iter_jsonl_records(missing)) == []
    with pytest.raises(FileNotFoundError):
        list(iter_jsonl_records(missing, strict_open=True))

    directory = tmp_path / "as_dir.jsonl"
    directory.mkdir()
    assert list(iter_jsonl_records(directory)) == []
    with pytest.raises(OSError):
        list(iter_jsonl_records(directory, strict_open=True))

    path = tmp_path / "mixed.jsonl"
    path.write_text('{"event": "ok"}\n[1, 2]\n"scalar"\n{bad\n', encoding="utf-8")
    errors: list[tuple[int, str]] = []
    non_dicts: list[tuple[int, str, object]] = []
    rows = list(
        iter_jsonl_records(
            path,
            strict_open=True,
            on_error=lambda no, raw: errors.append((no, raw)),
            on_non_dict=lambda no, raw, val: non_dicts.append((no, raw, val)),
        )
    )
    assert [(no, row["event"]) for no, _, row in rows] == [(1, "ok")]
    assert errors == [(4, "{bad")]
    assert non_dicts == [(2, "[1, 2]", [1, 2]), (3, '"scalar"', "scalar")]
