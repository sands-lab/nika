"""Split the formal review into small, self-contained batches; exclude calibration sheets.

Reviewer side (identical for both reviewers, same order):
  <out>/reviewer-N/batch-KK/{sheets/<kind>/*.md, evidence_files/<code>/..., labels/*.tsv,
  EXAMINER_GUIDE.md, README.txt, manifest.sha256}
Each batch holds only its sheets and the evidence folders they link to. Nothing on the
reviewer side marks calibration or strata.

Analysis side (never shown to reviewers), under <staging>/analysis/batches/:
  plan.tsv                 sheet -> kind, batch, position
  calibration_excluded.txt the calibration sheets, labelled in calibration only
  weights.tsv              per opportunity stratum: frame_n, sample_n, opportunities
                           excluded because their evidence sheet or a candidate sheet
                           was a calibration sheet, retained, and weight frame_n/retained
  check_labels.py usage: see aggregate_check.py

Batch sizes: evidence 20 sheets, candidates 40, records 36. Order within a kind is a
seeded shuffle; batches run evidence, then candidates, then records.

Usage: make_batches.py <staging dir> <release dir name> <out dir name>
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import shutil
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from package_release import LABELS, LINK  # noqa: E402

SIZES = {"evidence": 20, "candidates": 40, "records": 36}
SEED = 20261117


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("staging", type=Path)
    ap.add_argument("release")
    ap.add_argument("out")
    a = ap.parse_args()
    st = a.staging
    src = st / a.release / "reviewer-1"
    out = st / a.out
    ana = st / "analysis" / "batches"
    if out.exists() or ana.exists():
        sys.exit("output exists")
    cal = [
        ln
        for ln in (st / "dist" / "reviewer-1" / "CALIBRATION.txt")
        .read_text()
        .splitlines()[1:]
        if ln
    ]
    cal_set = set(cal)
    rng = random.Random(SEED)
    plan, batch_no = [], 0
    for kind in ("evidence", "candidates", "records"):
        sheets = sorted(
            f"{kind}/{p.stem}" for p in (src / "sheets" / kind).glob("*.md")
        )
        sheets = [s for s in sheets if s not in cal_set]
        rng.shuffle(sheets)
        for i in range(0, len(sheets), SIZES[kind]):
            batch_no += 1
            for j, s in enumerate(sheets[i : i + SIZES[kind]]):
                plan.append(
                    {
                        "sheet": s,
                        "kind": kind,
                        "batch": f"batch-{batch_no:02d}",
                        "position": j,
                    }
                )
    for rid in ("reviewer-1", "reviewer-2"):
        for b in sorted({p["batch"] for p in plan}):
            bd = out / rid / b
            rows = [p for p in plan if p["batch"] == b]
            codes = set()
            for p in rows:
                t = bd / "sheets" / f"{p['sheet']}.md"
                t.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(src / "sheets" / f"{p['sheet']}.md", t)
                codes |= set(LINK.findall(t.read_text()))
            for c in sorted(codes):
                for f in (src / "evidence_files" / c).iterdir():
                    tt = bd / "evidence_files" / c / f.name
                    tt.parent.mkdir(parents=True, exist_ok=True)
                    os.link(f, tt)
            (bd / "labels").mkdir()
            for name, cols in LABELS.items():
                (bd / "labels" / name).write_text("\t".join(cols) + "\n")
            shutil.copy(HERE / "EXAMINER_GUIDE.md", bd / "EXAMINER_GUIDE.md")
            (bd / "README.txt").write_text(
                f"{b}: label every sheet under sheets/ by following EXAMINER_GUIDE.md, "
                "in file-name order. Write labels only in labels/ and return that folder.\n"
            )
            files = sorted(x for x in bd.rglob("*") if x.is_file())
            (bd / "manifest.sha256").write_text(
                "".join(
                    f"{hashlib.sha256(x.read_bytes()).hexdigest()}  {x.relative_to(bd)}\n"
                    for x in files
                )
            )
    ana.mkdir(parents=True)
    with open(ana / "plan.tsv", "w") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["sheet", "kind", "batch", "position"],
            delimiter="\t",
            lineterminator="\n",
        )
        w.writeheader()
        w.writerows(plan)
    (ana / "calibration_excluded.txt").write_text("\n".join(cal) + "\n")
    # weights after excluding opportunities that touch a calibration sheet
    samples = list(
        csv.DictReader(
            open(st / "analysis" / "frames" / "samples_opportunities.tsv"),
            delimiter="\t",
        )
    )
    strata = defaultdict(lambda: {"frame_n": 0, "sample_n": 0, "excluded": 0})
    for s in samples:
        c = strata[s["stratum"]]
        c["frame_n"], c["sample_n"] = int(s["frame_n"]), int(s["sample_n"])
        touched = f"evidence/{s['evidence_sheet']}" in cal_set or any(
            f"candidates/{x}" in cal_set for x in s["candidate_sheets"].split(",")
        )
        c["excluded"] += touched
    with open(ana / "weights.tsv", "w") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(
            [
                "stratum",
                "frame_n",
                "sample_n",
                "calibration_excluded",
                "retained",
                "weight",
            ]
        )
        for k, v in sorted(strata.items()):
            r = v["sample_n"] - v["excluded"]
            w.writerow(
                [
                    k,
                    v["frame_n"],
                    v["sample_n"],
                    v["excluded"],
                    r,
                    round(v["frame_n"] / r, 6) if r else "",
                ]
            )
    summary = {
        "batches": sorted({p["batch"] for p in plan}),
        "by_kind": {k: sum(1 for p in plan if p["kind"] == k) for k in SIZES},
        "calibration_excluded": len(cal),
        "strata": {k: dict(v) for k, v in strata.items()},
    }
    (ana / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
