"""First and repeat occurrences under evidence-gated scores, per order and tier.

Reads only saved files: the gated score files (``score_gated.py``), the matched
prefixes (``pairs.tsv``), the ground truth, and each run's trial-id list. A defect
occurs in a run when its ground-truth trials for that run intersect the run's t01
trials; the occurrence is ``first`` if the defect occurred in no earlier run of the
order, else ``repeat``. This split depends only on the annotation and the trial lists.
A hit is a defect in the gated ``detected`` set of that arm's step (B1: of the same
run). Every credited id is checked to be an occurrence of its run. Writes
``gated_occurrences.tsv`` and ``gated_occurrence_summary.json`` next to pairs.tsv.

Usage: eval_gated_occurrence.py <eval dir of a gated eval_strata.py run>
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path

os.environ.setdefault("AUDIT_EVO_ALL_PLANTS", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import score  # noqa: E402
from eval_strata import BENCH, tier_names, tiers  # noqa: E402
from score_gated import run_trials  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("eval_dir", type=Path)
    ap.add_argument("--bench", default=BENCH)
    ap.add_argument("--arms", nargs="+", default=["ours2", "ours"])
    a = ap.parse_args()
    ARMS = (*a.arms, "b1")
    truth = score.load_truth(a.bench)
    tier = tiers(truth)
    gated = C.RESULTS / a.bench / "gated"
    pairs = list(csv.DictReader(open(a.eval_dir / "pairs.tsv"), delimiter="\t"))
    b1 = {
        x["run"]: set(x["detected"])
        for x in json.loads((gated / "b1_s0.json").read_text())["steps"]
    }
    rows, outside = [], []
    for order in sorted({p["order"] for p in pairs}):
        runs = [p["run"] for p in pairs if p["order"] == order]
        det = {
            arm: [
                set(x["detected"])
                for x in json.loads((gated / f"{arm}_s{order}.json").read_text())[
                    "steps"
                ][: len(runs)]
            ]
            for arm in a.arms
        }
        det["b1"] = [b1[r] for r in runs]
        seen: set[str] = set()
        for i, run in enumerate(runs):
            visible = run_trials(a.bench, run)
            occurs = {
                g for g, v in truth.items() if set(v["trials"].get(run, [])) & visible
            }
            for arm in ARMS:
                for g in det[arm][i] - occurs:
                    outside.append(f"{arm} s{order} step {i} {g}")
            for g in sorted(occurs):
                rows.append(
                    {
                        "order": order,
                        "step": i,
                        "run": run,
                        "defect": g,
                        "tier": tier[g],
                        "occurrence": "repeat" if g in seen else "first",
                        **{arm: int(g in det[arm][i]) for arm in ARMS},
                    }
                )
            seen |= occurs
    with open(a.eval_dir / "gated_occurrences.tsv", "w") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), delimiter="\t")
        w.writeheader()
        w.writerows(rows)

    def tally(sel):
        return {"n": len(sel), **{arm: sum(r[arm] for r in sel) for arm in ARMS}}

    summary = {"credited_outside_occurrences": outside, "orders": {}}
    for order in ["all"] + sorted({r["order"] for r in rows}):
        sel = [r for r in rows if order == "all" or r["order"] == order]
        summary["orders"][order] = {
            occ: {
                "all": tally([r for r in sel if r["occurrence"] == occ]),
                **{
                    t: tally(
                        [r for r in sel if r["occurrence"] == occ and r["tier"] == t]
                    )
                    for t in tier_names(tier)
                },
            }
            for occ in ("first", "repeat")
        }
    (a.eval_dir / "gated_occurrence_summary.json").write_text(
        json.dumps(summary, indent=2)
    )
    print(json.dumps(summary["orders"]["all"]), len(outside), "credited outside")


if __name__ == "__main__":
    main()
