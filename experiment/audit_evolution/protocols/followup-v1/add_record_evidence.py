"""Give every record on candidate and record sheets the evidence files of its trials.

Derives <staging>/reviewer-v3 from reviewer-v2 (masked sheets, unchanged sample). For
each record block, up to 3 of the record's current-run cited trials are chosen by a
seeded draw (the same rule as evidence sheets) and their complete current-run files
are linked under evidence_files/<anonymous trial>/ (the anonymous id is the one the
evidence sheets use, so a trial has one folder). The block gains one line naming the
folders and the scope ("k of n cited trials; complete files"). The trial-to-folder map
is written privately. Writes reviewer-v3/manifest.sha256 and
private/record_evidence_map.tsv.

Usage: add_record_evidence.py <staging dir>
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import random
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))
import common as C  # noqa: E402
from build_frames import BENCH, EVIDENCE_FILES, EVIDENCE_TRIALS, sid  # noqa: E402

BLOCK = re.compile(r"^(- record `([0-9a-f]{12})` .*)$")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("staging", type=Path)
    st = ap.parse_args().staging
    src, dst = st / "reviewer-v2", st / "reviewer-v3"
    if dst.exists():
        raise SystemExit(f"{dst} exists")
    shutil.copytree(src, dst, copy_function=os.link)
    for f in (dst / "manifest.sha256", dst / "residual_cue_sheets.txt"):
        f.unlink(missing_ok=True)
    rows = []
    for kind in ("candidates", "records"):
        for p in sorted((dst / "sheets" / kind).glob("*.md")):
            lines = p.read_text().split("\n")
            run = next(
                re.search(r"Run: `([^`]+)`", x).group(1)
                for x in lines
                if x.startswith("Run: `")
            )
            out, rec = [], None
            for line in lines:
                out.append(line)
                m = BLOCK.match(line)
                if m:
                    rec = m.group(2)
                if rec and line.startswith("  current-run trials: "):
                    trials = [
                        t.strip() for t in line.split(":", 1)[1].split(",") if t.strip()
                    ]
                    chosen = sorted(
                        random.Random(sid("rtrials", p.stem, rec)).sample(
                            trials, min(EVIDENCE_TRIALS, len(trials))
                        )
                    )
                    folders = []
                    for t in chosen:
                        aid = sid("trial", run, t)
                        srcdir = C.benchmark_dir(BENCH) / run / "trials" / t
                        d = dst / "evidence_files" / aid
                        if not d.exists():
                            d.mkdir(parents=True)
                            for name in EVIDENCE_FILES:
                                if (srcdir / name).exists():
                                    os.link(srcdir / name, d / name)
                        folders.append(f"evidence_files/{aid}/")
                        rows.append(
                            {
                                "sheet": f"{kind}/{p.stem}",
                                "record": rec,
                                "run": run,
                                "trial": t,
                                "anon": aid,
                            }
                        )
                    out.append(
                        f"  evidence files: {', '.join(folders)} ({len(chosen)} of {len(trials)} cited trials; complete files)"
                    )
                    rec = None
            p.unlink()  # break the hard link to reviewer-v2 before writing
            p.write_text("\n".join(out))
    with open(st / "private" / "record_evidence_map.tsv", "w") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["sheet", "record", "run", "trial", "anon"],
            delimiter="\t",
            lineterminator="\n",
        )
        w.writeheader()
        w.writerows(rows)
    files = sorted(
        x for x in dst.rglob("*") if x.is_file() and x.name != "manifest.sha256"
    )
    (dst / "manifest.sha256").write_text(
        "".join(
            f"{hashlib.sha256(x.read_bytes()).hexdigest()}  {x.relative_to(dst)}\n"
            for x in files
        )
    )
    print(
        dst,
        len(rows),
        "record-trial links,",
        sum(1 for _ in (dst / "evidence_files").iterdir()),
        "evidence folders",
    )


if __name__ == "__main__":
    main()
