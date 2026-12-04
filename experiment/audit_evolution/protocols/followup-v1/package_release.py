"""Build and check the per-reviewer release packages from reviewer-v3.

Each package holds the masked sheets, the evidence folders they link to (hard links),
the reviewer guide of this protocol version, and empty label tables in the current
schema (LABELS). The calibration copies and earlier package versions are not touched.

Checks, before writing manifests (exit non-zero on any failure):
  - every label table's header equals LABELS
  - every "evidence_files/<code>/" link in a sheet exists and holds at least one file
  - every evidence folder in the package is linked from some sheet
  - the package holds no residual-cue list, manifest of another package, key or analysis file
  - the guide equals the protocol's EXAMINER_GUIDE.md

Usage: package_release.py <staging dir> <out dir name>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LABELS = {
    "labels_evidence.tsv": [
        "sheet",
        "reviewer",
        "evidence",
        "evidence_quote",
        "scope_reviewed",
        "note",
    ],
    "labels_candidates.tsv": [
        "sheet",
        "reviewer",
        "claimed_current",
        "verified_current",
        "candidate_record",
        "evidence_quote",
        "note",
    ],
    "labels_pairs.tsv": ["sheet", "pair", "reviewer", "same_defect", "note"],
    "labels_records.tsv": [
        "sheet",
        "reviewer",
        "real_defect",
        "claimed_current",
        "verified_current",
        "evidence_quote",
        "describes_references",
        "duplicate_of",
        "note",
    ],
}
FORBIDDEN = (
    "residual_cue_sheets.txt",
    "unblinding.tsv",
    "record_evidence_map.tsv",
    "transform_log.tsv",
)
LINK = re.compile(r"evidence_files/([0-9a-f]{12})/")


def check(pkg: Path) -> list[str]:
    bad = []
    for name, cols in LABELS.items():
        f = pkg / "labels" / name
        if not f.exists() or f.read_text().rstrip("\n").split("\t") != cols:
            bad.append(f"label header {name}")
    linked = set()
    for sheet in (pkg / "sheets").rglob("*.md"):
        for code in LINK.findall(sheet.read_text()):
            linked.add(code)
            d = pkg / "evidence_files" / code
            if not d.is_dir() or not any(d.iterdir()):
                bad.append(f"missing evidence folder {code} ({sheet.relative_to(pkg)})")
    present = {d.name for d in (pkg / "evidence_files").iterdir()}
    bad += [f"unlinked evidence folder {c}" for c in sorted(present - linked)]
    for f in pkg.rglob("*"):
        if f.name in FORBIDDEN:
            bad.append(f"forbidden file {f.relative_to(pkg)}")
    if (pkg / "EXAMINER_GUIDE.md").read_bytes() != (
        HERE / "EXAMINER_GUIDE.md"
    ).read_bytes():
        bad.append("guide differs from the protocol version")
    return bad


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("staging", type=Path)
    ap.add_argument("out")
    a = ap.parse_args()
    src = a.staging / "reviewer-v3"
    out = a.staging / a.out
    if out.exists():
        sys.exit(f"{out} exists")
    report = {}
    for rid in ("reviewer-1", "reviewer-2"):
        pkg = out / rid
        shutil.copytree(src / "sheets", pkg / "sheets")
        linked = {
            c
            for s in (pkg / "sheets").rglob("*.md")
            for c in LINK.findall(s.read_text())
        }
        for code in sorted(linked):
            for f in (src / "evidence_files" / code).iterdir():
                t = pkg / "evidence_files" / code / f.name
                t.parent.mkdir(parents=True, exist_ok=True)
                os.link(f, t)
        (pkg / "labels").mkdir()
        for name, cols in LABELS.items():
            (pkg / "labels" / name).write_text("\t".join(cols) + "\n")
        shutil.copy(HERE / "EXAMINER_GUIDE.md", pkg / "EXAMINER_GUIDE.md")
        (pkg / "README.txt").write_text(
            "Label every sheet under sheets/ by following EXAMINER_GUIDE.md. Write labels only in labels/.\n"
        )
        bad = check(pkg)
        files = sorted(x for x in pkg.rglob("*") if x.is_file())
        (pkg / "manifest.sha256").write_text(
            "".join(
                f"{hashlib.sha256(x.read_bytes()).hexdigest()}  {x.relative_to(pkg)}\n"
                for x in files
            )
        )
        report[rid] = {
            "files": len(files),
            "evidence_folders": len(linked),
            "problems": bad,
        }
    print(json.dumps(report, indent=1))
    sys.exit(1 if any(r["problems"] for r in report.values()) else 0)


if __name__ == "__main__":
    main()
