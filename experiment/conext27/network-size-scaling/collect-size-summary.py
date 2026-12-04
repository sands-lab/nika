"""Summarize WP4 outcomes and within-fault size differences."""

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean

from nika.agents.sandbox.model_calls import model_call_metrics
from nika.inspect.catalog import summarize_session_dir
from nika.workflows.benchmark.trials import (
    is_infra_error_trial,
    is_valid_trial,
    parse_task_selector,
)

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--exclude-offline", action="store_true")
args = parser.parse_args()
offline_path = ROOT / "results/gpt61_sol_codex/campus-offline-scores.json"
incident_path = ROOT / "v2-egress-incidents.json"
incidents = json.loads(incident_path.read_text()) if incident_path.is_file() else {}
offline = {}
if offline_path.is_file() and not args.exclude_offline:
    receipt = json.loads(offline_path.read_text())
    assert receipt["evaluator_commit"] == "612dfa49d29e86e74d9e9775fa16799630730179"
    offline = {
        key: value
        for key, value in receipt["trials"].items()
        if value["offline_scored"] == 1
    }
SCORES = ("detection_score", "localization_f1", "rca_f1")
METRICS = (
    *SCORES,
    "requests",
    "tool_calls",
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "agent_duration_sec",
)


def measure(trial):
    summary = summarize_session_dir(trial, results_root=trial.parent.parent)
    values = {key: getattr(summary, key, None) for key in (*SCORES, "tool_calls")}
    calls = trial / "model_calls.jsonl"
    if calls.is_file() and calls.stat().st_size:
        cost = model_call_metrics(calls, phase=None)
        values.update(
            requests=cost["steps"],
            input_tokens=cost["in_tokens"],
            output_tokens=cost["out_tokens"],
            reasoning_tokens=cost["reasoning_tokens"],
        )
    trace = trial / "nika.jsonl"
    if trace.is_file():
        with trace.open() as stream:
            for line in stream:
                event = json.loads(line)
                if event.get("event") in {"agent_end", "agent_error"}:
                    duration = event.get("duration_ms")
                    if isinstance(duration, (int, float)):
                        values["agent_duration_sec"] = duration / 1000
    return values


with (ROOT / "rows.csv").open() as source:
    rows = [row for row in csv.DictReader(source) if row["scope"] == "include"]
with (ROOT / "admission/fault-tally.csv").open() as source:
    decisions = {
        (row["scenario"], row["fault"]): row["decision"]
        for row in csv.DictReader(source)
    }
excluded = defaultdict(list)
with (ROOT / "admission/receipts.csv").open() as source:
    for receipt in csv.DictReader(source):
        group = receipt["scenario"], receipt["fault"]
        if decisions[group] != "exclude_native_admission":
            continue
        if receipt["admission"] in {"pass", "pending"}:
            continue
        record = json.loads((ROOT / receipt["native_receipt"]).read_text())
        stages = [
            f"{stage['stage']}: {stage.get('reason') or stage['status']}"
            for stage in record["audit"]["stages"]
            if stage["status"] in {"fail", "error"}
        ]
        reason = "; ".join(stages) or receipt["diagnosis"] or receipt["admission"]
        excluded[group].append(f"{receipt['size']}: {reason}")
for row in rows:
    group = row["scenario"], row["fault"]
    row["admission_decision"] = decisions[group]
    row["admission_exclusion_reason"] = " | ".join(excluded[group])
by_task = {row["task_id"]: row for row in rows}
present = defaultdict(dict)
attempts = defaultdict(int)
counted = defaultdict(dict)
offline_counted = defaultdict(int)
trial_dirs = (ROOT / "results").glob("**/trials/*__t[0-9][0-9]")
for trial in sorted(
    trial_dirs,
    key=lambda path: (
        bool({"repeat-slot-recovery", "v2-egress-retry"}.intersection(path.parts)),
        path,
    ),
):
    if not trial.is_dir():
        continue
    task_id, trial_index = parse_task_selector(trial.name)
    if task_id not in by_task:
        raise ValueError(f"Trial task outside WP4 inventory: {trial}")
    attempts[task_id] += 1
    original = present[task_id].get(trial_index)
    incident = incidents.get(trial.name, {})
    relative = trial.relative_to(ROOT).as_posix()
    if original is None:
        present[task_id][trial_index] = trial
    else:
        approved_recovery = (
            trial_index == 2
            and task_id
            in {
                "sdn_l3_clos__flow_rule_loop__he4113469bef2",
                "sdn_l3_clos__flow_rule_loop__hda639290a34e",
            }
            and "repeat-slot-recovery" in trial.parts
            and "repeats-recovery" in original.parts
            and json.loads((original / "run.json").read_text()).get("status") == "error"
            and not (original / "model_calls.jsonl").exists()
        )
        approved_egress_retry = (
            incident.get("requests") == 0
            and incident.get("original") == original.relative_to(ROOT).as_posix()
            and incident.get("retry") == relative
        )
        if not (approved_recovery or approved_egress_retry):
            raise ValueError(f"Duplicate trial index for {task_id}: {trial_index}")
    if incident.get("original") == relative or (
        incident.get("retry") == relative and incident["retry_same_preflight_failure"]
    ):
        continue
    if trial.name in offline:
        entry = offline[trial.name]
        assert trial.relative_to(ROOT).as_posix() == entry["source"]
        assert is_infra_error_trial(trial)
        values = measure(trial)
        values.update({k: entry["metrics"][k] for k in (*SCORES, "tool_calls")})
        counted[task_id][trial_index] = values
        offline_counted[task_id] += 1
    elif is_valid_trial(trial) and not is_infra_error_trial(trial):
        counted[task_id][trial_index] = measure(trial)

by_group = defaultdict(dict)
for row in rows:
    task_id = row["task_id"]
    trials = counted[task_id]
    row["trials_present"] = len(present[task_id])
    row["attempts_preserved"] = attempts[task_id]
    row["trials_counted"] = len(trials)
    row["offline_scored"] = int(offline_counted[task_id] > 0)
    row["offline_trials_counted"] = offline_counted[task_id]
    for key in METRICS:
        values = [
            item[key]
            for item in trials.values()
            if isinstance(item.get(key), (int, float))
        ]
        row[key] = mean(values) if values else None
    by_group[row["scenario"], row["fault"]][row["size"]] = row

for group in by_group.values():
    for size, reference in (("m", "s"), ("l", "m")):
        row = group[size]
        current = counted[row["task_id"]]
        previous = counted[group[reference]["task_id"]]
        paired_indices = current.keys() & previous.keys()
        row["paired_trials_from_previous"] = len(paired_indices)
        for key in METRICS:
            deltas = []
            for index in sorted(paired_indices):
                a, b = current[index].get(key), previous[index].get(key)
                if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                    deltas.append(a - b)
            row[f"delta_from_previous_{key}"] = mean(deltas) if deltas else None

output = ROOT / (
    "summary-without-offline.csv" if args.exclude_offline else "summary.csv"
)
temporary = output.with_suffix(".tmp")
with temporary.open("w", newline="") as stream:
    fields = (
        list(rows[0])
        + ["paired_trials_from_previous"]
        + [f"delta_from_previous_{key}" for key in METRICS]
    )
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
temporary.replace(output)
