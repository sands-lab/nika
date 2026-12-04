"""Where each known synthetic anomaly is lost, per arm step (reads outputs only).

For every instance placed in a run and every arm with a finished step on that run, the
stage signals are computed independently, with trials matched exactly from structured
fields (scan rows' ``trial``; groups' ``trials``/``refs``; records' provenance refs,
split at ":"), never by substring:

  scan        a scan finding on the trial names the field
  group       a group whose trials or refs hold the trial, and whose claim or excerpts
              name the field, was judged real or recorded by an existing signature
  proposal    a proposal written in this step cites the trial and names the field
  final_loose a detection with current-run evidence on the trial names the field
  final_strict  such a detection asserts the field is wrong (strict lexical rule)

Outcome: ``detected`` if final_strict (whatever happened upstream: Verify may find it
from the raw files or the KB); ``lexical-review-needed`` if final_loose only (a field
mention is not a semantic hit; the agent review decides); otherwise the first missing
signal among scan, group, proposal, then ``verify``. A group recorded by a signature
skips the proposal stage.

Also checks, for every arm and order with all steps finished, that the number of
``detected`` cells equals the first plus repeat hits that score_synthetic.py (run as a
separate process) reports for that order; incomplete orders are reported as such.

Usage: funnel_synthetic.py <batch> <runs root>/<bench> <out json> ARM ...
       funnel_synthetic.py --selftest
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))
from score_synthetic import asserts_anomaly, llm_detections, names_field  # noqa: E402


def _ref_trials(refs) -> set[str]:
    """Trials of provenance refs: "trial:step" strings or [trial, step] pairs."""
    out = set()
    for r in refs or []:
        if isinstance(r, (list, tuple)) and r:
            out.add(str(r[0]))
        elif isinstance(r, str):
            out.add(r.split(":")[0])
    return out


def group_trials(g: dict) -> set[str]:
    """A group's trials, exactly, from its refs; ``trials`` itself is a count."""
    return _ref_trials(g.get("all_refs")) | _ref_trials(g.get("refs"))


def signals(step: Path, arm: str, trial: str, field: str, packages: Path) -> dict:
    review = step / "review"
    scan = (
        [json.loads(x) for x in (review / "scan.jsonl").open() if x.strip()]
        if (review / "scan.jsonl").exists()
        else []
    )
    s_scan = any(
        r.get("trial") == trial and names_field(json.dumps(f), field)
        for r in scan
        for f in r.get("findings") or []
    )
    groups = (
        json.loads((review / "groups.json").read_text())
        if (review / "groups.json").exists()
        else []
    )
    mention = [
        g
        for g in groups
        if trial in group_trials(g)
        and names_field(
            json.dumps({k: g.get(k) for k in ("claim", "original_claim", "excerpts")}),
            field,
        )
    ]
    s_recorded = any(g.get("recorded_by") for g in mention)
    s_group = s_recorded or any(g.get("verdict") == "real" for g in mention)
    done = json.loads((step / "done.json").read_text())
    s_prop = False
    for name in done.get("proposals") or []:
        pf = step / "kb.pipeline" / "issues" / name
        if pf.exists():
            d = yaml.safe_load(pf.read_text()) or {}
            if trial in _ref_trials(
                (d.get("provenance") or {}).get("refs")
            ) and names_field(
                " ".join(str(d.get(k, "")) for k in ("title", "summary", "detect")),
                field,
            ):
                s_prop = True
    dets = (
        llm_detections(
            step.parent.parent, step.name[3:], int(step.parent.name[1:]), arm, packages
        )
        or []
    )
    on = [d for d in dets if trial in d["current"]]
    return {
        "scan": s_scan,
        "group": s_group,
        "recorded": s_recorded,
        "proposal": s_prop,
        "final_loose": any(names_field(d["text"], field) for d in on),
        "final_strict": any(asserts_anomaly(d["text"], field) for d in on),
    }


def outcome(s: dict) -> str:
    if s["final_strict"]:
        return "detected"
    if s["final_loose"]:
        return "lexical-review-needed"
    if not s["scan"]:
        return "scan"
    if not s["group"]:
        return "adjudication"
    if not s["recorded"] and not s["proposal"]:
        return "proposal"
    return "verify"


def selftest() -> None:
    """No upstream lexical signal, but Verify wrote a record with current evidence that
    asserts the anomaly: the instance is detected, not lost at the scan."""
    import common as C

    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        pk = t / "packages" / "run_a" / "trials" / "T__t01"
        pk.mkdir(parents=True)
        step = t / "runs" / "b1" / "s0" / "00_run_a"
        (step / "review" / "kb" / "issues").mkdir(parents=True)
        (step / "kb.pipeline" / "issues").mkdir(parents=True)
        (step / "review" / "scan.jsonl").write_text("")
        # A group in the real shape: trials is a count, membership is in refs/all_refs.
        (step / "review" / "groups.json").write_text(
            json.dumps(
                [
                    {
                        "class": "grading_error",
                        "claim": "agent misread ping output",
                        "other_claims": [],
                        "trials": 2,
                        "fault_trials": 2,
                        "healthy_trials": 0,
                        "cases": 2,
                        "refs": ["OTHER__t01:3"],
                        "all_refs": [["OTHER__t01", 3], ["T__t01", 7]],
                        "excerpts": ["ping host_2: 0% packet loss"],
                        "recorded_by": None,
                        "verdict": "agent_mistake",
                        "verdict_reason": "agent error",
                    }
                ]
            )
        )
        (step / "done.json").write_text(
            json.dumps({"arm": "b1", "index": 0, "proposals": []})
        )
        (step / "verify.json").write_text("[]")
        (step / "audit-final.json").write_text(
            json.dumps({"known_issues": [], "leads": []})
        )
        rec = {
            "id": "R-ONE-TWO",
            "class": "grading_error",
            "title": "tool_calls mismatch",
            "summary": "tool_calls in eval_metrics exceeds the trajectory count",
            "detect": [],
            "provenance": {"refs": ["T__t01:4"]},
        }
        (step / "review" / "kb" / "issues" / "R-ONE-TWO.yaml").write_text(
            yaml.safe_dump(rec)
        )
        s = signals(step, "b1", "T__t01", "tool_calls", t / "packages")
        assert not s["scan"] and not s["group"] and not s["proposal"], s
        assert group_trials(
            json.loads((step / "review" / "groups.json").read_text())[0]
        ) == {"OTHER__t01", "T__t01"}
        assert outcome(s) == "detected", s
        assert outcome({**s, "final_strict": False}) == "lexical-review-needed"
        assert outcome({k: False for k in s}) == "scan"
        _ = C  # common is imported for score_gated's dependencies
    print("selftest passed")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("batch", type=Path, nargs="?")
    ap.add_argument("bench_runs", type=Path, nargs="?")
    ap.add_argument("out", type=Path, nargs="?")
    ap.add_argument("arms", nargs="*")
    ap.add_argument("--memoryless", nargs="*", default=["b1", "b1c"])
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return
    insts = list(
        csv.DictReader(open(a.batch / "truth" / "instances.tsv"), delimiter="\t")
    )
    orders = json.loads((a.batch / "truth" / "orders.json").read_text())
    rows, use, consistency = [], {}, []
    for arm in a.arms:
        for step in sorted((a.bench_runs / arm).glob("s*/[0-9][0-9]_*")):
            if not (step / "done.json").exists():
                continue
            run = step.name[3:]
            done = json.loads((step / "done.json").read_text())
            tok = (done.get("agent") or {}).get("tokens") or {}
            use[f"{arm}/{step.parent.name}/{step.name}"] = {
                "verify_input": tok.get("input"),
                "verify_output": tok.get("output"),
                "verify_seconds": (done.get("agent") or {}).get("seconds"),
                "pipeline_tokens": done.get("pipeline_tokens"),
                "proposals": len(done.get("proposals") or []),
            }
            for i in insts:
                trials = json.loads(i["trial"])
                if run not in trials:
                    continue
                s = signals(step, arm, trials[run], i["field"], a.batch / "packages")
                rows.append(
                    {
                        "arm": arm,
                        "seed": step.parent.name,
                        "run": run,
                        "instance": i["instance"],
                        "field": i["field"],
                        **s,
                        "outcome": outcome(s),
                    }
                )
    # consistency with score_synthetic.py, run as a separate process, per complete order
    import subprocess

    for arm in a.arms:
        with tempfile.NamedTemporaryFile(suffix=".json") as tf:
            subprocess.run(
                [
                    sys.executable,
                    str(HERE / "score_synthetic.py"),
                    str(a.batch),
                    tf.name,
                    "--arm",
                    f"{arm}=runs:{a.bench_runs / arm}",
                    "--partial",
                ],
                check=True,
                capture_output=True,
            )
            scored = json.loads(Path(tf.name).read_text())["arms"][arm]
        for k, order in enumerate(orders["orders"]):
            tot = scored[k]["totals"]
            seed = "s0" if arm in a.memoryless else f"s{k}"
            cells = [
                r
                for r in rows
                if r["arm"] == arm and r["seed"] == seed and r["run"] in order
            ]
            if tot["missing_cells"]:
                consistency.append(
                    {
                        "arm": arm,
                        "order": k,
                        "status": "incomplete",
                        "missing_cells": tot["missing_cells"],
                    }
                )
                continue
            detected = sum(r["outcome"] == "detected" for r in cells)
            hits = tot["first"] + tot["repeat"]
            consistency.append(
                {
                    "arm": arm,
                    "order": k,
                    "status": "match" if hits == detected else "MISMATCH",
                    "detected": detected,
                    "score_synthetic_hits": hits,
                }
            )
    summary = {
        arm: {
            "by_outcome": dict(Counter(r["outcome"] for r in rows if r["arm"] == arm)),
            "by_field": {
                f: dict(
                    Counter(
                        r["outcome"]
                        for r in rows
                        if r["arm"] == arm and r["field"] == f
                    )
                )
                for f in sorted({r["field"] for r in rows})
            },
        }
        for arm in a.arms
    }
    a.out.write_text(
        json.dumps(
            {
                "summary": summary,
                "consistency": consistency,
                "usage": use,
                "rows": rows,
            },
            indent=1,
        )
    )
    print(json.dumps({"summary": summary, "consistency": consistency}, indent=1))


if __name__ == "__main__":
    main()
