"""Packet-keyed reviewer replies and their append-only call history."""

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from threading import Lock
from typing import Any


def sha256_json(payload: Any) -> str:
    """Return the hex SHA-256 of the default JSON serialization of *payload*."""
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def token_counts(calls: Iterable[dict]) -> list[int]:
    prompt = completion = 0
    for call in calls:
        prompt += call.get("prompt_tokens") or 0
        completion += call.get("completion_tokens") or 0
    return [prompt, completion]


def read_cache(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        saved = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError, RecursionError):
        return {}
    return saved if isinstance(saved, dict) else {}


def write_cache(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_calls(path: Path) -> Iterator[dict]:
    """Replay complete records. Only an unfinished final line can be repaired."""
    with path.open("rb+") as journal:
        while line := journal.readline():
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                if line.endswith(b"\n"):
                    raise
                journal.truncate(journal.tell() - len(line))
                break
            if not line.endswith(b"\n"):
                journal.write(b"\n")
            yield record


def append_call(path: Path, record: dict) -> None:
    with path.open("a+b") as journal:
        if journal.tell():
            journal.seek(-1, 2)
            if journal.read(1) != b"\n":
                # Revisit earlier records only after an interrupted write.
                for _ in read_calls(path):
                    pass
        journal.write(json.dumps(record).encode() + b"\n")


class ResponseCache:
    def __init__(self, path: Path | None, validate: Callable[[dict], object]):
        self.path = path
        self.lock = Lock()
        self.validate = validate
        self.data = {
            key: item
            for key, item in read_cache(path).items()
            if isinstance(item, dict) and not item.get("error") and validate(item)
        }

    def get(self, key: str) -> dict | None:
        """A cohort cache hit incurs no new usage."""
        result = self.data.get(key)
        if result is None:
            return None
        return dict(
            result,
            cached=True,
            prompt_tokens=0,
            completion_tokens=0,
            http_attempts=0,
            sec=0,
        )

    def record(self, key: str, result: dict, *, write_empty: bool = False) -> None:
        if self.path is None:
            return
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            journal = self.path.with_name(self.path.stem + "-calls.jsonl")
            append_call(journal, {"key": key, "result": result})
            if not result.get("error") and self.validate(result):
                self.data[key] = result
            elif not write_empty:
                return
            write_cache(self.path, self.data)


class DictCache:
    """JSON-file-backed dictionary cache with atomic writes."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.data: dict[str, Any] = read_cache(path)

    def get(self, key: str) -> Any:
        return self.data.get(key)

    def __contains__(self, key: str) -> bool:
        return key in self.data

    def set(self, key: str, value: Any, *, flush: bool = True) -> None:
        self.data[key] = value
        if flush:
            self.save()

    def save(self) -> None:
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_cache(self.path, self.data)


class EntryCache:
    """Single-entry JSON file cache with an optional append-only call journal."""

    def __init__(self, path: Path, journal: Path | None = None) -> None:
        self.path = path
        self.journal = journal

    def read(self) -> dict[str, Any]:
        return read_cache(self.path)

    def write(self, record: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_cache(self.path, record)

    def log(self, record: dict[str, Any]) -> None:
        if self.journal is not None:
            self.journal.parent.mkdir(parents=True, exist_ok=True)
            append_call(self.journal, record)


def read_or_compute_entry(
    path: Path,
    is_valid: Callable[[dict[str, Any]], bool],
    compute: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    mark_cached: bool = True,
    save_on_error: bool = True,
    journal: Path | None = None,
    journal_entry: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Return a validated cached entry or compute, persist, and optionally journal it."""
    entry = EntryCache(path, journal)
    previous = entry.read()
    if is_valid(previous):
        return {**previous, "cached": True} if mark_cached else previous
    record = compute(previous)
    if journal is not None:
        logged = journal_entry(record) if journal_entry is not None else record
        if logged is not None:
            entry.log(logged)
    if save_on_error or not record.get("error"):
        entry.write(record)
    return record
