"""Aggregate finished session artifacts under results/ into a summary CSV."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from nika.config import resolve_results_root
from nika.evaluation.result_log import (
    EVAL_METRICS_FILENAME,
    GROUND_TRUTH_FILENAME,
    session_failure_domain,
    session_failure_names,
    summary_csv_row,
    write_eval_summary_csv,
)
from nika.utils.session_artifacts import (
    RUN_FILENAME,
    is_finished_session,
    iter_session_dirs,
    read_json_record,
)


@dataclass(frozen=True)
class SummaryOutcome:
    """Written CSV path plus the session dirs that fed it."""

    results_root: Path
    csv_path: Path
    session_dirs: list[Path]
    filtered: bool


def collect_eval_summary(
    *,
    output_path: str | None = None,
    failures: list[str] | None = None,
    envs: list[str] | None = None,
    failure_domains: list[str] | None = None,
    session_ids: list[str] | None = None,
    agent_types: list[str] | None = None,
    models: list[str] | None = None,
    results_dir: str | Path | None = None,
) -> SummaryOutcome:
    """Scan finished sessions under results/, apply filters, and write one CSV file.

    Returns the CSV path together with the contributing session dirs, so callers
    can build a report without rescanning, and a ``filtered`` flag telling them
    whether the selection is a subset of the run.
    """
    failure_ids = set(failures or ())
    domains = set(failure_domains or ())
    filters = {
        "scenario_name": set(envs or ()),
        "agent_type": set(agent_types or ()),
        "model": set(models or ()),
    }
    sessions = set(session_ids or ())
    selected: list[Path] = []
    rows = []

    results_root = resolve_results_root(results_dir)
    for session_dir in iter_session_dirs(results_root):
        path = session_dir / RUN_FILENAME
        meta = read_json_record(path)
        if meta is None:
            raise ValueError(f"Cannot read {path} as a JSON object")
        if not is_finished_session(meta):
            continue
        if sessions and (meta.get("session_id") or session_dir.name) not in sessions:
            continue
        if any(
            allowed and meta.get(key) not in allowed for key, allowed in filters.items()
        ):
            continue
        if failure_ids and failure_ids.isdisjoint(session_failure_names(meta)):
            continue
        if domains and session_failure_domain(meta) not in domains:
            continue
        if not all(
            (session_dir / name).is_file()
            for name in (GROUND_TRUTH_FILENAME, EVAL_METRICS_FILENAME)
        ):
            continue
        selected.append(session_dir)
        rows.append(summary_csv_row(session_dir, meta))

    out_path = (
        Path(output_path)
        if output_path
        else results_root / "0_summary/evaluation_summary.csv"
    )
    write_eval_summary_csv(rows, out_path)
    return SummaryOutcome(
        results_root=results_root,
        csv_path=out_path,
        session_dirs=selected,
        filtered=any((failure_ids, domains, sessions, *filters.values())),
    )
