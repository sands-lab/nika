"""Read scheduler artifacts for the terminal and session viewer."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from nika.inspect.artifacts import iter_jsonl, read_document, remote_clock_offset
from nika.inspect.models import ScheduleOccurrence, ScheduleProgress
from nika.schedule import Schedule, ScheduledAction


class _ScheduleRecord(BaseModel):
    """Fields shared by schedule-events.jsonl and schedule_event log entries."""

    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    status: str
    timestamp: str | None = None
    event_index: int | None = None
    occurrence_index: int | None = None
    operation: str | None = None
    elapsed: float | None = None
    planned_offset: float | None = None
    lateness_sec: float | None = None
    summary: str | None = None
    error: str | None = None


def _record(row: dict[str, Any]) -> _ScheduleRecord | None:
    try:
        return _ScheduleRecord.model_validate(row)
    except ValidationError:
        return None


def format_schedule_event(row: dict[str, Any]) -> str | None:
    entry = _record(row)
    if entry is None or entry.status not in {
        "started",
        "applied",
        "restored",
        "verified",
        "recovered",
        "failed",
        "operation_failed",
        "agent_released",
        "cancelled",
        "completed",
        "closed",
    }:
        return None
    clock = f"+{entry.elapsed:.2f}s " if entry.elapsed is not None else ""
    label = " · ".join(filter(None, (entry.summary, entry.error)))
    occurrence = entry.occurrence_index
    cycle = f" · occurrence {occurrence + 1}" if occurrence is not None else ""
    planned = entry.planned_offset
    timing = f" · planned {planned:g}s" if planned is not None else ""
    if entry.lateness_sec is not None:
        timing += f" · late {entry.lateness_sec:.2f}s"
    return f"schedule {clock}{entry.status} {label}{cycle}{timing}".strip()


def _epoch(value: str) -> float:
    parsed = datetime.fromisoformat(value)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


def _occurrences(
    plan: Schedule, actions: list[ScheduledAction]
) -> dict[tuple[int, int], ScheduleOccurrence]:
    occurrences = {}
    for action in actions:
        if action.stopping:
            continue
        event = plan.events[action.event_index]
        occurrences[action.event_index, action.occurrence_index] = ScheduleOccurrence(
            event_index=action.event_index,
            occurrence_index=action.occurrence_index,
            occurrence_count=event.repeat.count if event.repeat else 1,
            label=event.summary,
            kind="failure" if event.failure else "traffic",
            planned_start=action.at,
            planned_stop=action.at + event.duration
            if event.duration is not None
            else None,
        )
    return occurrences


_Operation = tuple[int, int, str | None]


def _apply_records(
    occurrences: dict[tuple[int, int], ScheduleOccurrence],
    rows: list[_ScheduleRecord],
    closed: bool,
) -> tuple[set[_Operation], int]:
    dispatched, finished = set(), set()
    for row in rows:
        if row.event_index is None or row.occurrence_index is None:
            continue
        key = row.event_index, row.occurrence_index
        occurrence = occurrences.get(key)
        if occurrence is None:
            continue
        operation = (*key, row.operation)
        phase = row.status
        if phase == "dispatched":
            dispatched.add(operation)
        elif phase == "finished":
            finished.add(operation)
        elif phase == "executing":
            occurrence.state = "stopping" if row.operation == "stop" else "starting"
        elif phase in {"applied", "restored"}:
            occurrence.actual_start = row.elapsed
            occurrence.state = "active"
        elif phase == "verified":
            occurrence.verified_at = row.elapsed
            occurrence.state = "active"
        elif phase == "recovered":
            occurrence.actual_stop = row.elapsed
            occurrence.state = "recovered"
        elif phase == "cancelled" and occurrence.state == "pending":
            occurrence.state = "cancelled"
        elif phase == "operation_failed":
            occurrence.state = "failed"
    if closed:
        for occurrence in occurrences.values():
            if occurrence.state in {"active", "starting", "stopping"}:
                occurrence.state = "ended"
    return dispatched, len(finished)


def _timing(
    directory: Path,
    rows: list[_ScheduleRecord],
    started: _ScheduleRecord | None,
    closed: bool,
    state: str,
) -> tuple[float, str | None, float | None]:
    elapsed = (rows[-1].elapsed or 0) if rows else 0
    actual_agent = None
    started_at = None
    if started and started.timestamp:
        try:
            origin = _epoch(started.timestamp) + remote_clock_offset(directory)
            started_at = datetime.fromtimestamp(origin, UTC).isoformat()
            if not closed and state in {"running", "complete"}:
                elapsed = max(elapsed, datetime.now(UTC).timestamp() - origin)
            agent = next(
                (
                    row
                    for row in iter_jsonl(directory / "nika.jsonl")
                    if row.get("event") == "agent_start"
                ),
                None,
            )
            if agent:
                actual_agent = max(0, _epoch(agent["timestamp"]) - origin)
        except (KeyError, OSError, OverflowError, TypeError, ValueError):
            pass
    return elapsed, started_at, actual_agent


def _next_action(
    plan: Schedule,
    actions: list[ScheduledAction],
    dispatched: set[_Operation],
    state: str,
) -> tuple[str | None, float | None]:
    next_action = (
        next(
            (
                action
                for action in actions
                if (
                    action.event_index,
                    action.occurrence_index,
                    "stop" if action.stopping else "start",
                )
                not in dispatched
            ),
            None,
        )
        if state in {"pending", "running"}
        else None
    )
    next_label = None
    if next_action:
        event = plan.events[next_action.event_index]
        operation = (
            "recover"
            if next_action.stopping and event.failure
            else "stop"
            if next_action.stopping
            else "inject"
            if event.failure
            else "start"
        )
        next_label = f"{operation} {event.summary}"
    return next_label, next_action.at if next_action else None


def read_schedule_progress(directory: Path) -> ScheduleProgress | None:
    data = read_document(directory / "schedule.json")
    if data is None:
        return None
    try:
        plan = Schedule.model_validate(data)
    except (OverflowError, ValidationError):
        return None
    rows = [
        entry
        for row in iter_jsonl(directory / "schedule-events.jsonl")
        if (entry := _record(row))
    ]
    status = read_document(directory / "schedule-status.json") or {}
    started = next((row for row in rows if row.status == "started"), None)
    closed = any(row.status == "closed" for row in rows)
    actions = plan.actions()
    occurrences = _occurrences(plan, actions)
    dispatched, completed = _apply_records(occurrences, rows, closed)
    error = status.get("error") or next(
        (row.error for row in rows if row.status == "failed"), None
    )
    state = (
        "failed"
        if error
        else "complete"
        if status.get("completed")
        else "cancelled"
        if status.get("cancelled")
        else "running"
        if started
        else "pending"
    )
    elapsed, started_at, actual_agent = _timing(directory, rows, started, closed, state)
    next_label, next_at = _next_action(plan, actions, dispatched, state)
    return ScheduleProgress(
        state=state,
        started_at=started_at,
        elapsed_sec=elapsed,
        completed_operations=completed,
        total_operations=len(actions),
        active_occurrences=sum(
            row.state in {"active", "stopping"} for row in occurrences.values()
        ),
        agent_start=plan.agent_start,
        agent_actual_start=actual_agent,
        next_label=next_label,
        next_at=next_at,
        error=str(error) if error else None,
        occurrences=list(occurrences.values()),
    )
