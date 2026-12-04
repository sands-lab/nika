"""Blindly compare full diagnosis evidence with the judge's narrower view."""

from collections import Counter
import json
from pathlib import Path
from random import Random
import re
import sys

import run_model as adapter
import run_revised
from evidence import COMMAND_ECHO, ROOT_ONLY, clean, identifier
from nika.audit.trace import parse_messages
from run_static import read_csv, write_csv
from static_s2 import POLICY, authored_command, command_text, output_text
from trajectory import ROOT, read_calls

OUT = Path("opus_validation/window_review").resolve()
FLAP = ("A timestamped deletion followed by addition of the same interface at a truth link endpoint counts "
        "as one visible state switch. Repeated time-scoped packet loss and recovery also qualifies.")
PROMPT = run_revised.PROMPT + ("\nUse a failed tool result only to establish what the agent saw. Treat outputs from "
                              "state-changing commands, agent-authored text, and ground-truth files as inadmissible. "
                              "A yes should cite the minimal set of output rows needed for the witness.")
ATTACK_COMMAND = re.compile(r"(?im)\b(hping3?|nping|arpspoof|ettercap|macof|slowloris)\s+(?=-)[^\n]+")
READ_ONLY_CUTOFFS = {
    "4bda1b2d98414fe8326a": ({152, 154, 157, 159, 161, 163, 166, 168, 170, 172},
                             "grep of running configuration; shutdown occurs in the search expression"),
    "00deaf1caa94b74d6121": ({93}, "edit and run a local diagnostic P4 table dump script"),
    "072e964acae739b5a8e2": ({58}, "read-only P4Runtime dump"),
}


def redact_operational_commands(packet):
    for call in packet["tool_window"]:
        call["args"] = ATTACK_COMMAND.sub(r"\1 [command arguments redacted]", call["args"])
        for observation in call["outputs"]:
            observation["text"] = ATTACK_COMMAND.sub(r"\1 [command arguments redacted]", observation["text"])
    return packet


def trace_path(row):
    return ROOT / "trajectories/0.2.0" / row["submission"] / "trials" / row["trial"] / "messages.jsonl"


def wide_packet(row, narrow, read_only=frozenset()):
    path = trace_path(row)
    calls = read_calls(path)
    steps, bad = parse_messages(path)
    assert not bad, path
    errors = {}
    for step in steps:
        if step.phase == "diagnosis" and step.kind == "tool_result" and step.is_error:
            errors.setdefault(step.call_id, []).append((step.line, step.text))
    ids = {s.line: s.call_id for s in steps if s.phase == "diagnosis" and s.kind == "tool_call"}
    first_write = next((c.row for c in calls if c.row not in read_only and authored_command(c)), float("inf"))
    window = []
    for c in calls:
        if c.row >= first_write or ROOT_ONLY.search(command_text(c)) or COMMAND_ECHO.search(command_text(c)):
            continue
        observations = []
        for n, raw in c.outputs + errors.get(ids.get(c.row), []):
            source = clean(output_text(raw))
            observations.append({"row": n, "text": source, "excerpted_for_packet": False,
                                 "agent_visible_truncation": bool(POLICY.truncated_regex.search(source) or '"truncated": true' in source)})
        window.append({"call_row": c.row, "tool": c.tool, "args": clean(json.dumps(c.args, ensure_ascii=False)),
                       "outputs": sorted(observations, key=lambda r: r["row"])})
    return narrow | {"tool_window": window, "potentially_relevant_calls_outside_window": []}


def prepare():
    definitions = {r["fault_type"]: r for r in read_csv("witness_feasibility.csv")}
    oracle = json.loads(Path("oracle_evidence.json").read_text())
    frame = [r for r in read_csv("stages.csv") if r["s2"] == "no"]
    assert Counter(r["s2_layer"] for r in frame) == {"static": 152, "model": 373}
    rng = Random(2026112201)
    selected = [(r, len(layer_rows) / n) for layer, n in (("static", 15), ("model", 35))
                for layer_rows in [[r for r in frame if r["s2_layer"] == layer]]
                for r in rng.sample(layer_rows, n)]
    rng.shuffle(selected)
    for mode in ("wide", "narrow"):
        (OUT / mode / "input").mkdir(exist_ok=True, parents=True)
    summary = []
    for row, weight in selected:
        item = identifier(row)
        prior = Path(row["model_receipt"]).with_name("packet.json") if row["model_receipt"] else None
        if prior and prior.exists():
            narrow = json.loads(prior.read_text())
        else:
            narrow = run_revised.packet(row, definitions, oracle)
        if row["fault_type"] == "link_flap":
            narrow.update(witness_question=FLAP, witness_definition=FLAP)
        wide = wide_packet(row, narrow)
        for mode, packet in (("wide", wide), ("narrow", narrow)):
            redact_operational_commands(packet)
            (OUT / mode / "input" / f"{item}.json").write_text(json.dumps(packet, ensure_ascii=False) + "\n")
        summary.append({"item_id": item, "layer": row["s2_layer"], "weight": weight,
                        "submission": row["submission"], "trial": row["trial"], "fault_type": row["fault_type"],
                        "resource_id": row["resource_id"], "narrow_source": str(prior) if prior else "reconstructed_revised",
                        "wide_calls": len(wide["tool_window"]), "wide_chars": len(json.dumps(wide, ensure_ascii=False)),
                        "narrow_calls": len(narrow["tool_window"]), "trace": str(trace_path(row))})
    write_csv(OUT / "sample.csv", list(summary[0]), summary)
    print("Sample packets", len(summary), "largest chars", max(r["wide_chars"] for r in summary))


def judge(mode, row):
    run = OUT / mode
    (run / "empty").mkdir(exist_ok=True)
    schema = run / "schema.json"
    schema.write_text(json.dumps(adapter.SCHEMA))
    adapter.RUN, adapter.PROMPT = run, PROMPT
    adapter.COMMAND[-1] = str(schema)
    adapter.make_packet = lambda item, *_: json.loads((run / "input" / f"{identifier(item)}.json").read_text())
    adapter.TIMEOUT = 300
    result = adapter.call_model(row, None, None)
    trial = Path(row["trace"])
    steps, bad = parse_messages(trial)
    assert not bad and set(result["evidence_rows"]) <= {s.line for s in steps if s.phase == "diagnosis" and s.kind == "tool_result"}
    return result


def run():
    cols = ("item_id", "layer", "weight", "wide_s2", "wide_rows", "wide_reason", "narrow_s2", "narrow_rows", "narrow_reason")
    results = []
    (OUT / "protocol.json").write_text(json.dumps({"model": "gpt-6.1-sol", "reasoning_effort": "high",
                                                   "auth": "ChatGPT subscription", "workers": 1,
                                                   "seed": 2026112201, "judge_prompt": PROMPT}, indent=2) + "\n")
    for row in read_csv(OUT / "sample.csv"):
        wide = judge("wide", row)
        # A narrow re-judgment controls for reviewer variation among the wide positives.
        narrow = judge("narrow", row) if wide["s2"] == "yes" else {"s2": "", "evidence_rows": [], "reason": ""}
        results.append({k: row[k] for k in cols[:3]} | {
            "wide_s2": wide["s2"], "wide_rows": json.dumps(wide["evidence_rows"]), "wide_reason": wide["reason"],
            "narrow_s2": narrow["s2"], "narrow_rows": json.dumps(narrow["evidence_rows"]), "narrow_reason": narrow["reason"],
        })
        write_csv(OUT / "result_index.csv", cols, results)


def extend():
    """Preserve prior receipts and complete the views for misclassified read-only calls."""
    mode = "wide_full"
    (OUT / mode / "input").mkdir(exist_ok=True, parents=True)
    rows = {r["item_id"]: r for r in read_csv(OUT / "sample.csv")}
    first_pass = {r["item_id"]: r for r in read_csv(OUT / "result_index.csv")}
    results = []
    for item, (read_only, explanation) in READ_ONLY_CUTOFFS.items():
        row = rows[item]
        assert read_only == {c.row for c in read_calls(trace_path(row)) if authored_command(c)}
        narrow = json.loads((OUT / "narrow" / "input" / f"{item}.json").read_text())
        packet = redact_operational_commands(wide_packet(row, narrow, read_only))
        assert len(packet["tool_window"]) > int(row["wide_calls"])
        (OUT / mode / "input" / f"{item}.json").write_text(json.dumps(packet, ensure_ascii=False) + "\n")
        wide = judge(mode, row)
        narrow_result = judge("narrow", row) if wide["s2"] == "yes" else {"s2": "", "evidence_rows": [], "reason": ""}
        final = {k: row[k] for k in ("item_id", "layer", "weight")} | {
            "wide_s2": wide["s2"], "wide_rows": json.dumps(wide["evidence_rows"]), "wide_reason": wide["reason"],
            "narrow_s2": narrow_result["s2"], "narrow_rows": json.dumps(narrow_result["evidence_rows"]),
            "narrow_reason": narrow_result["reason"], "wide_variant": mode, "initial_wide_s2": first_pass[item]["wide_s2"],
            "initial_calls": row["wide_calls"], "extended_calls": len(packet["tool_window"]),
            "read_only_rows": json.dumps(sorted(read_only)), "cutoff_correction": explanation,
        }
        results.append(final)
        write_csv(OUT / "extended_index.csv", list(final), results)


if __name__ == "__main__":
    if "--prepare" in sys.argv:
        prepare()
    elif "--extend" in sys.argv:
        extend()
    else:
        run()
