"""Read raw diagnosis tool events and preserve 1-based JSONL row references."""

from dataclasses import dataclass, field
import json
from pathlib import Path

ROOT = Path("nika-trajectories")
SUBMISSIONS = {
    "20261016_claude_code_claude_opus_5_5": "B",
    "20261017_codex_gpt_6_1_sol": "B",
    "20261010_claude_code_qwen3_8_27b_fp8": "A",
    "20261011_react_qwen3_8_27b_fp8": "A",
    "20261012_claude_code_gemma_4_31b_it": "B",
}


@dataclass
class Call:
    row: int
    tool: str
    args: dict
    outputs: list = field(default_factory=list)


def arguments(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


def read_calls(path):
    """Group audit trace steps by diagnosis call ID."""
    from nika.audit.trace import parse_messages

    steps, bad_lines = parse_messages(path)
    if bad_lines:
        raise ValueError(f"{path} has {bad_lines} unreadable rows")
    calls = {}
    for step in steps:
        if step.phase != "diagnosis" or not step.call_id:
            continue
        if step.kind == "tool_call":
            calls.setdefault(step.call_id, Call(step.line, step.tool, arguments(step.text)))
        if step.kind == "tool_result" and step.call_id in calls and not step.is_error:
            calls[step.call_id].outputs.append((step.line, step.text))
    return list(calls.values())
