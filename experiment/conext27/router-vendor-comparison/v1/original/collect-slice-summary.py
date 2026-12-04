"""Summarize the counted WP2 trials and report missing measurements by cell."""

import csv
import json
from collections import deque
from pathlib import Path
from statistics import mean

from nika.agents.sandbox.model_calls import model_call_metrics
from nika.workflows.benchmark.trials import is_infra_error_trial, is_valid_trial

root = Path(__file__).resolve().parents[1]
plan = json.loads((root / "configs/slice.json").read_text())
agents = ("qwen38_claude", "gpt61_sol_codex", "opus55_claude")
trial_count = plan["trials_per_task"]
assert trial_count == 3
score_fields = ("detection_score", "localization_f1", "rca_f1")
retry_trials = {}
for agent_name, kind in (("qwen38_claude", "qwen"), ("opus55_claude", "opus")):
    retry_manifest = root / f"results/lanes/{kind}-infra-retries.json"
    if retry_manifest.is_file():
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


def stopped_at_output_cap(call: dict) -> bool:
    if (
        call.get("phase") != "diagnosis"
        or call.get("status") != 200
        or (call.get("request") or {}).get("max_tokens") != 8192
        or (call.get("usage") or {}).get("output_tokens") != 8192
    ):
        return False
    response = call.get("response")
    if not isinstance(response, str):
        return False
    frames = [
        json.loads(payload)
        for line in response.splitlines()
        if line.startswith("data:")
        and (payload := line[5:].strip())
        and payload != "[DONE]"
    ]
    return (
        any(frame.get("type") == "message_stop" for frame in frames)
        and not any(frame.get("type") == "error" for frame in frames)
        and any(
            frame.get("type") == "message_delta"
            and (frame.get("delta") or {}).get("stop_reason") == "max_tokens"
            for frame in frames
        )
    )


def qwen_output_cap_failure(trial: Path) -> bool:
    try:
        run = json.loads((trial / "run.json").read_text())
        if (
            run.get("outcome") != "endpoint_failed"
            or run.get("score_status") != "no_submission"
            or (trial / "submission.json").exists()
        ):
            return False
        with (trial / "model_calls.jsonl").open() as stream:
            final_calls = deque((line for line in stream if line.strip()), maxlen=4)
        return len(final_calls) == 4 and all(
            stopped_at_output_cap(json.loads(line)) for line in final_calls
        )
    except (OSError, ValueError):
        return False


rows = []
for task_id, task in plan["selection"].items():
    for agent in agents:
        trials = root / "results" / agent / "full/trials"
        planned = [
            trials / f"{task_id}__t{index:02d}" for index in range(1, trial_count + 1)
        ]
        present = [trial for trial in planned if trial.is_dir()]
        counted = []
        for trial in present:
            if trial.name in retry_trials.get(agent, ()):
                candidate = trials.parent.parent / "infra-retry-1/trials" / trial.name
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

temporary = root / "summary.tmp"
with temporary.open("w", newline="") as stream:
    writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
temporary.replace(root / "summary.csv")
print(
    json.dumps(
        {"cells": len(rows), "counted": sum(row["trials_counted"] for row in rows)}
    )
)
