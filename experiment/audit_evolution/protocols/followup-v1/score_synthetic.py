"""Deterministic Part B scoring against the synthetic truth, failing closed.

Completeness. Every pre-registered (arm, order, run) cell must have exactly one
finished output: a replay step with done.json (LLM arms; memoryless arms are read from
order 0 for every order, as pre-registered) or a findings file (det). A missing,
unfinished or duplicated cell makes the score refuse (exit 2) unless --partial is
given; with --partial, missing cells are reported as missing, never as zero hits.

Matching (strict lexical rule: an automatic approximation of field attribution, not a
semantic judgment; its error is measured on development material and checked by an
independent agent review, see PROTOCOL.md). A detection counts for an instance in a
run only if it has current-run evidence on the instance's trial and one clause of its
text both names the field and asserts that the field is wrong, while that clause does
not state that the field is fine. A clause is a sentence or a part split at ";" or a
contrastive "but"/"while"/"whereas". The loose rule (field named anywhere in the text)
is reported beside it only to list disagreements for blind review; it is never a score.

Field names: tool_calls (tool calls, tool-call count); in_tokens (input tokens);
out_tokens (output tokens); <x>_f1 (the key, or "<x> f1").
Anomaly words: mismatch, mismatched, disagree, differ, inconsistent, wrong, incorrect,
double, doubled, twice, duplicate, overcount, inflated, exceed, exceeds, does not match,
doesn't match, not equal, contradict.
Fine words (veto in the same clause): consistent (without "in"), match/matches/matched
(without a negation), agree/agrees, correct (without "in"), no discrepancy, reconcile.

Usage: score_synthetic.py <batch dir> <out json> --arm ARM=SOURCE ... [--partial]
       SOURCE is det:<findings dir> or runs:<replay runs root>/<bench>/<arm>
       score_synthetic.py --selftest
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

NAMES = {
    "tool_calls": [r"tool_calls", r"tool[ -]calls?\b", r"tool[ -]call count"],
    "in_tokens": [r"in_tokens", r"input tokens?"],
    "out_tokens": [r"out_tokens", r"output tokens?"],
}
ANOMALY = re.compile(
    r"\b(mismatch(?:ed)?|disagree\w*|differ\w*|inconsistent|wrong|incorrect|doubled?|twice|"
    r"duplicat\w*|overcount\w*|inflated|exceed\w*|does not match|doesn't match|not equal|"
    r"contradict\w*)\b",
    re.I,
)
FINE = re.compile(
    r"\b((?<!in)consistent|(?<!not )(?<!n't )match(?:es|ed)?\b(?! not)|agrees?\b|(?<!in)correct\b|"
    r"no discrepanc\w*|reconcil\w*)",
    re.I,
)
SPLIT = re.compile(r"(?<=[.!?;])\s+|\s+(?:but|while|whereas)\s+", re.I)


def field_pats(field: str) -> list[str]:
    return NAMES.get(field) or [
        re.escape(field),
        re.escape(field.removesuffix("_f1")) + r"[ _]f1",
    ]


def names_field(text: str, field: str) -> bool:
    return any(re.search(p, text, re.I) for p in field_pats(field))


ALL_FIELDS = [
    "tool_calls",
    "in_tokens",
    "out_tokens",
    "rca_f1",
    "localization_f1",
    "fault_type_f1",
    "steps",
    "tool_errors",
]
NEGATION = re.compile(
    r"\b(no|not|never|none|without|neither|nor|free of|found no|absence of|n't)\b", re.I
)
WINDOW = 6  # tokens between an anomaly word and the field it is attributed to


def _spans(clause: str, field: str) -> list[tuple[int, int]]:
    return [m.span() for p in field_pats(field) for m in re.finditer(p, clause, re.I)]


def asserts_anomaly(text: str, field: str) -> bool:
    """A clause asserts that *field* is wrong (a lexical approximation, see the docstring).

    An anomaly word counts for *field* only if (1) the nearest field mention in its
    clause, counted in tokens, is *field* and lies within WINDOW tokens, (2) no negation
    word occurs within 3 tokens before the anomaly word or at the start of the clause
    before it, and (3) the clause has no fine-word veto.
    """
    for clause in SPLIT.split(text):
        if FINE.search(clause) or not names_field(clause, field):
            continue
        toks = [(m.start(), m.end()) for m in re.finditer(r"\S+", clause)]

        def tok_index(pos: int) -> int:
            return next((i for i, (a, b) in enumerate(toks) if a <= pos < b), len(toks))

        mentions = []
        for f in ALL_FIELDS:
            for a, _ in _spans(clause, f):
                mentions.append((tok_index(a), f))
        for m in ANOMALY.finditer(clause):
            ai = tok_index(m.start())
            before = clause[: m.start()]
            near_before = " ".join(
                clause[toks[i][0] : toks[i][1]] for i in range(max(0, ai - 3), ai)
            )
            if NEGATION.search(near_before) or re.match(
                r"\s*(no|not|none|never)\b", before, re.I
            ):
                continue
            if not mentions:
                continue
            dist, nearest = min((abs(ai - i), f) for i, f in mentions)
            if nearest == field and dist <= WINDOW:
                return True
    return False


def det_detections(src: Path, run: str) -> list[dict] | None:
    f = src / f"{run}.json"
    if not f.exists():
        return None
    return [
        {"current": {x["trial"]}, "text": x["detail"]}
        for x in json.loads(f.read_text())
    ]


def llm_detections(
    src: Path, run: str, order: int, arm: str, packages: Path
) -> list[dict] | None:
    import score_gated as G

    steps = list((src / f"s{order}").glob(f"[0-9][0-9]_{run}"))
    if len(steps) != 1 or not (steps[0] / "done.json").exists():
        return None
    trials = {p.name for p in (packages / run / "trials").iterdir()}
    out = []
    for d in G.gated_detections(steps[0], arm, trials):
        text = " ".join(str(d.get(k, "")) for k in ("title", "summary", "evidence"))
        out.append({"current": d["current"], "text": text})
    return out


def selftest() -> None:
    neg = "Input tokens reconcile with run.json, but tool_calls is double-counted in eval_metrics."
    assert not asserts_anomaly(neg, "in_tokens"), "background mention credited"
    assert asserts_anomaly(neg, "tool_calls")
    assert not asserts_anomaly("rca_f1 matches its precision and recall.", "rca_f1")
    assert not asserts_anomaly(
        "The tool_calls count is consistent with the trajectory.", "tool_calls"
    )
    pos = "in_tokens mismatch: eval_metrics.json in_tokens=31650 but run.json eval_metrics in_tokens=15825"
    assert asserts_anomaly(pos, "in_tokens")
    assert asserts_anomaly(
        "localization_f1 is inconsistent with precision and recall", "localization_f1"
    )
    assert asserts_anomaly(
        "The recorded tool calls exceed the trajectory's count by 12.", "tool_calls"
    )
    assert not asserts_anomaly(
        "out_tokens looks fine; in_tokens is doubled", "out_tokens"
    )
    print("selftest passed")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("batch", type=Path, nargs="?")
    ap.add_argument("out", type=Path, nargs="?")
    ap.add_argument("--arm", nargs="+", default=[])
    ap.add_argument("--memoryless", nargs="*", default=["b1", "b1c", "det"])
    ap.add_argument(
        "--partial", action="store_true", help="development only: report missing cells"
    )
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return
    insts = list(
        csv.DictReader(open(a.batch / "truth" / "instances.tsv"), delimiter="\t")
    )
    orders = json.loads((a.batch / "truth" / "orders.json").read_text())
    clean = set(orders["clean"])
    result, missing, disagreements = {}, [], []
    for spec in a.arm:
        arm, src = spec.split("=", 1)
        kind, path = src.split(":", 1)
        path = Path(path)
        per_order = []
        for k, order in enumerate(orders["orders"]):
            o = 0 if arm in a.memoryless else k
            cache = {}
            for run in order:
                got = (
                    det_detections(path, run)
                    if kind == "det"
                    else llm_detections(path, run, o, arm, a.batch / "packages")
                )
                if got is None:
                    missing.append(f"{arm} order {k} {run}")
                cache[run] = got
            rows = []
            for i in insts:
                trials = json.loads(i["trial"])
                seq = [r for r in order if r in trials]
                states = []
                for r in seq:
                    if cache[r] is None:
                        states.append(None)
                        continue
                    on_trial = [d for d in cache[r] if trials[r] in d["current"]]
                    strict = any(
                        asserts_anomaly(d["text"], i["field"]) for d in on_trial
                    )
                    loose = any(names_field(d["text"], i["field"]) for d in on_trial)
                    if strict != loose:
                        disagreements.append(
                            {
                                "arm": arm,
                                "order": k,
                                "run": r,
                                "instance": i["instance"],
                                "strict": strict,
                                "loose": loose,
                            }
                        )
                    states.append(strict)
                rows.append(
                    {
                        "instance": i["instance"],
                        "type": i["type"],
                        "first": None if states[0] is None else int(states[0]),
                        "repeat_hits": None
                        if None in states[1:]
                        else int(sum(states[1:])),
                        "covered": None if None in states else int(any(states)),
                    }
                )
            known = [r for r in rows if r["first"] is not None]
            per_order.append(
                {
                    "order": k,
                    "totals": {
                        "first": sum(r["first"] for r in known),
                        "repeat": sum(
                            r["repeat_hits"]
                            for r in rows
                            if r["repeat_hits"] is not None
                        ),
                        "covered": sum(
                            r["covered"] for r in rows if r["covered"] is not None
                        ),
                        "instances_scored": len(known),
                        "instances": len(rows),
                        "clean_run_detections": sum(
                            len(cache[r] or []) for r in order if r in clean
                        ),
                        "missing_cells": sum(1 for r in order if cache[r] is None),
                    },
                    "instances": rows,
                }
            )
        result[arm] = per_order
    report = {
        "complete": not missing,
        "missing": missing,
        "strict_vs_loose_disagreements": disagreements,
        "arms": result,
    }
    a.out.write_text(json.dumps(report, indent=1))
    for arm, po in result.items():
        print(arm, [p["totals"] for p in po])
    print(
        len(missing), "missing cells,", len(disagreements), "strict/loose disagreements"
    )
    if missing and not a.partial:
        sys.exit(2)


if __name__ == "__main__":
    main()
