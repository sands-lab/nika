"""Unit tests for shared physical-line JSONL reading and harness event helpers."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from nika.utils.trace_events import (
    decode_json_record,
    decode_jsonl_bytes,
    extract_text,
    format_event_timestamp,
    iter_jsonl_dicts,
    iter_jsonl_records,
    iter_physical_lines,
    parse_event_timestamp,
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
