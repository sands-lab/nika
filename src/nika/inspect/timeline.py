"""Merge agent and NIKA canonical events into one timeline."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from nika.inspect.adapters import load_agent_events, load_nika_events
from nika.inspect.models import CanonicalTraceEvent


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        ts = datetime.fromisoformat(text)
    except ValueError:
        return None
    # Normalize so mixed naive and aware (UTC writers) logs can sort.
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def merge_timelines(
    agent_events: list[CanonicalTraceEvent],
    nika_events: list[CanonicalTraceEvent],
) -> list[CanonicalTraceEvent]:
    """Stable time-ordered merge; undated events keep relative source order at end."""

    # Stable sort preserves source order, with NIKA first on ties. The tuple
    # keeps undated rows last even for the largest representable timestamp.
    def time_key(event: CanonicalTraceEvent) -> tuple[bool, datetime | None]:
        stamp = _parse_ts(event.timestamp)
        return stamp is None, stamp

    return sorted([*nika_events, *agent_events], key=time_key)


def build_session_timeline(
    session_dir: Path,
    *,
    source: str | None = None,
) -> list[CanonicalTraceEvent]:
    """Load and optionally filter the session timeline.

    ``source`` may be ``agent``, ``nika``, or ``None`` for the merged view.
    """
    if source == "nika":
        return load_nika_events(session_dir)
    if source == "agent":
        return load_agent_events(session_dir)
    return merge_timelines(
        load_agent_events(session_dir), load_nika_events(session_dir)
    )
