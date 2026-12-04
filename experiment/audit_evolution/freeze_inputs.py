"""Freeze the scoring inputs of finished replay steps into a snapshot.

Copies, for each arm and seed, every finished step's scoring inputs (done.json,
verify.json, audit-final.json, findings.json, review/kb/issues, kb.pipeline/issues)
to ``<ROOT>/frozen/<tag>/runs/<bench>/<arm>/s<seed>/``. The Verify decisions are then
normalized in the copy (replay.collect_decisions), never in the live runs. Writes
``manifest.json`` with the code commit, a sha256 of every copied file, and the judge
cache size. Score from the snapshot with AUDIT_EVO_RUNS=<snapshot>/runs and
AUDIT_EVO_RESULTS=<snapshot>/results.

Usage: freeze_inputs.py --tag TAG ARM:SEEDS ... (e.g. b1:0 ours:0,1,2 ours2:0,1,2)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import replay  # noqa: E402
import score  # noqa: E402

FILES = [
    "done.json",
    "verify.json",
    "verify.raw.json",
    "audit-final.json",
    "findings.json",
]
DIRS = ["review/kb/issues", "kb.pipeline/issues"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--bench", default="nika-0.2.0-planted-t01")
    ap.add_argument("arms", nargs="+")
    a = ap.parse_args()
    root = C.ROOT / "frozen" / a.tag
    if root.exists():
        sys.exit(f"{root} exists; snapshots are not overwritten")
    files: dict[str, str] = {}
    steps_of: dict[str, int] = {}
    for spec in a.arms:
        arm, seeds = spec.split(":")
        for seed in seeds.split(","):
            src = C.RUNS / a.bench / arm / f"s{seed}"
            dst = root / "runs" / a.bench / arm / f"s{seed}"
            n = 0
            for step in sorted(src.glob("[0-9][0-9]_*")):
                if not (step / "done.json").exists():
                    break
                out = dst / step.name
                for name in FILES:
                    if (step / name).exists():
                        out.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(step / name, out / name)
                for sub in DIRS:
                    if (step / sub).exists():
                        shutil.copytree(step / sub, out / sub)
                replay.collect_decisions(out)
                n += 1
            steps_of[f"{arm}_s{seed}"] = n
    for f in sorted(root.rglob("*")):
        if f.is_file():
            files[str(f.relative_to(root))] = hashlib.sha256(f.read_bytes()).hexdigest()
    commit = subprocess.run(
        ["git", "-C", str(Path(__file__).parent), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    manifest = {
        "tag": a.tag,
        "bench": a.bench,
        "code_commit": commit,
        "steps": steps_of,
        "judge_cache_entries": sum(1 for _ in score.JUDGE_CACHE.rglob("*.json")),
        "files": files,
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(root, steps_of, len(files), "files")


if __name__ == "__main__":
    main()
