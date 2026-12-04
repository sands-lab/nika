"""Occurrence-level offline evaluation on matched prefixes, with the source of each hit.

For the runs of each order's prefix (``pairs.tsv`` of an ``eval_strata.py`` output),
every (order, step, defect) where the reference annotation places the defect in that
run is one occurrence. An occurrence is ``first`` if the defect is in no earlier run of
the order, else ``repeat``; this split depends only on the annotation, not on any arm.

For each memory-arm hit, the credited detection (same rule as ``score.py``: cached
same-defect verdicts, maximum one-to-one matching per step) is traced to its source:

  auto     an earlier record whose signature fired on this run (audit-final hits)
  agent    a record the agent wrote or merged in this step, or an earlier record whose
           provenance refs the agent extended in this step
  carried  an earlier record credited only through provenance refs from earlier runs;
           trial names do not include the run, so no evidence from this run backs it

Only cached judge verdicts are used; a pair without one counts as not same. Writes
``occurrences.tsv`` and ``occurrence_summary.json`` next to ``pairs.tsv``.

Usage: eval_occurrence.py <eval dir> [--presence t01|any]
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path

import yaml

os.environ.setdefault("AUDIT_EVO_ALL_PLANTS", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import score  # noqa: E402
from eval_strata import BENCH, tiers  # noqa: E402


def cached(d: dict, gid: str, g: dict) -> bool:
    k = score._pair_key(d, gid, g)
    score.log_key(k)
    f = score.JUDGE_CACHE / k[:2] / f"{k}.json"
    return bool(json.loads(f.read_text())["same"]) if f.exists() else False


def refs(step: Path, rid: str) -> set[str]:
    f = step / "review" / "kb" / "issues" / f"{rid}.yaml"
    if not f.exists():
        return set()
    d = yaml.safe_load(f.read_text())
    return {r.split(":")[0] for r in (d.get("provenance") or {}).get("refs") or []}


def credits(step: Path, arm: str, run: str, truth: dict) -> dict[str, str]:
    """Defect -> source of the detection credited for it in this step."""
    ds = [(d, score.candidates(d, run, truth)) for d in score.detections(step, arm)]
    same = [
        [
            g
            for ov, g in sorted(((ov, g) for g, ov in cs), reverse=True)
            if cached(d, g, truth[g])
        ]
        for d, cs in ds
    ]
    done = json.loads((step / "done.json").read_text())
    proposals = {p.removesuffix(".yaml") for p in done.get("proposals") or []}
    prev = None
    if done["index"]:
        prev = sorted(step.parent.glob(f"{done['index'] - 1:02d}_*"))[0]
    hits: dict[str, set[str]] = {}
    audit = step / "audit-final.json"
    if audit.exists():
        for h in json.loads(audit.read_text())["known_issues"]:
            hits.setdefault(h["id"], set()).update(h["trials"])
    out = {}
    for (d, _), g in zip(ds, score.match(same)):
        if not g:
            continue
        run_trials = set(truth[g]["trials"].get(run, []))
        if d["new"] or d["id"] in proposals:
            src = "agent"
        elif (
            prev is not None
            and (refs(step, d["id"]) - refs(prev, d["id"])) & run_trials
        ):
            src = "agent"
        elif hits.get(d["id"], set()) & run_trials:
            src = "auto"
        else:
            src = "carried"
        out[g] = src
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("eval_dir", type=Path)
    ap.add_argument("--presence", choices=["t01", "any"], default="t01")
    a = ap.parse_args()
    truth = score.load_truth(BENCH)
    tier = tiers(truth)
    present: dict[str, set[str]] = {}
    for g, v in truth.items():
        for run, ts in v["trials"].items():
            if (a.presence == "any" and ts) or any(t.endswith("__t01") for t in ts):
                present.setdefault(run, set()).add(g)
    pairs = list(csv.DictReader(open(a.eval_dir / "pairs.tsv"), delimiter="\t"))
    rows = []
    for order in sorted({p["order"] for p in pairs}):
        runs = [p["run"] for p in pairs if p["order"] == order]
        steps = {
            "ours2": sorted(
                (C.RUNS / BENCH / "ours2" / f"s{order}").glob("[0-9][0-9]_*")
            ),
        }
        b1 = {
            p.name[3:]: p for p in (C.RUNS / BENCH / "b1" / "s0").glob("[0-9][0-9]_*")
        }
        seen: set[str] = set()
        for i, run in enumerate(runs):
            src2 = credits(steps["ours2"][i], "ours2", run, truth)
            srcb = credits(b1[run], "b1", run, truth)
            for g in sorted(present.get(run, set())):
                rows.append(
                    {
                        "order": order,
                        "step": i,
                        "run": run,
                        "defect": g,
                        "tier": tier[g],
                        "occurrence": "repeat" if g in seen else "first",
                        "ours2": src2.get(g, ""),
                        "b1": srcb.get(g, ""),
                    }
                )
            seen |= present.get(run, set())
    out = a.eval_dir / f"occurrences_{a.presence}.tsv"
    with open(out, "w") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), delimiter="\t")
        w.writeheader()
        w.writerows(rows)

    def tally(sel):
        return {
            "n": len(sel),
            **{
                f"{arm}_{s}": sum(1 for r in sel if r[arm] == s)
                for arm in ("ours2", "b1")
                for s in ("auto", "agent", "carried")
            },
        }

    summary = {
        occ: {
            "all": tally([r for r in rows if r["occurrence"] == occ]),
            **{
                t: tally([r for r in rows if r["occurrence"] == occ and r["tier"] == t])
                for t in sorted(set(tier.values()))
            },
        }
        for occ in ("first", "repeat")
    }
    (a.eval_dir / f"occurrence_summary_{a.presence}.json").write_text(
        json.dumps(summary, indent=2)
    )
    print(json.dumps(summary["first"]["all"]), json.dumps(summary["repeat"]["all"]))


if __name__ == "__main__":
    main()
