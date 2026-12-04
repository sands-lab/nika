"""Content-free usage of every step in a scoring snapshot, from the live run logs.

One row per arm, seed and step of the snapshot: the original token usage of the
pipeline's calls (scan, adjudication, cohort scan, cohort judge), as recorded when the
call was first made, with how many were served from the shared cache in this step;
and the Verify agent's seconds, tokens, turns and end state. No model content is
copied. Writes ``usage.tsv`` into the snapshot.

Usage: usage_summary.py <snapshot> [--bench B]
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402

LIVE = C.ROOT / "runs" / C.MODEL_TAG


def _lines(f: Path):
    if f.exists():
        for line in f.open():
            if line.strip():
                yield json.loads(line)


def calls(review: Path) -> dict:
    out = {}
    s = list(_lines(review / "scan-calls.jsonl"))
    out["scan_calls"] = len(s)
    out["scan_cached"] = sum(1 for r in s if r.get("cached"))
    out["scan_in"] = sum(r.get("prompt_tokens") or 0 for r in s)
    out["scan_out"] = sum(r.get("completion_tokens") or 0 for r in s)
    v = [r.get("result") or {} for r in _lines(review / "verdicts-calls.jsonl")]
    out["adj_calls"] = len(v)
    out["adj_cached"] = sum(1 for r in v if r.get("cached"))
    out["adj_in"] = sum((r.get("tokens") or [0, 0])[0] for r in v)
    out["adj_out"] = sum((r.get("tokens") or [0, 0])[1] for r in v)
    for name, f in (
        ("cohort_scan", "cohort-scan-cache-calls.jsonl"),
        ("cohort_judge", "cohort-judge-cache-calls.jsonl"),
    ):
        rows = [r.get("result") or {} for r in _lines(review / f)]
        out[f"{name}_calls"] = len(rows)
        out[f"{name}_in"] = sum(r.get("prompt_tokens") or 0 for r in rows)
        out[f"{name}_out"] = sum(r.get("completion_tokens") or 0 for r in rows)
    return out


def agent(step: Path) -> dict:
    done = json.loads((step / "done.json").read_text())
    ag = done.get("agent") or {}
    tok = ag.get("tokens") or {}
    turns, subtype = None, None
    for r in _lines(step / "agent.jsonl") if (step / "agent.jsonl").exists() else []:
        if r.get("type") == "result":
            turns, subtype = r.get("num_turns"), r.get("subtype")
    return {
        "proposals": len(done.get("proposals") or []),
        "verify_seconds": ag.get("seconds"),
        "verify_in": tok.get("input"),
        "verify_out": tok.get("output"),
        "verify_cache_read": tok.get("cache_read"),
        "verify_turns": turns,
        "verify_end": subtype or ag.get("stopped"),
        "verify_no_decisions": bool(ag.get("undecided")),
        "alias": done.get("alias"),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("snapshot", type=Path)
    ap.add_argument("--bench", default="nika-0.2.0-planted-t01")
    a = ap.parse_args()
    rows = []
    for snap in sorted((a.snapshot / "runs" / a.bench).glob("*/s*/[0-9][0-9]_*")):
        arm, seed = snap.parent.parent.name, snap.parent.name
        step = LIVE / a.bench / arm / seed / snap.name
        row = {
            "arm": arm,
            "seed": seed[1:],
            "step": snap.name[:2],
            "run": snap.name[3:],
        }
        row.update(agent(step))
        row.update(calls(step / "review") if arm != "b3" else {})
        rows.append(row)
    fields = list(max(rows, key=len))
    with open(a.snapshot / "usage.tsv", "w") as f:
        w = csv.DictWriter(f, fieldnames=fields, delimiter="\t", restval="")
        w.writeheader()
        w.writerows(rows)
    print(a.snapshot / "usage.tsv", len(rows), "rows")


if __name__ == "__main__":
    main()
