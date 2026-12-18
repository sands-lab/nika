"""Facts an agent needs to decide whether build_prompts.py must change for new tasks.

    uv run --with tiktoken python check_dataset.py <dataset> [--baseline <old index.csv>] \
        [--oracle] [--proof <fault_type>=<regex> ...]

Prints a Markdown report: deployments and their tasks, evidence views per task
with a fault, the fault-type list, prompt build checks per budget, and, with
--proof, where each proof line sits and whether every prompt keeps it.
--oracle (needs NIKA) lists every evidence command of the reference diagnosis
and the recorded view it maps to, so unmapped commands show up.
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import re
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[3]))  # scripts/offline_recording
import build_prompts as b  # noqa: E402
from prompt_text import Pseudonyms, cap, collapse_duplicates, normalize  # noqa: E402


def load(root: Path) -> tuple[list[dict], dict[str, b.Task]]:
    index = list(csv.DictReader((root / "index.csv").open()))
    return index, {r["task_id"]: b.Task(root, r["task_id"], r["path"]) for r in index}


def inventory(index, tasks, baseline: set[str]) -> None:
    print("## Deployments\n")
    print("| Deployment | Tasks with a fault | Healthy tasks | New tasks |")
    print("| --- | --- | --- | --- |")
    by: dict[str, list[dict]] = collections.defaultdict(list)
    for r in index:
        by[b.deployment_name(tasks[r["task_id"]])].append(r)
    for dep, rows in sorted(by.items()):
        faults = [
            f"{r['fault_type']} ({r['task_id']})"
            for r in rows
            if r["fault_type"] != "healthy"
        ]
        healthy = [r["task_id"] for r in rows if r["fault_type"] == "healthy"]
        new = [r["task_id"] for r in rows if baseline and r["task_id"] not in baseline]
        print(
            f"| {dep} | {'<br>'.join(faults) or '**none**'} | {', '.join(healthy) or '**none**'} | {', '.join(new) or '-'} |"
        )
    print()


def evidence(index, tasks, root: Path) -> None:
    print("## Evidence views\n")
    print("| Task | Fault type | Evidence views | Problem |")
    print("| --- | --- | --- | --- |")
    faults = (
        json.loads((root / "fault_types.json").read_text())
        if (root / "fault_types.json").exists()
        else {}
    )
    for r in index:
        if r["fault_type"] == "healthy":
            continue
        t = tasks[r["task_id"]]
        stored = t.label.get("evidence_views")
        problems = []
        if stored is None:
            problems.append(
                "answer.json has no evidence_views (exported before they were stored)"
            )
        elif not stored:
            problems.append("**no evidence views**: prompts will show no evidence")
        else:
            missing = [
                e
                for e in stored
                if e.split("/", 1)[1] not in t.views.get(e.split("/", 1)[0], {})
            ]
            if missing:
                problems.append(f"not recorded: {missing}")
        listed = {o["id"] for o in faults.get(r["network"], [])}
        for c in t.label["root_causes"]:
            if faults and c["fault_type"] not in listed:
                problems.append(
                    f"{c['fault_type']} missing from the fault-type list of {r['network']}"
                )
        if len({c["fault_type"] for c in t.label["root_causes"]}) > 1:
            problems.append("several fault types in one task (untested)")
        print(
            f"| {r['task_id']} | {r['fault_type']} | {', '.join(stored or [])} | {'; '.join(problems) or '-'} |"
        )
    print()


def oracle_commands(index, tasks) -> None:
    from nika.agents.oracle.plan import fault_plan

    print("## Evidence commands of the reference diagnosis\n")
    print("| Task | Tool | Device | Command | Maps to | Problem |")
    print("| --- | --- | --- | --- | --- | --- |")
    for r in index:
        t = tasks[r["task_id"]]
        for inp in t.label.get("oracle_input") or []:
            plan = fault_plan(
                inp["problem"], inp["scenario"], inp["scenario_params"], inp["inject"]
            )
            for step in plan.playbook.steps:
                if not step.evidence:
                    continue
                try:
                    args = dict(step.args({}) if callable(step.args) else step.args)
                except Exception:  # noqa: BLE001 - arguments built from live outputs
                    print(
                        f"| {t.id} | {step.tool} | ? | (built from earlier outputs) | - | check by hand |"
                    )
                    continue
                command = str(args.get("command", ""))
                dev = args.get("device_name") or args.get("host_name", "-")
                table = b.DEVICE_CLI_VIEWS.get(step.tool) or (
                    b.SRL_COMMAND_VIEWS
                    if re.search(r"\bsr_cli\b", command)
                    else b.COMMAND_VIEWS
                )
                if step.tool in b.TOOL_VIEWS:
                    cap_name, view = b.TOOL_VIEWS[step.tool]
                    holder = t.cap_devices.get(cap_name)
                    ok = holder and view in t.views[holder]
                    print(
                        f"| {t.id} | {step.tool} | {holder or '-'} | - | {view} | {'-' if ok else 'view not recorded'} |"
                    )
                    continue
                views = [v for p, v in table if p.search(command)]
                recorded = [v for v in views if v in t.views.get(dev, {})]
                problem = (
                    "tool not mapped"
                    if step.tool != "exec_shell" and step.tool not in b.DEVICE_CLI_VIEWS
                    else "no recorded view (probe or unmapped command)"
                    if not views
                    else f"not recorded on {dev}: {views}"
                    if not recorded
                    else "-"
                )
                short = command.replace("|", "\\|")[:70]
                print(
                    f"| {t.id} | {step.tool} | {dev} | `{short}` | {', '.join(recorded or views) or '-'} | {problem} |"
                )
    print()


def prompts(index, root: Path) -> None:
    budgets = sorted(
        {p.stem.removeprefix("prompts_") for p in root.glob("prompts_*.jsonl")}
    )
    for name in budgets:
        print(f"## Prompts {name}\n")
        print(
            "| Task | Fault type | Prompts | Max tokens | Evidence present | Evidence intact | Decoys | Most-chars guess vs random |"
        )
        print("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in index:
            f = root / r["path"] / f"prompts_{name}" / "build_checks.jsonl"
            if not f.exists():
                print(f"| {r['task_id']} | {r['fault_type']} | **missing** | | | | | |")
                continue
            rows = [json.loads(line) for line in f.open()]
            pp = [x["proof_present"] for x in rows if x["proof_present"] is not None]
            dec = collections.Counter(x["decoys_fitted"] for x in rows)
            g = [
                x["most_chars_guess_acc"]
                for x in rows
                if x["most_chars_guess_acc"] is not None
            ]
            rnd = [
                x["random_guess_acc"] for x in rows if x["random_guess_acc"] is not None
            ]
            guess = (
                f"{statistics.fmean(g):.2f} vs {statistics.fmean(rnd):.2f}"
                if g
                else "-"
            )
            print(
                f"| {r['task_id']} | {r['fault_type']} | {len(rows)} | {max(x['tokens'] for x in rows)} "
                f"| {f'{sum(pp)}/{len(pp)}' if pp else '-'} | {sum(x['evidence_intact'] for x in rows)}/{len(rows)} "
                f"| {dict(sorted(dec.items()))} | {guess} |"
            )
        print()


def proofs(index, tasks, root: Path, patterns: dict[str, str]) -> None:
    print("## Proof lines\n")
    print(
        f"Views are never cut below {b.MIN_GROUP_CHARS} characters. 'Kept from' is the smallest view size that keeps "
        "the proof. The proof is searched on the evidence devices whose views contain it, only the faulty ones "
        "when they do, in the task's prompts and on the same devices in healthy prompts of the same deployment.\n"
    )
    print(
        "| Task | Proof | Searched on | Evidence view | View size | Kept from | In its prompts | In healthy prompts |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- | --- |")
    budgets = sorted(
        {p.stem.removeprefix("prompts_") for p in root.glob("prompts_*.jsonl")}
    )
    for r in index:
        if r["fault_type"] not in patterns:
            continue
        pat = re.compile(patterns[r["fault_type"]])
        t = tasks[r["task_id"]]
        found: dict[str, tuple[str, int, int | None]] = {}
        for d, v in t.evidence():
            text = collapse_duplicates(
                normalize(Pseudonyms().apply(t.view_text(d, v)), t.window)
            ).strip()
            if not pat.search(text):
                continue
            kept = next(
                (
                    c
                    for c in range(100, len(text) + 100, 100)
                    if pat.search(cap(text, c))
                ),
                None,
            )
            if d not in found or (kept or 10**9) < (found[d][2] or 10**9):
                found[d] = (f"{d}/{v}", len(text), kept)
        devices = (set(found) & t.faulty_devices) or set(found)
        best = min(
            (found[d] for d in devices), key=lambda x: x[2] or 10**9, default=None
        )

        def count(rows: list[dict], name: str) -> str:
            """Prompts in which one of ``devices`` shows the proof."""
            files = [
                f
                for x in rows
                for f in (root / x["path"] / f"prompts_{name}").glob("sample_*.txt")
            ]
            hits = 0
            for f in files:
                body = f.read_text().split("## Devices", 1)[-1]
                blocks = re.split(r"(?=^### device )", body, flags=re.M)
                hits += any(
                    pat.search(blk)
                    for blk in blocks
                    if (m := re.match(r"### device (\S+)", blk))
                    and m.group(1) in devices
                )
            return f"{hits}/{len(files)}"

        dep = b.deployment(t)
        healthy = [
            x
            for x in index
            if x["fault_type"] == "healthy" and b.deployment(tasks[x["task_id"]]) == dep
        ]
        own = "; ".join(f"{n}: {count([r], n)}" for n in budgets)
        other = "; ".join(f"{n}: {count(healthy, n)}" for n in budgets)
        view, size, kept = best or ("**not found in any evidence view**", 0, None)
        flag = " **(below the floor)**" if kept and kept > b.MIN_GROUP_CHARS else ""
        print(
            f"| {r['task_id']} | `{patterns[r['fault_type']]}` | {', '.join(sorted(devices))} | {view} | {size} | {kept}{flag} | {own} | {other} |"
        )
    print()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dataset", type=Path)
    parser.add_argument(
        "--baseline",
        type=Path,
        help="index.csv of the previous dataset, to mark new tasks",
    )
    parser.add_argument(
        "--oracle", action="store_true", help="list evidence commands (needs NIKA)"
    )
    parser.add_argument("--proof", action="append", default=[], metavar="FAULT=REGEX")
    args = parser.parse_args()
    index, tasks = load(args.dataset)
    baseline = (
        {r["task_id"] for r in csv.DictReader(args.baseline.open())}
        if args.baseline
        else set()
    )
    print(f"# Dataset check: {args.dataset}\n")
    inventory(index, tasks, baseline)
    evidence(index, tasks, args.dataset)
    if args.oracle:
        oracle_commands(index, tasks)
    prompts(index, args.dataset)
    if args.proof:
        proofs(index, tasks, args.dataset, dict(p.split("=", 1) for p in args.proof))


if __name__ == "__main__":
    main()
