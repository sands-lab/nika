"""Check returned label tables before any aggregation; fail closed.

For each reviewer's returned labels (one folder per batch), asserts that every labelled
sheet is in the batch plan and in that batch, that no calibration sheet appears, that
no (sheet, pair) row appears twice, and that the header matches the release schema.
Reports, per reviewer and batch, labelled vs planned sheets. Exits 1 on any violation;
an incomplete batch is reported, not counted.

Usage: aggregate_check.py <staging dir> <returned root>  (root/reviewer-N/batch-KK/labels)
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from package_release import LABELS  # noqa: E402

TABLE_KIND = {
    "labels_evidence.tsv": "evidence",
    "labels_candidates.tsv": "candidates",
    "labels_pairs.tsv": "candidates",
    "labels_records.tsv": "records",
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("staging", type=Path)
    ap.add_argument("returned", type=Path)
    a = ap.parse_args()
    ana = a.staging / "analysis" / "batches"
    plan = {
        r["sheet"]: r for r in csv.DictReader(open(ana / "plan.tsv"), delimiter="\t")
    }
    cal = set((ana / "calibration_excluded.txt").read_text().split())
    errors, report = [], {}
    for rdir in sorted(p for p in a.returned.iterdir() if p.is_dir()):
        for bdir in sorted(p for p in rdir.iterdir() if p.is_dir()):
            seen, labelled = Counter(), set()
            for name, cols in LABELS.items():
                f = bdir / "labels" / name
                if not f.exists():
                    continue
                rows = list(csv.DictReader(open(f), delimiter="\t"))
                if f.read_text().split("\n", 1)[0].split("\t") != cols:
                    errors.append(
                        f"{rdir.name}/{bdir.name}/{name}: header differs from the schema"
                    )
                for r in rows:
                    sheet = (
                        f"{TABLE_KIND[name]}/{r['sheet']}"
                        if "/" not in r["sheet"]
                        else r["sheet"]
                    )
                    key = (name, sheet, r.get("pair", ""))
                    seen[key] += 1
                    if sheet in cal:
                        errors.append(
                            f"{rdir.name}/{bdir.name}: calibration sheet {sheet} labelled"
                        )
                    elif sheet not in plan:
                        errors.append(
                            f"{rdir.name}/{bdir.name}: {sheet} not in the plan"
                        )
                    elif plan[sheet]["batch"] != bdir.name:
                        errors.append(
                            f"{rdir.name}/{bdir.name}: {sheet} belongs to {plan[sheet]['batch']}"
                        )
                    if name != "labels_pairs.tsv":
                        labelled.add(sheet)
            errors += [
                f"{rdir.name}/{bdir.name}: duplicate row {k}"
                for k, n in seen.items()
                if n > 1
            ]
            planned = {s for s, r in plan.items() if r["batch"] == bdir.name}
            report[f"{rdir.name}/{bdir.name}"] = {
                "planned": len(planned),
                "labelled": len(labelled & planned),
                "complete": planned <= labelled,
            }
    print(json.dumps({"errors": errors, "batches": report}, indent=1))
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
