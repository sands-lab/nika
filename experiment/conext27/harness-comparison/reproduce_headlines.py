"""Read the released tables and receipts and reproduce the dataset card totals."""

import csv
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def csv_rows(name):
    with (ROOT / name).open(newline="") as handle:
        return list(csv.DictReader(handle))


def json_rows(name):
    return [json.loads(line) for line in (ROOT / name).read_text().splitlines() if line]


def mean_percent(rows, column):
    mean = sum((Decimal(row[column]) for row in rows), Decimal()) / len(rows)
    return f"{mean * 100:.2f}%"


def main():
    table = csv_rows("tables/summary.csv")
    trials = csv_rows("trials/trials.csv")
    run_a = json_rows("provenance/run-a-sweep-progress.jsonl")
    run_b = json_rows("provenance/run-b-sweep-progress.jsonl")
    run_b_retries = json_rows("provenance/run-b-lab-retry-progress.jsonl")
    a_baselines = csv_rows("tables/run-a-paired-baselines.csv")
    b_baseline = csv_rows("tables/run-b-paired-codex.csv")
    usage = csv_rows("trials/request-usage.csv")
    selected = [r for r in table if r["run_a_paired_attempt"] in {"original", "infrastructure_retry"}]
    billed = [r for r in usage if r["state"] == "billed"]
    usd = sum((Decimal(r["usd"]) for r in billed), Decimal())
    trial_usd = sum((Decimal(r["cost_usd"]) for r in trials if r["cost_usd"]), Decimal())
    if usd != trial_usd:
        raise ValueError(f"Request and trial cost totals disagree: {usd} and {trial_usd}")
    print(json.dumps({
        "run_a": {
            "original_attempts": len(run_a),
            "original_scored": sum(r["score_status"] == "scored" for r in run_a),
            "retry_outcomes": Counter(r["run_a_retry_outcome"] for r in table if r["run_a_retry_outcome"]),
            "selected_cases": len(selected),
            "paired_numeric_scores": sum(bool(r["run_a_paired_rca_f1"]) for r in selected),
            "historical_claude_code_mean_f1": mean_percent(a_baselines, "claude_code_rca_f1_mean"),
            "historical_react_mean_f1": mean_percent(a_baselines, "react_rca_f1_mean"),
        },
        "run_b": {
            "original_attempts": len(run_b),
            "original_successful": sum(r["outcome"] == "success" for r in run_b),
            "retry_attempts": len(run_b_retries),
            "retry_successful": sum(r["outcome"] == "success" for r in run_b_retries),
            "historical_codex_mean_f1": mean_percent(b_baseline, "codex_rca_f1_mean"),
            "billed_requests": len(billed),
            "recorded_cost_usd": str(usd),
        },
    }, indent=2))


if __name__ == "__main__":
    main()
