"""Run the WP1 static S2 layer over the verified 0.2.0 trajectory cohort."""

import csv
import json
from collections import Counter
from pathlib import Path

import nika
import yaml

# The Oracle worktree predates the trajectory audit package.
nika.__path__.append("nika/src/nika")
from nika.agents.oracle.plan import row_plans
from nika.problems.rca import RootCause
from nika.workflows.benchmark.trials import case_key_for_row
from nika.workflows.benchmark.resume import benchmark_row_fingerprint

from static_s2 import classify, load_injection
from trajectory import ROOT, read_calls


def read_csv(path):
    with Path(path).open(newline="") as handle:
        return list(csv.DictReader(handle))


def write_csv(path, fields, rows):
    with Path(path).open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fields)
        writer.writeheader()
        writer.writerows(rows)


def root_pairs(roots):
    return {RootCause.model_validate(c).pair_key() for c in roots}


def main():
    cases = {
        (rev, case_key_for_row(case)): case
        for rev in "AB"
        for case in yaml.safe_load(Path(f"inputs/test-{rev}.yaml").read_text())["cases"]
    }
    feasibility = {r["fault_type"]: r for r in read_csv("witness_feasibility.csv")}
    results = []
    conflicts = []
    counts = Counter()
    current = None
    for row in read_csv("s1.csv"):
        sub, rev, task, trial_id, fault, resource_id = (
            row[k] for k in ("submission", "revision", "task", "trial", "fault_type", "resource_id")
        )
        case = cases[rev, task]
        info = feasibility[fault]
        trial_path = ROOT / "trajectories/0.2.0" / sub / "trials" / trial_id
        if current != trial_path:
            current = trial_path
            calls = read_calls(trial_path / "messages.jsonl")
            recorded = json.loads((trial_path / "ground_truth.json").read_text())
            archived_truth_agrees = root_pairs(recorded["root_causes"]) == root_pairs(case["root_causes"])
            run = json.loads((trial_path / "run.json").read_text())
            archived_fingerprint = json.loads(run["benchmark_fingerprint"])
            catalog_fingerprint = json.loads(benchmark_row_fingerprint(case))
            fingerprint_agrees = archived_fingerprint == catalog_fingerprint
            eligible = archived_truth_agrees and fingerprint_agrees
            if not eligible:
                conflicts.append({
                    "submission": sub, "trial": trial_id, "revision": rev,
                    "truth_agrees": int(archived_truth_agrees),
                    "catalog_root_causes": json.dumps(sorted(root_pairs(case["root_causes"]))),
                    "archived_root_causes": json.dumps(sorted(root_pairs(recorded["root_causes"]))),
                    "catalog_fingerprint": json.dumps(catalog_fingerprint, sort_keys=True),
                    "archived_fingerprint": json.dumps(archived_fingerprint, sort_keys=True),
                })
            # Some Oracle plans keep earlier observations in closures. Build a fresh
            # plan per trial so no result can carry across submissions or trials.
            try:
                plans = row_plans(case, release="0.2.0") if eligible else []
            except Exception as exc:
                plans = []
                print(f"Offline Oracle unavailable {rev}/{task}: {type(exc).__name__}: {exc}")
        if not archived_truth_agrees:
            state, evidence, source = "unresolved", [], "catalog_archive_ground_truth_conflict"
        elif not fingerprint_agrees:
            state, evidence, source = "unresolved", [], "catalog_archive_injection_conflict"
        else:
            joined = next(c for c in case["root_causes"]
                          if RootCause.model_validate(c).pair_key() == (resource_id, fault))
            params, expected = load_injection(trial_path / "nika.jsonl", fault, case)
            state, evidence, source = classify(
                calls, fault, joined["resource"], case, task,
                info["deterministic_feasibility"], info["family"], plans, params, expected,
            )
        output_rows = {line for call in calls for line, _ in call.outputs}
        assert set(evidence) <= output_rows and bool(evidence) == (state == "yes"), (sub, trial_id, evidence)
        results.append(row | {"static_s2": state, "s2_evidence_rows": json.dumps(evidence),
                              "s2_source": source, "model_queue": int(state == "unresolved" and eligible)})
        counts[fault, state] += 1
        counts[fault, "model_queue"] += state == "unresolved" and eligible
        counts[fault, "provenance_conflicts"] += not eligible
    assert len(results) == 1275
    write_csv("static_s2.csv", list(results[0]), results)
    summary = []
    for info in feasibility.values():
        fault = info["fault_type"]
        yes, no, unresolved = (counts[fault, k] for k in ("yes", "no", "unresolved"))
        total = yes + no + unresolved
        summary.append({
            "fault_type": fault, "family": info["family"],
            "deterministic_feasibility": info["deterministic_feasibility"],
            "fault_resource_rows": total, "static_yes": yes, "static_no": no,
            "static_unresolved": unresolved, "static_decidable_fraction": f"{(yes + no) / total:.6f}",
            "model_queue": counts[fault, "model_queue"],
            "provenance_conflicts": counts[fault, "provenance_conflicts"],
        })
    write_csv("static_coverage.csv", list(summary[0]), summary)
    queue = [r for r in results if r["model_queue"]]
    write_csv("model_queue.csv", list(results[0]), queue)
    if conflicts:
        write_csv("provenance_conflicts.csv", list(conflicts[0]), conflicts)
    print(Counter(r["static_s2"] for r in results), "model_queue", len(queue))


if __name__ == "__main__":
    main()
