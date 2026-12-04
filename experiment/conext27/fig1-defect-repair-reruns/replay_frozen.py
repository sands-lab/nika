"""Run the archived deterministic audit against a WP3 trajectory root."""

import argparse
import json
from pathlib import Path
import sys

BASE = Path("audit-archive")
PACKAGE = BASE / "package/nika-0.2.0-audit-evaluation-2026-11"
ARMS = {
    "gpt": (
        BASE / "model2/gpt61/src",
        PACKAGE / "superseded/task-f-106/replay/kb",
        307,
    ),
    "qthink": (
        BASE / "model2/qwen-rerun/think/src",
        PACKAGE / "07-second-model/qthink-final/model2/qwen-rerun/think/replay/kb",
        408,
    ),
}

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("arm", choices=ARMS)
parser.add_argument("traces", type=Path)
parser.add_argument("output", type=Path)
args = parser.parse_args()
source, snapshot, expected_entries = ARMS[args.arm]
sys.dont_write_bytecode = True
sys.path[:0] = [
    str(source / ".agents/skills/nika-submission-audit/scripts"),
    str(source),
    str(BASE / "nika-source/src"),
]

from auditlib.kb import load_kb
from auditlib.runner import audit_trajectories

kb = load_kb(snapshot)
assert len(kb.issues) == expected_entries
report = audit_trajectories(args.traces, kb=kb, repo=Path("nika"))
args.output.write_text(
    json.dumps(
        {
            "arm": args.arm,
            "snapshot": str(snapshot),
            "matcher_source": str(source),
            "traces": str(args.traces),
            "kb_entries": len(kb.issues),
            "model_calls": 0,
            "known": {
                issue["id"]: issue["trials"] for issue in report["known_issues"]
            },
            "unsupported_checks": report["unsupported_checks"],
        },
        indent=2,
    )
    + "\n"
)
