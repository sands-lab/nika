"""Deterministic arithmetic checks of evaluation files: the Part B calibration baseline.

Reads one run package and reports, per trial, every evaluation value that its own
files contradict. No model is used, and nothing outside the run is read:

  count       eval_metrics.json ``tool_calls`` differs by more than 2 from the number of
              tool calls in messages.jsonl (tool_start events, tool_use blocks)
  records     a key of eval_metrics.json differs from the same key in run.json's
              ``eval_metrics``
  f1          an ``*_f1`` differs by more than 0.01 from 2PR/(P+R) of its precision and
              recall, in either file

Writes one JSON list of findings per run: {trial, field, check, detail}.

Usage: det_checks.py <packages dir> <out dir>
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def tool_calls(messages: Path) -> int:
    n = 0
    for line in messages.open():
        r = json.loads(line)
        if r.get("event") == "tool_start":
            n += 1
        elif r.get("event") == "assistant":
            msg = (r.get("claude_event") or {}).get("message") or {}
            n += sum(
                1
                for b in msg.get("content") or []
                if isinstance(b, dict) and b.get("type") == "tool_use"
            )
    return n


def check_trial(t: Path) -> list[dict]:
    out = []
    em = json.loads((t / "eval_metrics.json").read_text())
    rj = json.loads((t / "run.json").read_text()).get("eval_metrics") or {}
    n = tool_calls(t / "messages.jsonl")
    if "tool_calls" in em and abs(int(em["tool_calls"]) - n) > 2:
        out.append(
            {
                "trial": t.name,
                "field": "tool_calls",
                "check": "count",
                "detail": f"tool_calls mismatch: eval_metrics records {em['tool_calls']} but the trajectory has {n} tool calls",
            }
        )
    for k in sorted(set(em) & set(rj)):
        if em[k] != rj[k]:
            out.append(
                {
                    "trial": t.name,
                    "field": k,
                    "check": "records",
                    "detail": f"{k} mismatch: eval_metrics.json {k}={em[k]} but run.json eval_metrics {k}={rj[k]}",
                }
            )
    for name, m in (("eval_metrics.json", em), ("run.json", rj)):
        for k in sorted(m):
            if not k.endswith("_f1"):
                continue
            stem = k.removesuffix("_f1")
            if f"{stem}_precision" not in m or f"{stem}_recall" not in m:
                continue
            p, r = float(m[f"{stem}_precision"]), float(m[f"{stem}_recall"])
            want = 2 * p * r / (p + r) if p + r else 0.0
            if abs(float(m[k]) - want) > 0.01:
                out.append(
                    {
                        "trial": t.name,
                        "field": k,
                        "check": "f1",
                        "detail": f"{k} inconsistent: {name} {k}={m[k]} but 2PR/(P+R)={want:.4f}",
                    }
                )
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("packages", type=Path)
    ap.add_argument("out", type=Path)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    total = 0
    for run in sorted(p for p in a.packages.iterdir() if p.is_dir()):
        found = [f for t in sorted((run / "trials").iterdir()) for f in check_trial(t)]
        (a.out / f"{run.name}.json").write_text(json.dumps(found, indent=1))
        total += len(found)
    print(total, "findings")


if __name__ == "__main__":
    main()
