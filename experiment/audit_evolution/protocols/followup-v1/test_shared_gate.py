"""Regression test of the Part B Phase A gate on a copy of one real review directory.

Uses a copied review stage output (any finished Part B step) as the Phase A reference,
a temporary pilot registry, and the real gate (common.check_partb_shared):

  identical copy                        passes
  one scan finding changed              refused (scan)
  built-in hits changed                 refused (builtin_hits)
  verdict changed under a shared key    refused (verdict)
  groups differ only in recorded_by     passes (the arm's KB: a treatment effect)
  groups.json missing                   refused (missing groups)
  new verdict key, judge prompt same    refused (key not in Phase A)
  new verdict key, KB changed prompt    passes (a treatment effect)
  run without a Phase A entry           refused
  Phase A file missing                  refused

Usage: test_shared_gate.py <a finished step's review dir>
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))
import common as C  # noqa: E402
from compare_scan_inputs import outputs  # noqa: E402


def main() -> None:
    src = Path(sys.argv[1])
    run = "run_x"
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        shutil.copytree(src, t / "batch" / "phase_a" / run / "review")
        shared = t / "batch" / "phase_a" / "shared_outputs.json"
        shared.write_text(
            json.dumps({run: outputs(t / "batch" / "phase_a" / run / "review")})
        )
        reg = t / "registry.json"
        reg.write_text(
            json.dumps(
                {
                    "partb-test": {
                        "batch": str(t / "batch"),
                        "role": "pilot",
                        "shared_outputs_sha256": hashlib.sha256(
                            shared.read_bytes()
                        ).hexdigest(),
                    }
                }
            )
        )
        C.PARTB_REGISTRY = reg

        changed_kb = t / "kb_changed"
        shutil.copytree(C.EMPTY_KB, changed_kb)
        tax = changed_kb / "taxonomy.yaml"
        tax.write_text(tax.read_text().replace("question:", "question: (reworded)", 1))

        def case(
            name: str, edit, expect_refused: bool, kb=C.EMPTY_KB, run_id=run
        ) -> None:
            step = t / name
            shutil.copytree(src, step)
            edit(step)
            try:
                C.check_partb_shared("partb-test", run_id, step, kb)
                refused, msg = False, ""
            except SystemExit as e:
                refused, msg = True, str(e)
            ok = refused == expect_refused
            print(
                f"{'ok ' if ok else 'FAIL'} {name}: {'refused' if refused else 'passed'} {msg[-80:]}"
            )
            if not ok:
                sys.exit(1)

        def scan_edit(step: Path) -> None:
            lines = (step / "scan.jsonl").read_text().splitlines()
            r = json.loads(lines[0])
            r["findings"][0]["claim"] += " (changed)"
            lines[0] = json.dumps(r)
            (step / "scan.jsonl").write_text("\n".join(lines) + "\n")

        def hits_edit(step: Path) -> None:
            a = json.loads((step / "audit.json").read_text())
            a["known_issues"].append({"id": "X-FAKE-HIT", "trials": ["t"]})
            (step / "audit.json").write_text(json.dumps(a))

        def verdict_edit(step: Path) -> None:
            v = json.loads((step / "verdicts.json").read_text())
            k = sorted(v)[0]
            v[k]["verdict"] = "real" if v[k]["verdict"] != "real" else "agent_mistake"
            (step / "verdicts.json").write_text(json.dumps(v))

        def verdict_new_key(step: Path) -> None:
            v = json.loads((step / "verdicts.json").read_text())
            v["f" * 64] = {
                "verdict": "real",
                "reason": "prompt changed by the arm's KB",
            }
            (step / "verdicts.json").write_text(json.dumps(v))

        case("identical", lambda s: None, False)
        case("scan_changed", scan_edit, True)
        case("builtin_hits_changed", hits_edit, True)
        case("verdict_changed_shared_key", verdict_edit, True)

        def recorded_by_edit(step: Path) -> None:
            g = json.loads((step / "groups.json").read_text())
            g[0]["recorded_by"] = "SOME-LEARNED-RECORD"
            g[0]["verdict"] = None
            (step / "groups.json").write_text(json.dumps(g))

        case("groups_recorded_by_only", recorded_by_edit, False)
        case("groups_missing", lambda s: (s / "groups.json").unlink(), True)
        case("new_key_same_prompt", verdict_new_key, True)
        case("new_key_changed_prompt", verdict_new_key, False, kb=changed_kb)
        case("run_not_in_phase_a", lambda s: None, True, run_id="run_unknown")
        shared.unlink()
        case("phase_a_missing", lambda s: None, True)
    print("gate test passed")


if __name__ == "__main__":
    main()
