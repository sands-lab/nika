"""Construct the on-disk artifacts read by Inspect."""

from __future__ import annotations

import json
from pathlib import Path


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )


def trace_row(second: int, event: str, **fields) -> dict:
    return {
        "timestamp": f"2026-01-01T12:00:{second:02}+00:00",
        "event": event,
        **fields,
    }


def claude_reply(
    second: int, message_id: str, *blocks: dict, phase="diagnosis", parent=None
) -> dict:
    return trace_row(
        second,
        "assistant",
        phase=phase,
        claude_event={
            "type": "assistant",
            "message": {"id": message_id, "content": list(blocks)},
            "parent_tool_use_id": parent,
        },
    )
