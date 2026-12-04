"""Join scored WP7 DSH metadata to the frozen Test slot inventory."""

import csv
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LEADERBOARD = ROOT / "leaderboard" / "dsh"
SCORES = ("detection_score", "localization_f1", "rca_f1")


def rows(path):
    with path.open(newline="") as file:
        return list(csv.DictReader(file))


def write_csv(path, records):
    temp = path.with_suffix(".tmp")
    with temp.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)
    temp.replace(path)


def source(run_root, trial, trial_id, expected_id):
    identity = json.loads((run_root / "run.json").read_text())
    session = json.loads((trial / "run.json").read_text())
    assert identity["run_id"] == expected_id and session["benchmark_run_id"] == expected_id
    assert session["trial_id"] == trial_id and identity["agent_type"] == "cli.dsh"
    return identity


def record_wp7_closeout(summary, main_source):
    local = [row for row in summary if row["run_by"] == "WP7"]
    scored = [row for row in local if all(row[field] for field in SCORES)]
    if len(scored) != 231:
        return
    means = {
        field: str(sum((Decimal(row[field]) for row in scored), Decimal(0)) / len(scored))
        for field in SCORES
    }
    report = dict(
        scored_wp7_slots=len(scored), official_slots=255,
        outcomes=Counter(row["outcome"] for row in local),
        means=means, main_original_run_id=main_source["original_run_id"],
        main_run_root=main_source["run_root"], source_runs="leaderboard/dsh/source_runs.csv",
    )
    path = LEADERBOARD / "wp7-closeout.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(report, indent=2) + "\n")
    temp.replace(path)


def main():
    catalog = json.loads((ROOT / "release-test-catalog.json").read_text())
    official = {row["task_id"] for row in catalog}
    wp7 = {row["task_id"] for row in rows(ROOT / "live-cohort.csv")}
    local = {row["trial_id"]: row for row in rows(ROOT / "summary-DSH-WP7-231.csv")}
    assert len(official) == 85 and len(wp7) == 77 and wp7 < official and len(local) == 231
    summary = []
    provenance = []
    retained = []
    for number in (1, 2, 3):
        for case in sorted(official):
            trial_id = f"{case}__t{number:02d}"
            local_row = local[trial_id] if case in wp7 else {}
            outcome = local_row.get("outcome", "awaiting_independent_provenance")
            metrics = {key: local_row.get(key, "") for key in SCORES}
            recorded = all(metrics.values())
            score_row = dict(task_id=case, trial=number, trial_id=trial_id, outcome=outcome,
                             run_by="WP7" if case in wp7 else "", attempt=local_row.get("attempt", ""),
                             host=local_row.get("host", ""), known_cost_usd=local_row.get("known_cost_usd", ""),
                             unknown_cost_requests=local_row.get("unknown_cost_requests", ""),
                             result_path=local_row.get("result_path", ""), **metrics)
            summary.append(score_row)
            trial = ROOT / score_row["result_path"] if score_row["result_path"] else None
            result = dict(task_id=case, trial=number, trial_id=trial_id, installation=score_row["run_by"],
                          host=score_row["host"], outcome=outcome, scored=int(recorded), main_run_root=0,
                          original_run_id=local_row.get("original_run_id", ""),
                          original_run_root=local_row.get("origin_run_root", ""), run_root="", run_json="",
                          prior_attempt_path=local_row.get("prior_attempt_path", ""))
            if trial and recorded:
                run = trial.parents[1]
                identity = source(run, trial, trial_id, result["original_run_id"])
                result.update(run_root=str(run), run_json=str(run / "run.json"))
                if score_row["attempt"] == "reused":
                    retained.append((identity["created_at"], result))
            provenance.append(result)
    assert len(summary) == len(provenance) == 255 and len(retained) == 18
    _, main_source = min(retained, key=lambda item: item[0])
    main_source["main_run_root"] = 1
    LEADERBOARD.mkdir(exist_ok=True)
    write_csv(ROOT / "summary-DSH-255.csv", summary)
    write_csv(LEADERBOARD / "source_runs.csv", provenance)
    record_wp7_closeout(summary, main_source)
    print(f"Recorded {sum(row['scored'] for row in provenance)}/255 sourced scores.")
    print(f"Designated original DSH run ID {main_source['original_run_id']}.")


if __name__ == "__main__":
    main()
