"""Check that arms consumed the same exogenous pipeline output for each run.

Only memory-independent stages must match across arms: the scan findings
(review/scan.jsonl), the groups built from them (review/groups.json), and the verdict
on every group that both arms judged (review/verdicts.json, compared per group key).
Which groups an arm judges, normalization, cohort history, curation and Verify depend
on the arm's own knowledge base and are treatment effects; they are not compared.
Normalization of the compared files keeps only content: scan rows sorted by (trial,
sample) with their findings sorted, and timing, token, cache and call metadata removed.
Each run gets a status: match, mismatch, or incomplete (an expected arm or a stage
output is missing, or the arms share no verdict key). Prints JSON; exits 0 only if
every run matches, 1 on any mismatch, 2 if something is incomplete.

Usage: compare_scan_inputs.py <runs root>/<bench> ARM ...
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

META = {
    "sec",
    "cached",
    "tokens",
    "prompt_tokens",
    "completion_tokens",
    "http_attempts",
    "requests",
    "truncated",
    "response",
    "error",
}


def strip(o):
    if isinstance(o, dict):
        return {k: strip(v) for k, v in sorted(o.items()) if k not in META}
    if isinstance(o, list):
        return [strip(v) for v in o]
    return o


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:16]


def scan_hash(review: Path) -> str | None:
    f = review / "scan.jsonl"
    if not f.exists():
        return None
    rows = [strip(json.loads(line)) for line in f.open() if line.strip()]
    for r in rows:
        r["findings"] = sorted(
            (r.get("findings") or []), key=lambda x: json.dumps(x, sort_keys=True)
        )
    rows.sort(key=lambda r: (r.get("trial", ""), r.get("sample", 0)))
    return digest(rows)


GROUP_FIELDS = (
    "class",
    "claim",
    "other_claims",
    "trials",
    "fault_trials",
    "healthy_trials",
    "cases",
    "environments",
    "sample_agreement",
    "refs",
    "all_refs",
    "excerpts",
)


def groups_hash(f: Path) -> str | None:
    """Groups as built from the scans, before any arm's KB or verdict touches them.

    ``recorded_by`` (the arm's signatures), ``verdict``/``verdict_reason`` and the claim
    a real verdict rewrites are treatment effects: the original claim is used instead.
    """
    if not f.exists():
        return None
    out = []
    for g in json.loads(f.read_text()):
        g = dict(g)
        if "original_claim" in g:
            g["claim"] = g["original_claim"]
        out.append({k: g.get(k) for k in GROUP_FIELDS})
    out.sort(key=lambda g: json.dumps(g, sort_keys=True))
    return digest(out)


def json_hash(f: Path) -> str | None:
    return digest(strip(json.loads(f.read_text()))) if f.exists() else None


def builtin_hash(review: Path) -> str | None:
    """Built-in signature hits of the audit report: (issue id, sorted trials)."""
    f = review / "audit.json"
    if not f.exists():
        return None
    r = json.loads(f.read_text())
    hits = sorted(
        (h["id"], sorted(h.get("trials") or [])) for h in r.get("known_issues", [])
    )
    return digest(hits)


LAYERS = ("builtin_hits", "scan", "groups")


def outputs(review: Path) -> dict:
    """The memory-independent output of one step's review stage."""
    return {
        "builtin_hits": builtin_hash(review),
        "scan": scan_hash(review),
        "groups": groups_hash(review / "groups.json"),
        "verdicts": verdicts(review / "verdicts.json"),
    }


def judge_prompt_hash(kb_dir: Path) -> str:
    """Hash of the adjudication system prompt a KB produces (taxonomy and policy)."""
    from nika.audit.adjudicate import system_prompt
    from nika.audit.kb import load_kb

    return digest(system_prompt(load_kb(kb_dir)))


def diff_outputs(want: dict, review: Path, prompt_unchanged: bool = True) -> list[str]:
    """Problems with a step's output against a reference, in pipeline order.

    A missing stage output is a problem ("missing <layer>"), never a match. When the
    step's judge prompt equals the reference's, every verdict key of the step must
    exist in the reference with the same verdict; a step that judged groups but shares
    no key with the reference cannot pass. When the step's KB changed the judge prompt,
    its verdicts carry new keys: a treatment effect, not compared.
    """
    got = outputs(review)
    bad = []
    for k in LAYERS:
        if want.get(k) is None or got[k] is None:
            bad.append(f"missing {k}")
        elif want[k] != got[k]:
            bad.append(k)
    if not (review / "verdicts.json").exists():
        bad.append("missing verdicts")
    elif prompt_unchanged:
        ref = want.get("verdicts", {})
        absent = [k for k in got["verdicts"] if k not in ref]
        differ = [
            k for k in got["verdicts"] if k in ref and ref[k] != got["verdicts"][k]
        ]
        bad += [f"verdict key not in reference {k[:12]}" for k in absent[:5]]
        bad += [f"verdict {k[:12]}" for k in differ[:5]]
    return bad


def verdicts(f: Path) -> dict[str, str]:
    """Group key -> verdict label."""
    if not f.exists():
        return {}
    d = json.loads(f.read_text())
    return {
        k: (v.get("verdict") if isinstance(v, dict) else str(v)) for k, v in d.items()
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("bench_runs", type=Path)
    ap.add_argument("arms", nargs="+")
    a = ap.parse_args()
    steps = {}
    for arm in a.arms:
        for d in sorted((a.bench_runs / arm).glob("s*/[0-9][0-9]_*")):
            if (d / "review" / "scan.jsonl").exists():
                steps.setdefault(d.name[3:], {})[arm] = d / "review"
    # A registered Part B bench: every run of its batch is expected.
    import os

    sys.path.insert(0, str(HERE.parents[1]))
    import common as C

    reg = json.loads(C.PARTB_REGISTRY.read_text()).get(a.bench_runs.name)
    if reg:
        for run in os.listdir(Path(reg["batch"]) / "packages"):
            steps.setdefault(run, {})
    report, status = {}, {}
    for run, by_arm in sorted(steps.items()):
        missing_arms = sorted(set(a.arms) - set(by_arm))
        outs = {arm: outputs(r) for arm, r in by_arm.items()}
        layers = {}
        for k in LAYERS:
            vals = [o[k] for o in outs.values()]
            if missing_arms or any(v is None for v in vals):
                layers[k] = "incomplete"
            else:
                layers[k] = "match" if len(set(vals)) == 1 else "mismatch"
        common = (
            set.intersection(*(set(o["verdicts"]) for o in outs.values()))
            if outs
            else set()
        )
        disagree = sorted(
            c for c in common if len({o["verdicts"][c] for o in outs.values()}) > 1
        )
        if missing_arms or not common:
            layers["verdicts_on_common_keys"] = "incomplete"
        else:
            layers["verdicts_on_common_keys"] = "mismatch" if disagree else "match"
        first = next((k for k, v in layers.items() if v != "match"), None)
        st = (
            "match"
            if first is None
            else ("mismatch" if "mismatch" in layers.values() else "incomplete")
        )
        status[run] = st
        report[run] = {
            "status": st,
            "layers": layers,
            "first_problem": first,
            "missing_arms": missing_arms,
            "common_verdict_keys": len(common),
            "verdict_disagreements": disagree[:20],
            "hashes": {arm: {k: o[k] for k in LAYERS} for arm, o in outs.items()},
        }
    counts = {
        s_: sum(1 for v in status.values() if v == s_)
        for s_ in ("match", "mismatch", "incomplete")
    }
    print(
        json.dumps(
            {
                "runs": len(report),
                "status_counts": counts,
                "runs_detail": report,
            },
            indent=1,
        )
    )
    sys.exit(
        0
        if counts["match"] == len(report) and report
        else (1 if counts["mismatch"] else 2)
    )


if __name__ == "__main__":
    main()
