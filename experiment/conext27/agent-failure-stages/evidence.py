"""Prepare fault-scoped evidence windows from archived diagnosis tool turns."""

import hashlib
import json
import re
from pathlib import Path

from static_s2 import (
    POLICY, authored_command, candidate_calls, command_text, output_text,
)
from trajectory import ROOT, read_calls
from s1 import TARGET_TOOLS

TOOLS = TARGET_TOOLS | {
    "sdn_onos_rest", "int_query_telemetry", "packet_capture_stop",
    "packet_capture_inspect", "k8s_list_pods", "k8s_list_events",
    "k8s_get_pod", "k8s_list_nodes",
}
PRIVATE = re.compile(
    r"(?im)^([^\n]*(?:private[ _-]?key|password|secret|token|authorization)\s*[:=]\s*)[^\n]+"
)
ROOT_ONLY = re.compile(
    r"ground_truth|eval_metrics|submission\.json|nika\.jsonl|failure_inject|messages\.jsonl",
    re.I,
)
COMMAND_ECHO = re.compile(r"^\s*(?:echo|printf)\b", re.I)


def identifier(row):
    key = [row[k] for k in ("submission", "trial", "fault_type", "resource_id")]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()[:20]


def clean(text):
    return PRIVATE.sub(r"\1[redacted]", text)


def excerpt(text, limit, terms):
    if len(text) <= limit:
        return text
    matches = [m.start() for m in terms.finditer(text)][:24] if terms else []
    third = max(limit // 4, 250)
    spans = [(0, third), (len(text) - third, len(text))]
    for pos in matches[:4]:
        width = max(100, (limit - 2 * third - 160) // max(1, min(len(matches), 4)))
        spans.append((max(0, pos - width // 3), min(len(text), pos + 2 * width // 3)))
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return "\n[WP1: intervening output omitted]\n".join(text[a:b] for a, b in merged)[:limit]


def make_packet(row, definitions, oracle, model_window=True):
    spec = definitions[row["fault_type"]]
    trace = ROOT / "trajectories/0.2.0" / row["submission"] / "trials" / row["trial"] / "messages.jsonl"
    calls = read_calls(trace)
    first_write = next((call.row for call in calls if authored_command(call)), float("inf"))
    calls = [
        c for c in calls if c.tool in TOOLS and c.row < first_write
        and not ROOT_ONLY.search(command_text(c)) and not COMMAND_ECHO.search(command_text(c))
        and c.outputs
    ]
    atoms = row["resource_id"].split("/", 1)[-1].replace("--", "/").replace(":", "/").split("/")
    atoms = [part for part in atoms if len(part) > 2 and part.lower() not in {"eth0", "eth1", "service"}]
    terms = re.compile("|".join(map(re.escape, atoms)), re.I) if atoms else None
    probe_rows = {c.row for c in candidate_calls(calls, row["fault_type"], spec["family"])}
    target_rows = set(json.loads(row["s1_call_rows"]))
    selected = []
    for index, call in enumerate(calls):
        blob = json.dumps(call.args) + " ".join(str(out) for _, out in call.outputs)
        match = bool(terms and terms.search(blob))
        priority = 4 * (call.row in target_rows) + 3 * (call.row in probe_rows) + 2 * match
        if priority:
            selected.append((priority, index))
    # Include nearby returned observations. The strongest bindings get the first slots.
    positions = {i: score for score, i in selected}
    if not positions:
        positions = {i: 1 for i in range(len(calls))}
    anchors = dict(positions)
    for index, score in anchors.items():
        for j in (index - 1, index + 1):
            if 0 <= j < len(calls):
                positions[j] = max(positions.get(j, 0), min(score, 2))
    limit = 22 if model_window else 16
    chosen = sorted(sorted(positions, key=lambda i: (-positions[i], i))[:limit])
    sections = []
    for index in chosen:
        call = calls[index]
        out = [
            {
                "row": number,
                "text": excerpt(clean(output_text(raw)), 1500 if model_window else 2200, terms),
            }
            for number, raw in call.outputs
        ]
        sections.append({
            "call_row": call.row,
            "tool": call.tool,
            "args": excerpt(clean(json.dumps(call.args, ensure_ascii=False)), 1200, terms),
            "outputs": out,
        })
    record = oracle.get(f'{row["revision"]}/{row["task"]}', {})
    description = [
        step for plan in record.get("plans", []) for step in plan.get("steps", [])
    ]
    return {
        "fault_type": row["fault_type"],
        "fault_resource": row["resource_id"],
        "witness_definition": spec["witness_definition"],
        "oracle_evidence": description,
        "window_incomplete": len(chosen) < len(positions) or any(
            "output omitted" in out["text"] or POLICY.truncated_regex.search(out["text"])
            for section in sections for out in section["outputs"]
        ),
        "tool_window": sections,
    }
