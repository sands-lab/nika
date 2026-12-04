"""Write representative cases and validation receipts for the S2 run."""

from collections import Counter, defaultdict
import json
from pathlib import Path
import statistics

import nika

nika.__path__.append("nika/src/nika")
from nika.audit.trace import parse_messages

from evidence import identifier
from outcomes import earliest_failure
from run_static import read_csv, write_csv
from trajectory import ROOT

CASE_BOOK_PAIRS = {
    ("snat_port_pool_exhaustion", "bgp_missing_route_advertisement"),
    ("bgp_hijacking", "bgp_missing_route_advertisement"),
    ("nat_mapping_removed_without_drain", "bgp_missing_route_advertisement"),
    ("bgp_max_prefix_exceeded", "ospf_neighbor_missing"),
    ("icmp_frag_needed_filter_misconfiguration", "p4_table_entry_missing"),
    ("southbound_port_mismatch", "sdn_controller_crash"),
}


def source(row):
    return ROOT / "trajectories/0.2.0" / row["submission"] / "trials" / row["trial"]


def stage_examples(rows, status):
    selected = []
    for stage in ("s0", "s1", "s2", "s3", "s4", "alternate"):
        if stage == "alternate":
            candidates = [row for row in rows if row["s1"] == "no" and row["s2"] == "yes"]
        elif stage == "s0":
            false_alarm = [row for row in rows if row["family"] == "healthy" and row["detected_anomaly"] == "yes"]
            miss = [row for row in rows if row["fault_type"] and row["detected_anomaly"] == "no"]
            candidates = false_alarm[:1] + miss
        else:
            candidates = [row for row in rows if earliest_failure(row) == stage and row["fault_type"]]
            if stage == "s2":
                candidates.sort(key=lambda row: (not json.loads(row["s2_evidence_rows"]), row["trial"]))
        if stage != "s0":
            used_families, used_trials = set(), set()
            chosen = []
            for row in candidates:
                if row["family"] in used_families or (row["submission"], row["trial"]) in used_trials:
                    continue
                chosen.append(row)
                used_families.add(row["family"])
                used_trials.add((row["submission"], row["trial"]))
                if len(chosen) == 2:
                    break
            candidates = chosen
        else:
            candidates = candidates[:2]
        selected.append((stage, candidates))

    text = ["# Representative diagnosis traces", "",
            f"Snapshot status {status}. Two traces per stage are drawn from distinct fault families when available.",
            "Links cite 1-based rows in the archived diagnosis tool outputs or submission call.", ""]
    for stage, candidates in selected:
        text += [f"## {stage.upper() if stage != 'alternate' else 'Evidence without an S1 match'}", ""]
        for row in candidates:
            path = source(row) / "messages.jsonl"
            steps, _ = parse_messages(path)
            submitted = [s.line for s in steps if s.phase == "submission" and s.kind == "tool_call" and s.tool == "submit"]
            diagnosis_calls = [s.line for s in steps if s.phase == "diagnosis" and s.kind == "tool_call"]
            evidence = json.loads(row["s2_evidence_rows"] or "[]")
            s1 = json.loads(row["s1_call_rows"] or "[]")
            notes = []
            if row["fault_type"]:
                notes.append(f'The injected cause is `{row["fault_type"]}` on `{row["resource_id"]}`.')
            else:
                notes.append("The task is healthy.")
            if stage == "s0":
                notes.append("The submission reports an anomaly." if row["detected_anomaly"] == "yes"
                             else "The submission reports a healthy network.")
            if stage == "s1":
                notes.append("The diagnosis trace has no matching resource target.")
            if stage == "s2":
                notes.append("The trace targets the resource. The S2 review finds no discriminating witness.")
            if stage == "s3":
                notes.append("The S2 review identifies a witness. The submitted diagnoses omit the exact resource ID.")
            if stage == "s4":
                wrong = reported_types(row)
                notes.append("The S2 review identifies a witness and the submission matches the resource. "
                             f"The submission gives {', '.join(wrong) if wrong else 'no type'}.")
            if stage == "alternate":
                notes.append("The tool output establishes a witness even though the call target rule found no S1 hit.")
            if row["s2_layer"] == "model" and row["s2"] in {"yes", "no"}:
                reason = " ".join(row["s2_reason"].split())
                notes.append(f"Model reason reads “{reason}”")
            links = [(f"evidence row {line}", line) for line in evidence]
            if not links and s1:
                links = [("S1 call", s1[0])]
            if not links and diagnosis_calls:
                links = [("first diagnosis call", diagnosis_calls[0])]
            if submitted:
                links.append(("submission call", submitted[-1]))
            citations = " ".join(f"[{name}]({path}:{line})" for name, line in links)
            text.append(f'- **{row["submission"]} · {row["trial"]}**. {" ".join(notes)} {citations}')
        if not candidates:
            text.append("No case in this snapshot meets the selection criteria.")
        text.append("")
    if Path("harness/cases.md").exists():
        text.extend(["## Harness comparisons", "",
                     "The matched examples link each diagnosis, tool observation, and submission to its original trace row. "
                     "[Paired harness cases](runs/wp1/harness/cases.md)", ""])
    Path("cases.md").write_text("\n".join(text))


def pairs(row):
    path = source(row) / "submission.json"
    if not path.exists():
        return []
    return json.loads(path.read_text()).get("root_causes") or []


def reported_types(row):
    return sorted({c["fault_type"] for c in pairs(row)})


def contrasts(rows):
    counts = Counter()
    for row in rows:
        if row["s3"] != "yes" or row["s4"] != "no":
            continue
        for c in pairs(row):
            resource = c.get("resource_id") or (c.get("resource") or {}).get("id")
            if resource == row["resource_id"]:
                counts[row["fault_type"], c["fault_type"], row["s2"]] += 1
    data = [
        {"actual_type": actual, "reported_type": reported, "s2": s2, "count": count,
         "case_book_pair": int((actual, reported) in CASE_BOOK_PAIRS)}
        for (actual, reported, s2), count in sorted(counts.items())
    ]
    write_csv("type_confusions.csv", list(data[0]), data)
    return counts


def validation(rows, status, confusions):
    models = [row for row in rows if row["s2_layer"] == "model"]
    stats = Counter(row["s2"] for row in models)
    receipts = []
    omitted_windows = 0
    for row in models:
        if row["s2"] != "pending":
            base = Path(row["model_receipt"]).parent
            packet = json.loads((base / "packet.json").read_text())
            omitted_windows += bool(
                packet.get("window_incomplete") or packet.get("potentially_relevant_calls_outside_window")
                or any(out.get("excerpted_for_packet") or out.get("agent_visible_truncation")
                       for step in packet["tool_window"] for out in step["outputs"])
            )
            receipts.extend(
                json.loads(path.read_text()) for path in sorted(base.glob("attempt-*/result.json"))
            )
    attempts = Counter(r["s2"] for r in receipts)
    seconds = [r["seconds"] for r in receipts]
    tokens = {name: sum(r["usage"].get(name, 0) for r in receipts)
              for name in ("input_tokens", "cached_input_tokens", "output_tokens")}
    revised_index = Path("model_run_revised/result_index.csv")
    revised = Counter(
        (r["revision_reason"], r["s2"]) for r in read_csv(revised_index)
    ) if revised_index.exists() else Counter()
    text = [
        "# S2 validation", "", f"Snapshot status {status}.", "",
        "The author review labels are pending. Precision and recall are undefined until the author completes the sampled labels.",
        "Use `labeling/README.md` and `validate_labels.py` to produce separate, sampling-weighted metrics for each layer.",
        "Recall includes failures and unclear model predictions as missed positives when the author labels them yes.",
        "A second recall estimate restricts the denominator to decisive predictions. Author unclear labels do not determine a positive or negative reference.",
        "", "## Model run", "",
        "Chosen final judgments retain the baseline yes/no and failure outputs and use revised judgments "
        "for baseline unclear and unstarted rows. The original and revised raw logs are stored separately.",
        f'{sum(r["s2"] == "unknowable" for r in rows)} fault-resource rows are excluded from the S2 denominator for confirmed archive-only loss.',
        "",
        f'| Yes | No | Unclear | Failed | Pending |\n| ---: | ---: | ---: | ---: | ---: |\n'
        f'| {stats["yes"]} | {stats["no"]} | {stats["unclear"]} | {stats["failure"]} | {stats["pending"]} |', "",
        f'The run has {len(receipts)} recorded attempts and {attempts["failure"]} failed attempts.'
        + (f' Median elapsed time was {statistics.median(seconds):.2f} s per attempt.' if seconds else ""),
        f'The CLI reported {tokens["input_tokens"]:,} input tokens, including {tokens["cached_input_tokens"]:,} cached input tokens,'
        f' and {tokens["output_tokens"]:,} output tokens. Raw attempts appear under `model_run/jobs/` and `model_run_revised/jobs/`.',
        "The attempt and token counts above cover the chosen results. They exclude superseded baseline abstentions and the pilot.",
        "", "| Revised cohort | Yes | No | Unclear | Failed |",
        "| --- | ---: | ---: | ---: | ---: |",
        f'| Baseline unclear | {revised["baseline_unclear", "yes"]} | {revised["baseline_unclear", "no"]} | '
        f'{revised["baseline_unclear", "unclear"]} | {revised["baseline_unclear", "failure"]} |',
        f'| Previously unstarted | {revised["not_run", "yes"]} | {revised["not_run", "no"]} | '
        f'{revised["not_run", "unclear"]} | {revised["not_run", "failure"]} |',
        "", "## Exploratory comparisons", "",
        "The Case Book proposed that stronger agents acquire more cause-specific evidence and that agents fall back to symptom labels. "
        "The grouped stage counts in `funnel.csv` support a descriptive comparison of evidence acquisition across agents. "
        "Different case mixes and unresolved S2 judgments limit attribution. The counts also measure evidence obtained, which can occur through a general inventory.",
        "", "For exact-location diagnoses with a wrong type, `type_confusions.csv` records submitted labels at the same resource. "
        "A row can contribute multiple wrong labels. The table below checks the Case Book pairs on this cohort and leaves other confusions in the CSV.",
        "", "| True type | Submitted type | S2 no | S2 yes | S2 unresolved |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for actual, predicted in sorted(CASE_BOOK_PAIRS):
        unresolved = sum(confusions[actual, predicted, x] for x in ("pending", "failure", "unclear", "unknowable"))
        text.append(f"| {actual} | {predicted} | {confusions[actual, predicted, 'no']} | "
                    f"{confusions[actual, predicted, 'yes']} | {unresolved} |")
    text.extend(["", "The paired labels alone cannot establish what the agent inferred. The linked examples in `cases.md` provide the trajectory context.", ""])
    text.extend([
        "## Evidence on matched tasks", "",
        "This comparison retains fault-resource rows with the same trial key and truth pair in all five submissions. "
        "The unresolved column includes abstentions and model failures.", "",
        "| Agent | Common fault-resource rows | S1 hit | S2 yes | S2 no | S2 unresolved |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    by_agent = defaultdict(dict)
    for row in rows:
        key = row["trial"], row["resource_id"], row["fault_type"]
        by_agent[row["submission"]][key] = row
    common = set.intersection(*(set(agent) for agent in by_agent.values()))
    for agent, subset in by_agent.items():
        matches = [subset[key] for key in common]
        s2 = Counter(r["s2"] for r in matches)
        unresolved = len(matches) - s2["yes"] - s2["no"]
        name = agent.partition("_")[2]
        text.append(f'| {name} | {len(matches)} | {sum(r["s1"] == "yes" for r in matches)} | '
                    f'{s2["yes"]} | {s2["no"]} | {unresolved} |')
    text.extend(["", f"Among model jobs with a recorded result, {omitted_windows} packet windows report an omission or detected truncation.", ""])
    Path("validation.md").write_text("\n".join(text))


def main():
    stage = read_csv("stages.csv")
    fault = [row for row in stage if row["fault_type"]]
    pending = sum(row["s2"] == "pending" for row in fault)
    status = f"{pending} model decisions pending" if pending else "all model decisions recorded"
    stage_examples(stage, status)
    validation(fault, status, contrasts(fault))


if __name__ == "__main__":
    main()
