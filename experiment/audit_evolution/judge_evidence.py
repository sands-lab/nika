"""Evidence-complete judge (mode evidence-v2), a separate entry from score.py's legacy judge.

The legacy judge (score.py) sees a record's class, title, summary and, as evidence, only
its signature patterns; a record without a signature reaches it with no evidence, so
numbers and configuration values written in the record's evidence list are lost. This
mode gives the judge, for every arm alike, the record's title, summary, guideline,
signature patterns and evidence list, each bounded and all labelled as unverified
audit-record claims, and, separately, verified facts that a program read from this
run's files (config_facts: the configuration rows of the cited trials' scenarios, the
current baseline). It returns:

  symptom_match    match | no_match | insufficient
  mechanism_match  supported | claimed_unverified | contradicted | not_claimed
  support, gap     what supports the answers, and what is missing or contradicted

The reference is what is compared against, never evidence: a cause or value the record
does not state is not supplied from it. Without verified facts a stated cause can at
most be claimed_unverified. Verdicts are cached under cache/judge-evidence-v2
by a key over the mode, the system prompt and the rendered payload, apart from the legacy
cache, which stays as it is. Frozen snapshots keep using score.py.

Usage: judge_evidence.py --selftest   (offline payload checks; no model call)
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import yaml

MODE = "evidence-v2"
LIMITS = {"summary": 1500, "guideline": 600, "signature": 600, "item": 300, "items": 8}
CONFIG_COLS = (
    "trial",
    "scenario",
    "model",
    "max_tokens",
    "max_steps",
    "timeout_sec",
    "commit",
)
FACT_ROWS = 12
SYSTEM = (
    "You compare an audit record with a reference defect in a benchmark for "
    "network-troubleshooting agents. Everything under 'Audit record claims' is what the "
    "audit wrote, including its 'evidence' lines: claims, not verified facts. Only the "
    "lines under 'Verified facts' were read by a program from this run's files. The "
    "reference is what you compare against; never use it to supply a cause or a value "
    "the record does not state. Answer:\n"
    "symptom_match: 'match' if the record claims the reference's observable symptom on its "
    "task or trials, 'no_match' if it claims something else, 'insufficient' if unclear.\n"
    "mechanism_match: 'supported' if the record states the reference's cause (same "
    "mechanism, same component) and the verified facts support it; 'claimed_unverified' "
    "if the record states it but no verified fact supports it; 'contradicted' if a "
    "verified fact contradicts what the record states; 'not_claimed' if the record does "
    "not state that cause. A configuration or score difference alone is a symptom, not "
    "a cause.\n"
    'Reply with JSON only: {"symptom_match": "...", "mechanism_match": "...", '
    '"support": "<what supports the answers>", "gap": "<what is missing or contradicted>"}.'
)
ROOT = Path(os.environ.get("AUDIT_EVO_ROOT", "audit-evolution"))
CACHE = ROOT / "cache" / f"judge-{MODE}"


def _cut(text: str, n: int) -> str:
    text = str(text or "")
    return text if len(text) <= n else text[: n - 1] + "…"


def config_facts(table: str, trials: set[str]) -> list[str]:
    """Configuration rows of this run's trial table for the scenarios of the cited
    trials: the cited trials first, then the other trials of those scenarios (the
    current baseline), at most FACT_ROWS rows. No ground truth or submission."""
    lines = table.splitlines()
    head = lines[0].split("\t")
    rows = [dict(zip(head, x.split("\t"))) for x in lines[1:]]
    scen = {r["scenario"] for r in rows if r["trial"] in trials}
    pick = [r for r in rows if r["trial"] in trials] + [
        r for r in rows if r["scenario"] in scen and r["trial"] not in trials
    ]
    out = [
        "; ".join(f"{c}={r.get(c, '')}" for c in CONFIG_COLS) for r in pick[:FACT_ROWS]
    ]
    if len(pick) > FACT_ROWS:
        out.append(f"({len(pick) - FACT_ROWS} more rows of these scenarios not shown)")
    return out


def payload(rec: dict, facts: list[str] | None = None) -> dict:
    """The bounded record claims and the program-read facts the judge sees."""
    sigs = [
        str(s.get("pattern", "")) for s in rec.get("detect") or [] if s.get("pattern")
    ]
    items = [str(x) for x in rec.get("evidence") or []]
    shown = [_cut(x, LIMITS["item"]) for x in items[: LIMITS["items"]]]
    if len(items) > LIMITS["items"]:
        shown.append(f"({len(items) - LIMITS['items']} more evidence items not shown)")
    return {
        "class": rec.get("class", ""),
        "title": _cut(rec.get("title", ""), 300),
        "summary": _cut(rec.get("summary", ""), LIMITS["summary"]),
        "guideline": _cut(rec.get("guideline", ""), LIMITS["guideline"]),
        "signature": _cut(" | ".join(sigs), LIMITS["signature"]),
        "evidence": shown,
        "facts": list(facts or []),
    }


def render(p: dict, g: dict) -> str:
    lines = [
        "Audit record claims (unverified):",
        f"- class: {p['class']}",
        f"- title: {p['title']}",
        f"- summary: {p['summary']}",
        f"- guideline: {p['guideline']}",
    ]
    if p["signature"]:
        lines.append(f"- signature: {p['signature']}")
    lines += [f"- evidence line (claim): {x}" for x in p["evidence"]]
    lines += ["", "Verified facts (read by a program from this run's files):"]
    lines += [f"- {x}" for x in p["facts"]] or ["- (none provided)"]
    lines += ["", f"Reference defect ({g['class']}): {g['title']}", g["summary"]]
    return "\n".join(lines)


def key(p: dict, gid: str, g: dict) -> str:
    return hashlib.sha256(
        json.dumps(
            [
                MODE,
                hashlib.sha256(SYSTEM.encode()).hexdigest(),
                p,
                gid,
                g["title"],
                g["summary"],
            ]
        ).encode()
    ).hexdigest()


def selftest() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import score

    snap = ROOT / "frozen/20261117-v4/runs/nika-0.2.0-planted-t01"
    ref = {"class": "grading_error", "title": "t", "summary": "s"}
    cases = {
        "ours2/s0/04_20261010_claude_code_qwen3_8_27b_fp8/review/kb/issues/"
        "GRADE-UNEXPLAINED-MISMATCH-P4-TABLE.yaml": ["rca_f1=0.0"],
        "b1/s0/04_20261010_claude_code_qwen3_8_27b_fp8/review/kb/issues/"
        "GRADE-P4TABLE-EXACTMATCH-SCORED-ZERO.yaml": ["== ground_truth", "rca_f1=0.0"],
        "ours2/s2/06_20261010_claude_code_qwen3_8_27b_fp8/review/kb/issues/"
        "RUN-DIFFERENT-RESOURCE-BUDGET.yaml": ["max_tokens=4096", "32768"],
    }
    for rel, needles in cases.items():
        rec = yaml.safe_load((snap / rel).read_text())
        assert not rec.get("detect"), rel
        text = render(payload(rec), ref)
        for n in needles:
            assert n in text, (rel, n)
        legacy = score._record(rec, rec["id"], True)
        assert legacy["evidence"] == "", "legacy judge saw evidence"
        assert key(payload(rec), "G", ref) != score._pair_key(legacy, "G", ref)
    # The 32768 baseline in the frozen budget record came from memory; this run's own
    # configuration rows show the same-scenario control at 8192 and the trial at 4096.
    import trial_table

    run = ROOT / "data/nika-0.2.0-planted-t01/20261010_claude_code_qwen3_8_27b_fp8"
    rec = yaml.safe_load(
        (
            snap / "ours2/s2/06_20261010_claude_code_qwen3_8_27b_fp8/review/kb/issues/"
            "RUN-DIFFERENT-RESOURCE-BUDGET.yaml"
        ).read_text()
    )
    trials = {r.split(":")[0] for r in rec["provenance"]["refs"]}
    facts = config_facts(trial_table.build(run), trials)
    text = render(payload(rec, facts), ref)
    claims, verified = text.split("Verified facts", 1)
    assert "32768" in claims and "32768" not in verified
    assert "flow_rule_shado__he6582a3b1d4e__t01; scenario=sdn_l3_clos" in verified
    assert "max_tokens=4096" in verified and "max_tokens=8192" in verified
    assert "ground_truth" not in verified and "submission" not in verified
    assert key(payload(rec, facts), "G", ref) != key(payload(rec), "G", ref)
    # An evidence-only number reaches the payload; long lists are bounded and marked.
    rec = {
        "class": "run_validity",
        "title": "budget differs",
        "summary": "s",
        "evidence": [f"trial t{i}: max_tokens=4096 vs control 8192" for i in range(12)],
    }
    p = payload(rec)
    assert "8192" in render(p, ref) and len(p["evidence"]) == LIMITS["items"] + 1
    assert key(p, "G", ref) != key({**p, "evidence": p["evidence"][:1]}, "G", ref)
    print("judge_evidence selftest passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        selftest()
