"""Freeze residual-cue flags, derive paired exclusions, and seal the evidence sub-package.

Run after derive_reviewer.py. Nothing is resampled or rescored.

- analysis/residual_flags.tsv: every candidate and record sheet with its residual-cue
  flag (from reviewer-v2/residual_cue_sheets.txt), frozen as they are.
- analysis/opportunity_exclusions.tsv: per sampled opportunity, whether its two
  candidate sheets are both clean. The main candidate comparison uses only
  opportunities with both sheets clean; an opportunity with a cue in either arm's
  sheet leaves the main comparison for both arms.
- analysis/exclusion_summary.json: per stratum, sampled and kept opportunities, the
  exclusion rate, and the arm whose sheet carried the cue; per (arm, status) record
  cell, sampled and flagged record sheets. Full-sample results and the missing-data
  sensitivity are reported beside the main comparison.
- reviewer-evidence/: the evidence sheets, evidence files and an empty evidence label
  table. They hold no arm or candidate material, so this sub-package can be reviewed
  on its own. It has its own manifest.sha256.

Usage: seal_staging.py <staging dir>
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shutil
from collections import defaultdict
from pathlib import Path


def manifest(d: Path) -> None:
    files = sorted(
        x for x in d.rglob("*") if x.is_file() and x.name != "manifest.sha256"
    )
    (d / "manifest.sha256").write_text(
        "".join(
            f"{hashlib.sha256(x.read_bytes()).hexdigest()}  {x.relative_to(d)}\n"
            for x in files
        )
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("staging", type=Path)
    st = ap.parse_args().staging
    ana, rv2 = st / "analysis", st / "reviewer-v2"
    flagged = {x for x in (rv2 / "residual_cue_sheets.txt").read_text().split() if x}
    key = list(csv.DictReader(open(st / "private" / "unblinding.tsv"), delimiter="\t"))
    arm_of = {r["sheet"]: r["arm"] for r in key if r["kind"] == "sheet" and r["arm"]}

    with open(ana / "residual_flags.tsv", "w") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(["sheet", "residual_cue"])
        for s in sorted(arm_of):
            w.writerow([s, int(s in flagged)])

    samples = list(
        csv.DictReader(
            open(ana / "frames" / "samples_opportunities.tsv"), delimiter="\t"
        )
    )
    rows, strata = (
        [],
        defaultdict(lambda: {"sampled": 0, "kept": 0, "cue_ours2": 0, "cue_b1": 0}),
    )
    for s in samples:
        c2, cb = s["candidate_sheets"].split(",")
        f2, fb = f"candidates/{c2}" in flagged, f"candidates/{cb}" in flagged
        keep = not (f2 or fb)
        rows.append(
            {
                "order": s["order"],
                "step": s["step"],
                "run": s["run"],
                "reference": s["reference"],
                "stratum": s["stratum"],
                "weight": s["weight"],
                "cue_sheet_a": int(f2),
                "cue_sheet_b": int(fb),
                "main_comparison": int(keep),
            }
        )
        st_ = strata[s["stratum"]]
        st_["sampled"] += 1
        st_["kept"] += keep
        st_["cue_ours2"] += f2
        st_["cue_b1"] += fb
    with open(ana / "opportunity_exclusions.tsv", "w") as f:
        w = csv.DictWriter(
            f, fieldnames=list(rows[0]), delimiter="\t", lineterminator="\n"
        )
        w.writeheader()
        w.writerows(rows)

    rsamples = list(
        csv.DictReader(open(ana / "frames" / "samples_records.tsv"), delimiter="\t")
    )
    cells = defaultdict(lambda: {"sampled": 0, "flagged": 0})
    for r in rsamples:
        c = cells[f"{r['arm']}:{r['status']}"]
        c["sampled"] += 1
        c["flagged"] += f"records/{r['record_sheet']}" in flagged
    summary = {
        "opportunity_strata": {
            k: {**v, "exclusion_rate": round(1 - v["kept"] / v["sampled"], 3)}
            for k, v in strata.items()
        },
        "record_cells": {
            k: {**v, "flag_rate": round(v["flagged"] / v["sampled"], 3)}
            for k, v in cells.items()
        },
        "rule": "main candidate comparison: opportunities whose two candidate sheets are both clean; "
        "full sample and missing-data sensitivity reported beside it",
    }
    (ana / "exclusion_summary.json").write_text(json.dumps(summary, indent=2))

    ev = st / "reviewer-evidence"
    if ev.exists():
        raise SystemExit(f"{ev} exists")
    shutil.copytree(rv2 / "sheets" / "evidence", ev / "sheets" / "evidence")
    shutil.copytree(rv2 / "evidence_files", ev / "evidence_files")
    (ev / "labels").mkdir()
    shutil.copy(
        rv2 / "labels" / "labels_evidence.tsv", ev / "labels" / "labels_evidence.tsv"
    )
    manifest(ev)
    manifest(ana)
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
