"""Run the archived audit matrix entry point on the frozen R1 trial cohort."""

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
BASE = Path("audit-archive")
WP = Path(__file__).resolve().parents[1]
WORK = Path(__file__).resolve().parent / ".work"
MATCHERS = {
    "gpt": BASE / "model2/gpt61/scoring/replay_matrix.py",
    "qthink": BASE / "model2/qwen-rerun/think/scoring/replay_matrix.py",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=MATCHERS)
    arm = parser.parse_args().arm
    matcher = MATCHERS[arm]
    spec = importlib.util.spec_from_file_location(f"archived_{arm}_matrix", matcher)
    matrix = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(matrix)
    roots = json.loads((WORK / "roots.json").read_text())
    for stage in ("fresh", "k10"):
        label = f"{arm}_{stage}"
        kb = matrix.load_kb(Path(roots[label]["path"]))
        for config in ("codex", "qwen", "opus"):
            for side in ("pre", "post"):
                root = WORK / "inputs" / f"{config}-{side}"
                report = matrix.audit_trajectories(root, kb=kb, repo=Path("nika"))
                output = {
                    "checkpoint": label,
                    "model_calls": 0,
                    "kb_path": roots[label]["path"],
                    "kb_sha256": roots[label]["sha256"],
                    "matcher": str(matcher),
                    "matcher_sha256": hashlib.sha256(matcher.read_bytes()).hexdigest(),
                    "input": str(root),
                    "known": {row["id"]: row["trials"] for row in report["known_issues"]},
                    "unsupported_checks": report["unsupported_checks"],
                }
                destination = WORK / f"{label}-{config}-{side}.json"
                destination.write_text(json.dumps(output, indent=2) + "\n")
                print(destination.name, flush=True)


if __name__ == "__main__":
    main()
