"""Check all published cells and print the configuration-level headline means."""

import csv
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[1]
METRICS = {
    "detection_score": "detection",
    "localization_f1": "localization_f1",
    "rca_f1": "rca_f1",
    "requests": "requests",
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "reasoning_tokens": "reasoning_tokens",
    "agent_duration_sec": "agent_seconds",
}


def table(path):
    with (ROOT / path).open(newline="") as stream:
        return list(csv.DictReader(stream))


def main():
    attempts = table("trials/trials.csv")
    aggregate = table("tables/summary.csv")
    index = table("trajectories-index.csv")
    originals = {row["trial_key"]: row for row in attempts if not row["retry_of"]}
    retries = [row for row in attempts if row["retry_of"]]
    assert len(attempts) == len({row["trial_key"] for row in attempts}) >= 224
    assert Counter(row["config_id"] for row in originals.values()) == {
        "qwen38_claude": 72,
        "gpt61_sol_codex": 72,
        "opus55_claude": 72,
    }
    original_retries = [row for row in retries if row["source_stage"] == "infra-retry-1"]
    assert Counter(row["config_id"] for row in original_retries) == {
        "qwen38_claude": 6,
        "opus55_claude": 2,
    }
    for row in retries:
        original = originals[row["retry_of"]]
        assert original["status"] == "infra_failed" and original["counted"] == "false"
        assert row["status"] == "scored" and row["counted"] == "true"
        if row["source_stage"] == "full-addition-infra-retry-1":
            assert original["failure_class"] in {"agentenv_egress_isolation", "gateway_preemption"}
    assert {(row["trial_key"], row["member_path"]) for row in index} == {
        (row["trial_key"], row["trajectory_path"]) for row in attempts
    }
    assert len(index) == len(attempts)
    counted = defaultdict(list)
    by_config = defaultdict(list)
    for row in attempts:
        if row["counted"] == "true":
            counted[row["config_id"], row["case_key"]].append(row)
            by_config[row["config_id"]].append(row)
    assert len(counted) == len(aggregate) == 72
    for cell in aggregate:
        rows = counted[cell["config"], cell["task_id"]]
        assert len(rows) == int(cell["trials_scored"]) == 3
        assert len({r["trial_index"] for r in rows}) == 3
        assert sum(r["failure_class"] == "output_cap_scored_zero" for r in rows) == int(
            cell["trials_output_cap_failed"]
        )
        for col, field in METRICS.items():
            result = mean(float(row[field]) for row in rows if row[field] != "")
            assert math.isclose(result, float(cell[col]), rel_tol=1e-12), (
                cell["task_id"],
                col,
            )
    cap = [r for r in attempts if r["failure_class"] == "output_cap_scored_zero"]
    assert sum(r["source_stage"] == "full" for r in cap) == 2 and all(
        r["status"] == "agent_failed"
        and r["counted"] == "true"
        and all(float(r[k]) == 0 for k in ("detection", "localization_f1", "rca_f1"))
        for r in cap
    )
    output = csv.writer(sys.stdout, lineterminator="\n")
    output.writerow(["config_id", "trials_scored", *METRICS])
    for config, trials in sorted(by_config.items()):
        assert len(trials) == 72
        means = [mean(float(r[k]) for r in trials) for k in METRICS.values()]
        output.writerow([config, len(trials), *(f"{x:.8f}" for x in means)])


if __name__ == "__main__":
    main()
