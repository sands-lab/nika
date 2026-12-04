"""Phase A for a Part B batch: fix the memory-independent pipeline output once.

Runs the review stage (stage_review.py) with the built-in KB and no history on every
run of a registered Part B bench, exactly as an arm's step would, into
<batch>/phase_a/<run>/review/. Scans and verdicts land in the shared content cache, so
every arm's later step reads the same scans and the same verdict for each group.
Writes <batch>/phase_a/shared_outputs.json: per run, the normalized hashes of the scan
findings and groups and the verdict of every group (compare_scan_inputs.py), and its
sha256 in shared_outputs.sha256. The replay refuses to run Verify on a pilot step
whose memory-independent output differs from this file.

Usage: partb_phase_a.py <bench> [--workers 4 --judge-workers 4]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))
import common as C  # noqa: E402
from compare_scan_inputs import outputs  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("bench")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--judge-workers", type=int, default=4)
    ap.add_argument("--runs", nargs="*", help="only these runs (development checks)")
    a = ap.parse_args()
    C.check_partb_bench(a.bench, "b1")
    reg = json.loads(C.PARTB_REGISTRY.read_text())[a.bench]
    out = Path(reg["batch"]) / "phase_a"
    shared = {}
    runs = sorted(p.name for p in C.benchmark_dir(a.bench).iterdir() if p.is_dir())
    for run in [r for r in runs if not a.runs or r in a.runs]:
        review = out / run / "review"
        if not (review / "summary.json").exists():
            review.parent.mkdir(parents=True, exist_ok=True)
            cmd = [
                str(C.PYTHON),
                str(HERE.parents[1] / "stage_review.py"),
                str(C.benchmark_dir(a.bench) / run),
                "--workdir",
                str(review),
                "--kb",
                str(C.EMPTY_KB),
                "--repo",
                str(C.REPO),
                "--samples",
                "3",
                "--workers",
                str(a.workers),
                "--judge-workers",
                str(a.judge_workers),
            ]
            env = C.llm_env(C.ALIAS[C.MODEL_TAG]) | {"PATH": "/usr/bin:/bin"}
            with open(out / run / "review.log", "w") as log:
                rc = subprocess.run(
                    cmd, env=env, stdout=log, stderr=subprocess.STDOUT
                ).returncode
            if rc:
                sys.exit(f"phase A failed on {run}")
        shared[run] = outputs(review)
    f = out / "shared_outputs.json"
    f.write_text(json.dumps(shared, indent=1, sort_keys=True) + "\n")
    (out / "shared_outputs.sha256").write_text(
        hashlib.sha256(f.read_bytes()).hexdigest() + "\n"
    )
    print(f, len(shared), "runs")


if __name__ == "__main__":
    main()
