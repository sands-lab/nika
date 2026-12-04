"""Add the scoring dependencies to a snapshot made by freeze_inputs.py.

Copies the ground truth (gt/gt.json), the plant files (planted/manifest.yaml,
planted/out_of_input.json), the starting KB, one trial-id list per run of the
snapshot, and the judge verdicts listed in a key log (AUDIT_EVO_JUDGE_LOG written
while scoring the snapshot). Scoring with AUDIT_EVO_FROZEN=<snapshot> then reads only
the snapshot. Records a sha256 of every added file in ``deps.json``.

Usage: freeze_deps.py <snapshot> --keys <key log> [--bench B]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import score  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("snapshot", type=Path)
    ap.add_argument("--keys", type=Path, required=True)
    ap.add_argument("--bench", default="nika-0.2.0-planted-t01")
    a = ap.parse_args()
    root = a.snapshot
    if C.FROZEN:
        sys.exit(
            "run without AUDIT_EVO_FROZEN: dependencies are copied from the live tree"
        )
    for rel in (
        "gt/gt.json",
        "gt/netopsbench.json",
        "planted/manifest.yaml",
        "planted/out_of_input.json",
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(C.ROOT / rel, root / rel)
    shutil.copytree(C.EMPTY_KB, root / "empty_kb")
    # Scoring settings that would otherwise come from the environment.
    (root / "scoring.json").write_text(
        json.dumps(
            {"all_plants": score.all_plants(), "truth_sources": score.truth_sources()}
        )
    )
    runs = {
        step.name[3:] for step in (root / "runs" / a.bench).glob("*/s*/[0-9][0-9]_*")
    }
    (root / "trials" / a.bench).mkdir(parents=True, exist_ok=True)
    for run in sorted(runs):
        ids = sorted(
            p.name for p in (C.benchmark_dir(a.bench) / run / "trials").iterdir()
        )
        (root / "trials" / a.bench / f"{run}.json").write_text(json.dumps(ids))
    keys = sorted(set(a.keys.read_text().split()))
    missing = []
    for k in keys:
        src = score.JUDGE_CACHE / k[:2] / f"{k}.json"
        if not src.exists():
            missing.append(k)
            continue
        dst = root / "judge_cache" / k[:2] / f"{k}.json"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    files = {}
    for sub in ("gt", "planted", "empty_kb", "trials", "judge_cache", "scoring.json"):
        path = root / sub
        for f in [path] if path.is_file() else sorted(path.rglob("*")):
            if f.is_file():
                files[str(f.relative_to(root))] = hashlib.sha256(
                    f.read_bytes()
                ).hexdigest()
    (root / "deps.json").write_text(
        json.dumps(
            {
                "runs": len(runs),
                "judge_keys": len(keys),
                "judge_keys_missing": missing,
                "files": files,
            },
            indent=2,
        )
    )
    print(root, len(runs), "runs", len(keys), "judge keys", len(missing), "missing")


if __name__ == "__main__":
    main()
