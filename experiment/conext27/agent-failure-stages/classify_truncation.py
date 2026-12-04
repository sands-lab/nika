"""Trace baseline truncation warnings to their producer, one marked job at a time."""

from collections import Counter
import json
from pathlib import Path
import re

import run_model
from run_static import read_csv, write_csv
from trajectory import ROOT

MARKER = "The output of your last command was too long."
ELISION = re.compile(r"<elided_chars>\s*([0-9]+) characters elided\s*</elided_chars>")


def main():
    section = Path("unclear_pilot")
    unclear = {r["job"]: r for r in read_csv(section / "unclear_reasons.csv")}
    receipts = []
    events = Counter()
    for audit in read_csv(section / "window_audit.csv"):
        refs = set(json.loads(audit["archive_truncated_candidate_rows"]))
        if not refs:
            continue
        row = unclear[audit["job"]]
        trace = ROOT / "trajectories/0.2.0" / row["submission"] / "trials" / row["trial"] / "messages.jsonl"
        observed = {}
        for n, line in enumerate(trace.open(), 1):
            if n not in refs:
                continue
            event = json.loads(line)
            assert event["phase"] == "diagnosis"
            if event["event"] == "tool_end":
                result_payload = str(event["output"])
            elif event["event"] == "user":
                blocks = event["claude_event"]["message"]["content"]
                result_payload = str([b["content"] for b in blocks if b.get("type") == "tool_result"])
            else:
                raise ValueError((trace, n, event["event"]))
            assert MARKER in result_payload and "<output_head>" in result_payload and "<output_tail>" in result_payload
            sizes = re.findall(r"([0-9]+) characters elided", result_payload)
            assert len(sizes) >= 1 and "<elided_chars>" in result_payload, (trace, n)
            observed[n] = {"event": event["event"], "elided_chars": int(sizes[0])}
            events[event["event"]] += 1
        assert observed.keys() == refs
        receipts.append({
            "job": row["job"], "submission": row["submission"], "trial": row["trial"],
            "fault_type": row["fault_type"], "resource_id": row["resource_id"],
            "truncation_origin": "agent_visible_mcp_result", "s2_unknowable": 0,
            "tool_output_rows": json.dumps(sorted(refs)),
            "verified_marker_rows": json.dumps(observed), "trace": str(trace),
            "reason": "The returned tool result itself contains the NIKA MCP head/tail warning and elided-character count.",
        })
    assert len(receipts) == 81 and sum(events.values()) == 147
    write_csv("truncation_origin.csv", list(receipts[0]), receipts)
    write_csv("s2_unknowable.csv", ["submission", "trial", "fault_type", "resource_id", "reason"], [])
    print(len(receipts), "jobs", dict(events), "marker rows")


if __name__ == "__main__":
    main()
