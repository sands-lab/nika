"""Shared physical-line JSONL reader and harness event helpers for ``messages.jsonl``.

Stdlib-only leaf utility shared by Inspect, Audit, benchmark outcomes, and the
live benchmark display. Every reader preserves physical LF/CRLF record
boundaries (U+0085, U+2028, and U+2029 inside JSON strings are data, never
record separators) and handles malformed or partial lines without aborting.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")

MODEL_CALLS_FILENAME = "model_calls.jsonl"
TOOL_CALLS_FILENAME = "tool_calls.jsonl"

EXEC_TIMEOUT_MARKER = "[TIMEOUT]"
DEVICE_READ_TIMEOUT_MARKER = "NIKA_DEVICE_READ_TIMEOUT"
DEVICE_READ_TIMEOUT_MESSAGE = (
    f"{EXEC_TIMEOUT_MARKER} Device command exceeded its ten-second timeout"
)
_EXEC_TIMEOUT_OUTPUT = re.compile(
    rf"^[ \t]*{re.escape(EXEC_TIMEOUT_MARKER)} Command "
    r"(?:timed out\b|'[\s\S]*?' on '[^'\n]*' exceeded "
    r"\d+(?:\.\d+)?(?:e[+-]?\d+)?s\.[ \t\r]*$)",
    re.MULTILINE,
)


def is_timeout_output(output: str) -> bool:
    """Recognize a timeout message emitted by the runtime."""
    return bool(_EXEC_TIMEOUT_OUTPUT.search(output)) or any(
        line.strip() in {DEVICE_READ_TIMEOUT_MARKER, DEVICE_READ_TIMEOUT_MESSAGE}
        for line in output.splitlines()
    )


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


def finite_number(value: str | float) -> float:
    """Parse a JSON number and reject NaN/Infinity."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


_STRICT_DECODER = json.JSONDecoder(
    parse_float=finite_number,
    parse_constant=finite_number,
)
_PLAIN_DECODER = json.JSONDecoder()


def decode_json_record(
    text: str,
    *,
    fallback: Any = None,
    sanitize_surrogates: bool = True,
    strict_finite: bool = True,
) -> Any:
    """Decode one JSON record, returning ``fallback`` when malformed.

    When ``sanitize_surrogates`` is true, isolated UTF-16 surrogates are
    replaced with U+FFFD after decoding so valid surrogate pairs and literal
    backslashes survive intact.
    """
    decoder = _STRICT_DECODER if strict_finite else _PLAIN_DECODER
    try:
        value = decoder.decode(text)
        if sanitize_surrogates and ("\\ud" in text or "\\uD" in text):
            rendered = json.dumps(value, ensure_ascii=False)
            if _SURROGATE_RE.search(rendered):
                value = json.loads(_SURROGATE_RE.sub("\ufffd", rendered))
        return value
    except (ValueError, RecursionError):
        return fallback


def decode_jsonl_bytes(
    raw: bytes,
    *,
    sanitize_surrogates: bool = True,
    strict_finite: bool = True,
) -> dict[str, Any] | None:
    """Decode one physical UTF-8 JSONL byte record into a ``dict`` or ``None``."""
    try:
        text = raw.decode("utf-8-sig").strip()
    except ValueError:
        return None
    if not text:
        return None
    row = decode_json_record(
        text,
        sanitize_surrogates=sanitize_surrogates,
        strict_finite=strict_finite,
    )
    return row if isinstance(row, dict) else None


def iter_physical_lines(
    path: Path, *, strict_open: bool = False
) -> Iterator[tuple[int, str]]:
    """Yield ``(line_no, raw_text)`` split strictly on LF/CRLF physical lines.

    U+0085, U+2028, and U+2029 inside JSON strings are preserved intact.
    Live writers may leave partial UTF-8 sequences at EOF, which decode with
    replacement characters instead of raising. When ``strict_open`` is true,
    missing or unreadable files raise ``OSError`` instead of yielding nothing.
    """
    if strict_open:
        handle = path.open("rb")
    else:
        if not path.is_file():
            return
        try:
            handle = path.open("rb")
        except OSError:
            return
    with handle:
        for line_no, raw in enumerate(handle, start=1):
            text = raw.rstrip(b"\r\n").decode("utf-8", errors="replace")
            if line_no == 1 and text.startswith("\ufeff"):
                text = text[1:]
            yield line_no, text


def iter_jsonl_records(
    path: Path,
    *,
    sanitize_surrogates: bool = True,
    strict_finite: bool = True,
    skip_blank: bool = True,
    strict_open: bool = False,
    on_error: Callable[[int, str], None] | None = None,
    on_non_dict: Callable[[int, str, Any], None] | None = None,
) -> Iterator[tuple[int, str, dict[str, Any]]]:
    """Yield ``(line_no, raw_line, dict_row)`` for valid JSON object records.

    Malformed lines are skipped (and optionally reported to ``on_error``).
    Non-dict JSON values (e.g. arrays, scalars) are skipped unless
    ``on_non_dict`` is supplied. When ``strict_open`` is true, ``OSError`` from
    opening ``path`` propagates instead of yielding an empty stream.
    """
    sentinel = object()
    for line_no, raw in iter_physical_lines(path, strict_open=strict_open):
        stripped = raw.strip()
        if not stripped:
            if not skip_blank and on_error is not None:
                on_error(line_no, raw)
            continue
        row = decode_json_record(
            stripped,
            fallback=sentinel,
            sanitize_surrogates=sanitize_surrogates,
            strict_finite=strict_finite,
        )
        if row is sentinel:
            if on_error is not None:
                on_error(line_no, raw)
            continue
        if isinstance(row, dict):
            yield line_no, raw, row
        elif on_non_dict is not None:
            on_non_dict(line_no, raw, row)


def iter_jsonl_dicts(
    path: Path,
    *,
    require_event: bool = False,
    sanitize_surrogates: bool = True,
    strict_finite: bool = True,
) -> Iterator[dict[str, Any]]:
    """Yield decoded JSON object rows from ``path``, skipping malformed lines."""
    for _, _, row in iter_jsonl_records(
        path,
        sanitize_surrogates=sanitize_surrogates,
        strict_finite=strict_finite,
    ):
        if require_event and not isinstance(row.get("event"), str):
            continue
        yield row


# ---------------------------------------------------------------------------
# Event classification & common field extraction
# ---------------------------------------------------------------------------


def event_name(entry: dict[str, Any]) -> str:
    """Return the top-level ``event`` string, or ``""`` when absent."""
    raw = entry.get("event")
    return raw if isinstance(raw, str) else (str(raw) if raw else "")


def claude_event(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Return the nested ``claude_event`` dict when present."""
    raw = entry.get("claude_event")
    return raw if isinstance(raw, dict) else None


def codex_event(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Return the nested ``codex_event`` dict when present."""
    raw = entry.get("codex_event")
    return raw if isinstance(raw, dict) else None


def codex_item(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Return ``codex_event.item`` when it is a dict."""
    codex = codex_event(entry)
    item = codex.get("item") if codex is not None else None
    return item if isinstance(item, dict) else None


# --- Claude stream-json helpers --------------------------------------------


def claude_message(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Return ``claude_event.message`` when it is a dict."""
    claude = claude_event(entry)
    msg = claude.get("message") if claude is not None else None
    return msg if isinstance(msg, dict) else None


def claude_content_blocks(
    entry: dict[str, Any], *, wrap_string: bool = False
) -> list[dict[str, Any]]:
    """Return dict content blocks from Claude stream-json ``message.content``."""
    message = claude_message(entry)
    if message is None:
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if wrap_string else []
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def first_claude_block(
    blocks: list[dict[str, Any]], block_type: str
) -> dict[str, Any] | None:
    """Return the first Claude content block matching ``block_type``."""
    for block in blocks:
        if block.get("type") == block_type:
            return block
    return None


def claude_has_tool_use(entry: dict[str, Any]) -> bool:
    """True when a Claude assistant message contains a ``tool_use`` block."""
    return first_claude_block(claude_content_blocks(entry), "tool_use") is not None


def claude_is_synthetic(entry: dict[str, Any]) -> bool:
    """True when a Claude assistant message comes from ``<synthetic>``."""
    message = claude_message(entry)
    return message is not None and message.get("model") == "<synthetic>"


def claude_text_parts(blocks: list[dict[str, Any]]) -> str:
    """Join non-empty ``text`` and ``thinking`` blocks from Claude content."""
    parts: list[str] = []
    for block in blocks:
        block_type = block.get("type")
        if block_type == "text" and block.get("text"):
            parts.append(str(block["text"]))
        elif block_type == "thinking" and block.get("thinking"):
            parts.append(str(block["thinking"]))
    return "\n".join(parts)


def claude_tool_result(
    entry: dict[str, Any],
) -> tuple[Any, str | None, bool] | None:
    """Parse Claude tool result into ``(output, tool_call_id, is_error)``.

    Handles both structured ``message.content[]`` ``tool_result`` blocks and
    the alternate shape where ``message`` is a string and ``tool_use_result``
    is populated.
    """
    tool_result = first_claude_block(claude_content_blocks(entry), "tool_result")
    if tool_result is not None:
        call_id = tool_result.get("tool_use_id")
        return (
            tool_result.get("content"),
            str(call_id) if call_id is not None else None,
            bool(tool_result.get("is_error")),
        )

    claude = claude_event(entry)
    if claude is None:
        return None
    if claude.get("type") != "user" and entry.get("event") != "user":
        return None

    result = claude.get("tool_use_result")
    message = claude.get("message")
    if result is not None:
        output: Any = result
    elif isinstance(message, str) and message.strip():
        output = message
    else:
        return None

    call_id = claude.get("tool_use_id")
    if call_id is None:
        parent = claude.get("parent_tool_use_id")
        call_id = parent if parent not in (None, "") else None
    text = str(output)
    is_error = text.lower().startswith("error") or (
        isinstance(message, str) and message.lower().startswith("error")
    )
    return output, str(call_id) if call_id is not None else None, is_error


# --- Codex helpers ---------------------------------------------------------


def codex_error_message(entry: dict[str, Any]) -> str | None:
    """Extract human-readable error text from Codex ``error`` / ``turn.failed`` rows."""
    if entry.get("message"):
        return str(entry["message"])
    if entry.get("error") is not None:
        err = entry["error"]
        if isinstance(err, dict) and err.get("message") is not None:
            return str(err["message"])
        return str(err)
    codex = codex_event(entry)
    if codex is None:
        return None
    if codex.get("message") is not None:
        return str(codex["message"])
    err = codex.get("error")
    if isinstance(err, dict) and err.get("message") is not None:
        return str(err["message"])
    if err is not None:
        return str(err)
    return None


def codex_is_error_item(entry: dict[str, Any]) -> bool:
    """True when ``entry`` is a Codex ``item.started``/``item.completed`` error item."""
    if entry.get("event") not in {"item.started", "item.completed"}:
        return False
    item = codex_item(entry)
    return item is not None and item.get("type") == "error"


# --- Tool / timestamp / text helpers ---------------------------------------


def tool_name(entry: dict[str, Any]) -> str | None:
    """Extract tool name across LangGraph/MCP, Codex, and Claude rows."""
    tool = entry.get("tool")
    if isinstance(tool, dict) and tool.get("name"):
        return str(tool["name"])
    if entry.get("name"):
        return str(entry["name"])
    item = codex_item(entry)
    if item is not None:
        if item.get("tool"):
            return str(item["tool"])
        if item.get("name"):
            return str(item["name"])
    tool_use = first_claude_block(claude_content_blocks(entry), "tool_use")
    if tool_use is not None and tool_use.get("name"):
        return str(tool_use["name"])
    return None


def split_mcp_tool_name(name: str) -> tuple[str, str]:
    """Split ``mcp__server__tool`` into ``(server, tool)``; else ``("", name)``."""
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        if len(parts) == 3:
            return parts[1], parts[2]
    return "", name


def extract_text(value: Any) -> str:
    """Flatten message content (strings, block lists, dicts) to plain text."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(extract_text(item) for item in value)
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        if "content" in value:
            return extract_text(value["content"])
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else str(value)


def parse_event_timestamp(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC ``datetime``."""
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def format_event_timestamp(value: Any) -> str | None:
    """Return an ISO timestamp string from a string or epoch seconds."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, UTC).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    return None
