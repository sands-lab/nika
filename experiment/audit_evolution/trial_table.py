"""One row per trial of an evolution run, for the audit agent's Explore step.

Per-trial scans read one trajectory at a time and take the label, the score, and the
run configuration as given. The table puts them side by side so that the agent can
check grading, labels, and run validity across trials, as an open-ended auditor
would, without first reading every file.
"""

from __future__ import annotations

import json
from pathlib import Path

SCORES = ("rca_f1", "detection_score", "fault_type_f1", "localization_f1")


def _read(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _causes(doc: dict) -> str:
    out = []
    for rc in doc.get("root_causes") or []:
        if isinstance(rc, dict):
            res = rc.get("resource_id") or (rc.get("resource") or {}).get("id") or ""
            out.append(f"{rc.get('fault_type')}@{res}")
    return "; ".join(out) or "-"


def _events(path: Path) -> dict:
    info = {"max_steps": "", "timeout_sec": "", "fault_checks": []}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return info
    for line in lines:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        data = ev.get("data") or {}
        if ev.get("event") == "agent_start":
            info["max_steps"] = data.get("max_steps", "")
            info["timeout_sec"] = data.get("timeout_sec", "")
        elif ev.get("event") == "fault_presence_recheck":
            info["fault_checks"].append(f"{data.get('phase')}={data.get('result')}")
    return info


def build(run_dir: Path) -> str:
    """Tab-separated table, one row per trial, sorted by trial id."""
    cols = [
        "trial",
        "scenario",
        "ground_truth",
        "submission",
        "anomaly gt/sub",
        *SCORES,
        "model",
        "max_tokens",
        "max_steps",
        "timeout_sec",
        "commit",
        "fault_checks",
    ]
    rows = ["\t".join(cols)]
    for t in sorted(p for p in (run_dir / "trials").iterdir() if p.is_dir()):
        run = _read(t / "run.json")
        gt = _read(t / "ground_truth.json")
        sub = _read(t / "submission.json")
        metrics = _read(t / "eval_metrics.json")
        ev = _events(t / "nika.jsonl")
        rows.append(
            "\t".join(
                str(x)
                for x in [
                    t.name,
                    run.get("scenario_name", ""),
                    _causes(gt),
                    _causes(sub),
                    f"{gt.get('is_anomaly')}/{sub.get('is_anomaly')}",
                    *(metrics.get(k, "") for k in SCORES),
                    run.get("model", ""),
                    run.get("max_tokens", ""),
                    ev["max_steps"],
                    ev["timeout_sec"],
                    str(run.get("nika_git_commit", ""))[:10],
                    ",".join(ev["fault_checks"]) or "-",
                ]
            )
        )
    return "\n".join(rows) + "\n"
