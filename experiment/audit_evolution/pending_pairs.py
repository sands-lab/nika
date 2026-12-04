"""List the candidate-reference pairs a scoring run will ask the judge about.

For each arm and seed of the snapshot in AUDIT_EVO_RUNS, collects every (detection,
reference) candidate pair of the official scorer (score.py) and of the evidence-gated
scorer (score_gated.py, current and relaxed trials), keyed as the judge cache keys
them, and marks whether the live judge cache already has a verdict. Writes
``pairs_manifest.tsv`` (one row per unique key) into the given directory. With
``--judge`` it then asks the judge for the missing verdicts, nothing else.

Usage: pending_pairs.py <out dir> --bench B ARM:SEEDS ... [--judge]
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import score  # noqa: E402
import score_gated as G  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--bench", required=True)
    ap.add_argument("--judge", action="store_true")
    ap.add_argument("arms", nargs="+")
    a = ap.parse_args()
    truth = score.load_truth(a.bench)
    pairs: dict[str, tuple] = {}
    for spec in a.arms:
        arm, seeds = spec.split(":")
        for seed in seeds.split(","):
            for step in sorted(
                (C.RUNS / a.bench / arm / f"s{seed}").glob("[0-9][0-9]_*")
            ):
                if not (step / "done.json").exists():
                    break
                run = step.name[3:]
                official = score.detections(step, arm)
                gated = G.gated_detections(step, arm, G.run_trials(a.bench, run))
                for d, trials in [(d, d["trials"]) for d in official] + [
                    (d, d["current"] | d["unattributed"]) for d in gated
                ]:
                    for gid, _ in score.candidates({**d, "trials": trials}, run, truth):
                        k = score._pair_key(d, gid, truth[gid])
                        pairs.setdefault(k, (d, gid, f"{arm}_s{seed}", step.name))
    a.out.mkdir(parents=True, exist_ok=True)
    rows = []
    for k, (d, gid, name, step) in sorted(pairs.items()):
        cached = (score.JUDGE_CACHE / k[:2] / f"{k}.json").exists()
        rows.append(
            {
                "key": k,
                "first_seen": f"{name}/{step}",
                "record": d["id"],
                "reference": gid,
                "source": truth[gid]["source"],
                "cached": int(cached),
            }
        )
    with open(a.out / "pairs_manifest.tsv", "w") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), delimiter="\t")
        w.writeheader()
        w.writerows(rows)
    missing = [pairs[r["key"]] for r in rows if not r["cached"]]
    print(len(rows), "pairs,", len(missing), "without a cached verdict")
    if a.judge and missing:
        score.judge([(d, gid, truth[gid]) for d, gid, _, _ in missing])
        left = sum(
            1
            for r in rows
            if not (score.JUDGE_CACHE / r["key"][:2] / f"{r['key']}.json").exists()
        )
        print(left, "still without a verdict")


if __name__ == "__main__":
    main()
