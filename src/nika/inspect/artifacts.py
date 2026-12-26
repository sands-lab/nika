"""Tolerant JSON reads for the session viewer. Never modify a saved artifact."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from nika.utils.trace_events import decode_json_record, finite_number, iter_jsonl_dicts

__all__ = [
    "decode_json",
    "finite_number",
    "iter_jsonl",
    "read_document",
    "remote_clock_offset",
]


def decode_json(text: str, *, fallback: Any = None) -> Any:
    """Return a displayable value, or the caller's fallback for a broken record."""
    return decode_json_record(
        text, fallback=fallback, sanitize_surrogates=True, strict_finite=True
    )


def read_document(path: Path) -> dict[str, Any] | None:
    """Read a JSON object when present and complete."""
    try:
        if not path.is_file():
            return None
        data = decode_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    yield from iter_jsonl_dicts(path, sanitize_surrogates=True, strict_finite=True)


def remote_clock_offset(session_dir: Path) -> float:
    run = read_document(session_dir / "run.json") or {}
    try:
        return finite_number(run.get("remote_clock_offset_sec") or 0.0)
    except (OverflowError, ValueError, TypeError):
        return 0.0
