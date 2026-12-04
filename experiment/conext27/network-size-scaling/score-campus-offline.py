"""Audit and score the authorized Campus cleanup-failure records."""

import hashlib
import json
import subprocess
from pathlib import Path

from nika.config import REPO_ROOT
from nika.evaluator.trace_parser import AgentTraceParser
from nika.workflows.eval.session import build_eval_metrics_payload

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results/gpt61_sol_codex"
COMMIT = "612dfa49d29e86e74d9e9775fa16799630730179"
TASKS = {
    "s": "campus_lan__dhcp_missing_sub__hbd557f2bd166",
    "m": "campus_lan__dhcp_missing_sub__h1f31ce53451f",
    "l": "campus_lan__dhcp_missing_sub__h8628e2daf9bb",
}
METRICS = ("detection_score", "localization_f1", "rca_f1")
INPUTS = (
    "run.json",
    "ground_truth.json",
    "submission.json",
    "schedule-events.jsonl",
    "nika.jsonl",
    "messages.jsonl",
    "model_calls.jsonl",
    "tool_calls.jsonl",
)


def read(path):
    return json.loads(path.read_text())


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def score(trial):
    metrics = AgentTraceParser(trace_path=str(trial / "messages.jsonl")).parse_trace()
    scores, state = build_eval_metrics_payload(
        gt=read(trial / "ground_truth.json"),
        submission=read(trial / "submission.json"),
        trace_metrics=metrics,
    )
    if state != "scored" or any(
        not isinstance(scores.get(k), (int, float)) for k in METRICS
    ):
        raise ValueError(f"Evaluator returned {state}")
    return scores


def audit(trial):
    run = read(trial / "run.json")
    batch = read(trial.parents[1] / "run.json")
    schedule = records(trial / "schedule-events.jsonl")
    host = [e for e in records(trial / "nika.jsonl") if e.get("origin") != "remote"]
    checks = {
        "pinned_clean_source": run.get("nika_git_commit") == COMMIT
        and batch.get("nika_git_commit") == COMMIT
        and batch.get("nika_git_dirty") is False,
        "cleanup_only_failure": run.get("outcome") == "infra_failed"
        and run.get("score_status") == "infra_error",
    }
    verified = [
        i
        for i, event in enumerate(schedule)
        if event["status"] == "verified"
        and event.get("operation") == "start"
        and event.get("verification", {}).get("verified") is True
        and event["verification"].get("fault_type") == "dhcp_missing_subnet"
    ]
    released = [i for i, e in enumerate(schedule) if e["status"] == "agent_released"]
    closed = [i for i, e in enumerate(schedule) if e["status"] == "closed"]
    checks["verified_before_agent_release"] = (
        len(verified) == len(released) == len(closed) == 1
        and verified[0] < released[0] < closed[0]
    )
    if closed:
        cleanup_errors = schedule[closed[0]].get("cleanup_errors") or []
        checks["cleanup_only_failure"] &= len(cleanup_errors) == 1 and all(
            term in cleanup_errors[0]
            for term in (
                "Failure recovery verification failed",
                "dhcp_missing_subnet",
                "dhcp_server",
            )
        )
    else:
        checks["cleanup_only_failure"] = False
    checks["no_early_recovery"] = not any(
        event.get("operation") in {"end", "recover"} for event in schedule
    )

    locations = {}
    all_presence = []
    for i, event in enumerate(host):
        if event["event"] in {"agent_start", "agent_end"}:
            locations[event["event"]] = i
        if event["event"] == "fault_presence_recheck":
            data = event["data"]
            if data["fault"] == "dhcp_missing_subnet":
                all_presence.append(data["result"])
                if data["result"] == "present":
                    locations[data["phase"]] = i
    order = (
        "post_inject",
        "agent_start",
        "during_agent",
        "before_cleanup",
        "agent_end",
    )
    checks["host_presence_brackets_diagnosis"] = (
        all_presence
        and set(all_presence) == {"present"}
        and all(
            a in locations and b in locations and locations[a] < locations[b]
            for a, b in zip(order, order[1:])
        )
    )
    messages = records(trial / "messages.jsonl")
    calls = [r for r in records(trial / "model_calls.jsonl") if r.get("llm_request")]
    tools = records(trial / "tool_calls.jsonl")
    phases = ("diagnosis", "submission")
    checks["completed_message_trace"] = [
        (r.get("phase"), r.get("event"))
        for r in messages
        if r.get("event") in {"agent_start", "agent_done"}
    ] == [(phase, event) for phase in phases for event in ("agent_start", "agent_done")]
    checks["complete_host_trace"] = (
        bool(tools)
        and {r["phase"] for r in calls} == set(phases)
        and all(r["status"] == 200 for r in calls)
    )
    checks["structured_grade_inputs"] = all(
        isinstance(read(trial / f), dict) and bool(read(trial / f))
        for f in ("submission.json", "ground_truth.json")
    )
    return checks, {phase: sum(r["phase"] == phase for r in calls) for phase in phases}


def main():
    assert (
        subprocess.check_output(
            ["git", "-C", REPO_ROOT, "rev-parse", "HEAD"], text=True
        ).strip()
        == COMMIT
    )
    assert not subprocess.check_output(
        ["git", "-C", REPO_ROOT, "status", "--porcelain"]
    )
    report = {"evaluator_commit": COMMIT, "controls": {}, "trials": {}}
    for size, task in TASKS.items():
        for index in range(1, 4):
            trial_id = f"{task}__t{index:02d}"
            (trial,) = RESULTS.glob(f"**/trials/{trial_id}")
            if size == "s":
                saved = read(trial / "eval_metrics.json")
                reproduced = score(trial)
                assert reproduced == {k: saved[k] for k in reproduced}
                report["controls"][trial_id] = {"matched_saved_metrics": True}
                continue
            entry = {
                "size": size,
                "trial_index": index,
                "source": str(trial.relative_to(ROOT)),
                "input_sha256": {},
                "offline_scored": 0,
            }
            try:
                entry["input_sha256"] = {
                    f: hashlib.sha256((trial / f).read_bytes()).hexdigest()
                    for f in INPUTS
                }
                entry["batch_manifest_sha256"] = hashlib.sha256(
                    (trial.parents[1] / "run.json").read_bytes()
                ).hexdigest()
                entry["checks"], entry["requests"] = audit(trial)
                if all(entry["checks"].values()):
                    entry["metrics"] = score(trial)
                    entry["offline_scored"] = 1
            except (ValueError, KeyError, OSError) as exc:
                entry["error"] = str(exc)
            report["trials"][trial_id] = entry
    path = RESULTS / "campus-offline-scores.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, indent=2) + "\n")
    temporary.replace(path)
    print(json.dumps({k: v for k, v in report["trials"].items()}, indent=2))


if __name__ == "__main__":
    main()
