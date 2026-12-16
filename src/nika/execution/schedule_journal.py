"""Construct a single scheduler journal entry from a clock snapshot."""

import json
from typing import Any

from nika.schedule import ScheduledAction
from nika.utils.session_artifacts import json_safe


def journal_event(
    session_id: str,
    status: str,
    action: ScheduledAction | None,
    summary: str | None,
    timestamp: str,
    elapsed: float | None,
    data: dict[str, Any],
) -> tuple[dict, str]:
    record = {
        "timestamp": timestamp,
        "session_id": session_id,
        "status": status,
        "elapsed": elapsed,
        **data,
    }
    if action is not None:
        record.update(
            event_index=action.event_index,
            occurrence_index=action.occurrence_index,
            operation="stop" if action.stopping else "start",
            planned_offset=action.at,
            lateness_sec=(
                max(0.0, record["elapsed"] - action.at)
                if record["elapsed"] is not None
                else None
            ),
            summary=summary,
        )
    return record, json.dumps(json_safe(record), ensure_ascii=False) + "\n"
