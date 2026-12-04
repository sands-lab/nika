"""Summarize the counted WP2 trials and report missing measurements by cell."""

import argparse
import csv
import json
from pathlib import Path
from statistics import mean

from trial_output_cap import qwen_output_cap_failure
from v2_egress_failure import addition_trial_path

from nika.agents.sandbox.model_calls import model_call_metrics
from nika.workflows.benchmark.trials import is_infra_error_trial, is_valid_trial

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--addition", action="store_true")
args = parser.parse_args()
stem = "slice-addition" if args.addition else "slice"
summary_name = "summary-addition" if args.addition else "summary"
plan = json.loads((root / "configs" / f"{stem}.json").read_text())
agents = ("qwen38_claude", "gpt61_sol_codex", "opus55_claude")
trial_count = plan["trials_per_task"]
assert trial_count == 3
score_fields = ("detection_score", "localization_f1", "rca_f1")
retry_trials = {}
for agent_name, kind in (("qwen38_claude", "qwen"), ("opus55_claude", "opus")):
    retry_manifest = root / f"results/lanes/{kind}-infra-retries.json"
    if not args.addition and retry_manifest.is_file():
        manifest = json.loads(retry_manifest.read_text())
        assert manifest["matrix_sha256"] == plan["matrix_sha256"]
        retry_trials[agent_name] = set(manifest["trials"])


def host_agent_seconds(trial: Path) -> float | None:
    trace = trial / "nika.jsonl"
    if not trace.is_file():
        return None
    seconds = None
    with trace.open() as stream:
        for line in stream:
            event = json.loads(line)
            elapsed = event.get("duration_ms")
            if event.get("event") in {"agent_end", "agent_error"} and isinstance(
                elapsed, (int, float)
            ):
                seconds = elapsed / 1000
    return seconds


rows = []
for task_id, task in plan["selection"].items():
    for agent in agents:
        config_results = root / "results" / agent
        trial_ids = (f"{task_id}__t{index:02d}" for index in range(1, trial_count + 1))
        planned = [
            addition_trial_path(config_results, trial_id) if args.addition
            else config_results / "full/trials" / trial_id
            for trial_id in trial_ids
        ]
        present = [trial for trial in planned if trial.is_dir()]
        counted = []
        for trial in present:
            addition_retry = config_results / "full-addition-infra-retry-1/trials" / trial.name
            if args.addition and addition_retry.is_dir():
                candidate = addition_retry
            elif trial.name in retry_trials.get(agent, ()):
                candidate = config_results / "infra-retry-1/trials" / trial.name
            else:
                candidate = trial
            output_cap_failure = agent == "qwen38_claude" and qwen_output_cap_failure(
                candidate
            )
            if output_cap_failure or (
                is_valid_trial(candidate) and not is_infra_error_trial(candidate)
            ):
                counted.append((candidate, output_cap_failure))
        scores = []
        costs = []
        times = []
        agent_failures = 0
        output_cap_failures = 0
        for trial, output_cap_failure in counted:
            run = json.loads((trial / "run.json").read_text())
            agent_failures += output_cap_failure or run.get("outcome") == "agent_failed"
            output_cap_failures += output_cap_failure
            score_file = trial / "eval_metrics.json"
            if output_cap_failure:
                scores.append(dict.fromkeys(score_fields, 0.0))
            elif score_file.is_file():
                score = json.loads(score_file.read_text())
                if all(
                    isinstance(score.get(key), (int, float)) for key in score_fields
                ):
                    scores.append(score)
            calls = trial / "model_calls.jsonl"
            if calls.is_file() and calls.stat().st_size:
                costs.append(model_call_metrics(calls, phase=None))
            seconds = host_agent_seconds(trial)
            if seconds is not None:
                times.append(seconds)
        row = {
            "fault": task["fault"],
            "vendor": task["vendor"],
            "config": agent,
            "task_id": task_id,
            "trials_planned": trial_count,
            "trials_present": len(present),
            "trials_counted": len(counted),
            "trials_scored": len(scores),
            "trials_agent_failed": agent_failures,
            "trials_output_cap_failed": output_cap_failures,
            **{
                key: mean(score[key] for score in scores) if scores else None
                for key in score_fields
            },
            "trials_with_model_calls": len(costs),
            "requests": mean(cost["steps"] for cost in costs) if costs else None,
            "input_tokens": mean(cost["in_tokens"] for cost in costs)
            if costs
            else None,
            "output_tokens": mean(cost["out_tokens"] for cost in costs)
            if costs
            else None,
            "reasoning_tokens": mean(cost["reasoning_tokens"] for cost in costs)
            if costs
            else None,
            "trials_with_agent_duration": len(times),
            "agent_duration_sec": mean(times) if times else None,
        }
        rows.append(row)

temporary = root / f"{summary_name}.tmp"
with temporary.open("w", newline="") as stream:
    writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
temporary.replace(root / f"{summary_name}.csv")
print(
    json.dumps(
        {"cells": len(rows), "counted": sum(row["trials_counted"] for row in rows)}
    )
)
