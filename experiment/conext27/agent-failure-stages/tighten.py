"""Apply the approved S1 gate and remove provenance conflicts from stage analysis."""

import csv
from collections import Counter
from pathlib import Path

from run_static import read_csv, write_csv


def main():
    previous = read_csv("static_s2.csv")
    included = []
    queue = []
    split = Counter()
    for row in previous:
        source = row["s2_source"]
        if source.startswith("catalog_archive_"):
            continue
        if row["model_queue"] == "1":
            split[source, row["s1"]] += 1
            if source == "no_conclusive_witness_in_relevant_probes" and row["s1"] == "0":
                row |= {"static_s2": "no", "s2_source": "no_s1_or_matched_witness", "model_queue": "0"}
            else:
                queue.append(row)
        included.append(row)
    write_csv("static_s2_final.csv", list(included[0]), included)
    write_csv("model_queue_final.csv", list(included[0]), queue)
    write_csv("model_queue_breakdown.csv", ["old_reason", "s1", "old_count", "final_count"], [
        {"old_reason": reason, "s1": s1, "old_count": count,
         "final_count": count if reason != "no_conclusive_witness_in_relevant_probes" or s1 == "1" else 0}
        for (reason, s1), count in sorted(split.items())
    ])
    family = {r["fault_type"]: r for r in read_csv("witness_feasibility.csv")}
    old_counts = Counter(r["fault_type"] for r in previous)
    counts = Counter((r["fault_type"], r["static_s2"]) for r in included)
    coverage = []
    for fault, definition in family.items():
        yes, no, queued = [counts[fault, key] for key in ("yes", "no", "unresolved")]
        total = yes + no + queued
        coverage.append({
            "fault_type": fault, "family": definition["family"],
            "deterministic_feasibility": definition["deterministic_feasibility"],
            "fault_resource_rows": total, "static_yes": yes, "static_no": no,
            "static_unresolved": queued, "static_decidable_fraction": f"{(yes+no)/total:.6f}",
            "model_queue": queued, "excluded_provenance_conflicts": old_counts[fault] - total,
        })
    write_csv("static_coverage_final.csv", list(coverage[0]), coverage)
    assert len(included) == 1260 and sum(split.values()) == 850
    print(Counter(r["static_s2"] for r in included), "model queue", len(queue))


if __name__ == "__main__":
    main()
