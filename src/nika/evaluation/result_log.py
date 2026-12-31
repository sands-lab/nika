"""Read finished session records and serialize the evaluation summary CSV."""

import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from agent.runtime.contract import MESSAGES_FILENAME
from nika.agents.sandbox.model_calls import model_call_metrics
from nika.engine_protocol import (
    SUMMARY_METADATA_COLUMNS,
    TRACE_KEYS,
    extract_trial_metrics,
)
from nika.evaluation.trace_parser import AgentTraceParser
from nika.evaluator.score_status import SCORE_KEYS
from nika.failures.registry import get_failure_class
from nika.incident import join_failure_label
from nika.utils.session_artifacts import EVAL_METRICS_FILENAME as EVAL_METRICS_FILENAME
from nika.utils.session_artifacts import FAILURE_NAMES_KEY
from nika.utils.session_artifacts import GROUND_TRUTH_FILENAME as GROUND_TRUTH_FILENAME
from nika.utils.session_artifacts import LLM_JUDGE_FILENAME as LLM_JUDGE_FILENAME
from nika.utils.session_artifacts import SUBMISSION_FILENAME as SUBMISSION_FILENAME
from nika.utils.trace_events import MODEL_CALLS_FILENAME

_SUMMARY_COLUMNS = (*SUMMARY_METADATA_COLUMNS, *SCORE_KEYS)


def _session_duration_seconds(start_time, end_time) -> float | None:
    if start_time is None or end_time is None:
        return None
    try:
        return round(float(end_time) - float(start_time), 2)
    except (TypeError, ValueError):
        start_dt = datetime.fromisoformat(str(start_time))
        end_dt = datetime.fromisoformat(str(end_time))
        return round((end_dt - start_dt).total_seconds(), 2)


def session_failure_names(run_meta: dict[str, Any]) -> list[str]:
    """Read the ordered list of injected failures recorded in run.json."""
    names = run_meta.get(FAILURE_NAMES_KEY)
    if names is None:
        return []
    if not isinstance(names, list) or not all(
        isinstance(name, str) and name.strip() for name in names
    ):
        raise ValueError("Expected a list of failure IDs in run.json problem_names")
    return names


def session_failure_domain(run_meta: dict[str, Any]) -> str | None:
    if domain := run_meta.get("failure_domain"):
        return str(domain)
    names = session_failure_names(run_meta)
    if len(names) > 1:
        return "multiple_faults"
    if names and (failure := get_failure_class(names[0])):
        return failure.taxonomy_metadata().get("failure_domain")
    return None


def summary_csv_row(session_dir: Path, run_meta: dict[str, Any]) -> dict[str, Any]:
    """Project one finished session onto the public CSV fields."""
    metrics_blob = json.loads(
        (session_dir / EVAL_METRICS_FILENAME).read_text(encoding="utf-8")
    )
    scores = {
        name: value
        for name, value in extract_trial_metrics(metrics_blob).items()
        if name not in TRACE_KEYS
    }
    if collisions := scores.keys() & SUMMARY_METADATA_COLUMNS:
        raise ValueError(
            f"Engine metrics conflict with summary columns: {sorted(collisions)}"
        )

    judge_scores = {}
    judge_path = session_dir / LLM_JUDGE_FILENAME
    if judge_path.is_file():
        from nika.evaluation.llm_judge import JudgeResponse

        judge = JudgeResponse.model_validate_json(
            judge_path.read_text(encoding="utf-8")
        )
        judge_scores = {
            f"llm_judge_{name.removesuffix('_score')}_score": criterion.score
            for name, criterion in judge.scores
        }

    trace_metrics = {key: metrics_blob.get(key) for key in TRACE_KEYS}
    model_calls = session_dir / MODEL_CALLS_FILENAME
    if not any(v is not None for v in trace_metrics.values()):
        trace_path = session_dir / MESSAGES_FILENAME
        if trace_path.is_file() or model_calls.is_file():
            trace_metrics = AgentTraceParser(trace_path=str(trace_path)).parse_trace()
    elif model_calls.is_file():
        try:
            trace_metrics.update(model_call_metrics(model_calls))
        except (OSError, ValueError, TypeError, AttributeError):
            # An unreadable proxy log leaves the stored evaluation metrics.
            pass

    return {
        "agent_type": run_meta.get("agent_type"),
        "model": run_meta.get("model"),
        "failure_domain": session_failure_domain(run_meta),
        "problem": join_failure_label(session_failure_names(run_meta)),
        "net_env": run_meta.get("scenario_name"),
        "scenario_topo_size": run_meta.get("scenario_topo_size"),
        "session_id": run_meta.get("session_id") or session_dir.name,
        "outcome": run_meta.get("outcome"),
        **{name: trace_metrics.get(name) for name in TRACE_KEYS},
        "time_taken": _session_duration_seconds(
            run_meta.get("start_time"),
            # end_time also covers teardown in records that separate the two.
            run_meta.get("agent_end_time") or run_meta.get("end_time"),
        ),
        **judge_scores,
        **scores,
    }


def write_eval_summary_csv(rows: list[dict[str, Any]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    extra = {key for row in rows for key in row} - set(_SUMMARY_COLUMNS)
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=[*_SUMMARY_COLUMNS, *sorted(extra)])
        writer.writeheader()
        writer.writerows(rows)
