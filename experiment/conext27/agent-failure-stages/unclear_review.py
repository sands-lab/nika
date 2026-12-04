"""Classify baseline unclear reasons and sample a balanced comparison pilot."""

from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from random import Random

from run_model import RUN
from run_static import read_csv, write_csv
from evidence import identifier

PILOT = Path("unclear_pilot")
KINDS = ("output_truncation", "narrow_window", "witness_definition", "insufficient_observation")
TRUNCATED = re.compile(r"truncat|uninspectable|inspection fail", re.I)
WINDOW = re.compile(r"incomplete|window|omit|missing", re.I)
CRITERION = re.compile(
    r"(?:legitimate origin|configured capacity|provisioned (?:address|ASN)|"
    r"expected ASN|(?:export|exports|advertise) (?:by|the affected|them|it) |"
    r"ACL entry.{0,140}(?:action|drops)|same source|configured delay|injected delay)",
    re.I,
)


def baseline():
    return {r["job"]: r for r in read_csv(RUN / "result_index.csv")}


def category(row):
    reason = row["reason"]
    if CRITERION.search(reason):
        return "witness_definition"
    if TRUNCATED.search(reason):
        return "output_truncation"
    if WINDOW.search(reason):
        return "narrow_window"
    return "insufficient_observation"


def main():
    PILOT.mkdir(exist_ok=True)
    queue = {identifier(r): r for r in read_csv("model_queue_final.csv")}
    groups = defaultdict(list)
    rows = []
    for job, result in baseline().items():
        if result["s2"] != "unclear":
            continue
        row = queue[job] | {"job": job, "category": category(result), "old_reason": result["reason"]}
        rows.append(row)
        groups[row["category"]].append(row)
    write_csv(PILOT / "unclear_reasons.csv", list(rows[0]), rows)
    rng = Random(20261121)
    selection = []
    examples = {}
    for kind in KINDS:
        population = groups[kind]
        chosen = []
        seen = set()
        for row in rng.sample(population, len(population)):
            if row["fault_type"] in seen:
                continue
            chosen.append(row)
            seen.add(row["fault_type"])
            if len(chosen) == 5:
                break
        if len(chosen) < 5:
            available = [r for r in population if r not in chosen]
            chosen.extend(rng.sample(available, 5 - len(chosen)))
        selection.extend(chosen)
        examples[kind] = chosen[:3]
    assert len({r["job"] for r in selection}) == 20
    write_csv(PILOT / "selection.csv", list(selection[0]), selection)
    counts = Counter(row["category"] for row in rows)
    lines = [
        "# Why the first model pass returned unclear", "",
        f"The stopped baseline has {len(baseline())} completed model jobs and {len(rows)} unclear verdicts.",
        "The categories code the primary stated reason. Multiple limitations can occur in one verdict.",
        "Criterion-specific reasons take precedence over truncation, followed by generic missing-window reasons. "
        "The wording flags likely causes and does not establish which omitted rows would change a verdict.",
        "", "| Primary reason | Unclear verdicts |", "| --- | ---: |",
    ]
    lines += [f"| {kind.replace('_', ' ')} | {counts[kind]} |" for kind in KINDS]
    for kind, items in examples.items():
        lines += ["", f"## {kind.replace('_', ' ').capitalize()}", ""]
        for row in items:
            path = RUN / "jobs" / row["job"] / "attempt-1" / "answer.json"
            lines += [f'- **{row["fault_type"]} · {row["resource_id"]}**. “{row["old_reason"]}” [Original verdict]({path})']
    (PILOT / "reason_analysis.md").write_text("\n".join(lines) + "\n")
    print(len(rows), dict(counts), len(selection))


if __name__ == "__main__":
    main()
