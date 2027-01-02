"""Synthetic trial directories for offline tests of scoring, validity, and audits."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any


def write_synthetic_trial_dir(
    path: Path,
    *,
    run: Mapping[str, Any] | None = None,
    ground_truth: Mapping[str, Any] | None = None,
    submission: Mapping[str, Any] | None = None,
    eval_metrics: Mapping[str, Any] | None = None,
    messages: Iterable[Mapping[str, Any]] | None = None,
    nika_events: Iterable[Mapping[str, Any]] | None = None,
) -> Path:
    """Create the trial directory *path* and write each given artifact into it.

    Each argument maps to the trial file of the same name (``run.json``,
    ``messages.jsonl``, ``nika.jsonl``, ...). An argument left as ``None`` writes
    no file, so a test can model a trial that lacks that artifact.
    """
    path.mkdir(parents=True, exist_ok=True)
    documents = {
        "run.json": run,
        "ground_truth.json": ground_truth,
        "submission.json": submission,
        "eval_metrics.json": eval_metrics,
    }
    for name, payload in documents.items():
        if payload is not None:
            (path / name).write_text(json.dumps(payload), encoding="utf-8")
    for name, rows in (("messages.jsonl", messages), ("nika.jsonl", nika_events)):
        if rows is not None:
            (path / name).write_text(
                "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
            )
    return path
