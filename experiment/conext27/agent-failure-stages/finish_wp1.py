"""Verify the approved rerun and regenerate the stage and annotation files."""

from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path

import nika

nika.__path__.append("nika/src/nika")
from evidence import identifier
from run_model import validate
from run_revised import approved_queue
from run_static import read_csv, write_csv

import make_labeling
import outcomes
import reports
import validate_labels
from trajectory import ROOT, read_calls


def main():
    queue = read_csv("model_queue_final.csv")
    revised_jobs = {identifier(row) for row in approved_queue()}
    baseline = {r["job"]: r for r in read_csv("model_run/result_index.csv")}
    records = []
    source_rows = {}
    status = Counter()
    for row in queue:
        job = identifier(row)
        path, result, protocol = outcomes.model_result(row)
        assert path is not None and result["job"] == job
        assert (protocol == "revised") == (job in revised_jobs)
        packet = json.loads(path.with_name("packet.json").read_text())
        assert packet["fault_type"] == row["fault_type"]
        assert packet["fault_resource"] == row["resource_id"]
        if result["s2"] != "failure":
            validate({field: result[field] for field in ("s2", "evidence_rows", "reason")}, packet)
            if result["evidence_rows"]:
                key = row["submission"], row["trial"]
                if key not in source_rows:
                    trace = ROOT / "trajectories/0.2.0" / key[0] / "trials" / key[1] / "messages.jsonl"
                    source_rows[key] = {line for call in read_calls(trace) for line, _ in call.outputs}
                assert set(result["evidence_rows"]) <= source_rows[key], job
        else:
            assert not result["evidence_rows"] and result["reason"]
        old = baseline.get(job, {})
        records.append(row | {
            "job": job, "model_s2": result["s2"], "protocol": protocol,
            "baseline_s2": old.get("s2", ""), "baseline_reason": old.get("reason", ""),
            "model_evidence_rows": json.dumps(result["evidence_rows"]),
            "model_reason": result["reason"], "raw_receipt": str(path),
            "attempt": result["attempt"], "elapsed_seconds": result["seconds"],
            "input_tokens": result["usage"].get("input_tokens", ""),
            "cached_input_tokens": result["usage"].get("cached_input_tokens", ""),
            "output_tokens": result["usage"].get("output_tokens", ""),
        })
        status[protocol, old.get("s2", ""), result["s2"]] += 1
    assert len(records) == 727 and len({r["job"] for r in records}) == 727
    write_csv("model_s2.csv", list(records[0]), records)
    outcomes.main()
    reports.main()
    make_labeling.main()
    validate_labels.main()
    final = read_csv("stages.csv")
    assert not any(r["s2"] == "pending" for r in final)
    assert len(read_csv("labeling/static_labels.csv")) == len(read_csv("labeling/model_labels.csv")) == 60
    assert len(read_csv("labeling/model_unclear_labels.csv")) == 10
    fault = [r for r in final if r["fault_type"]]
    summary = {
        "finished_utc": datetime.now(timezone.utc).isoformat(),
        "source_trials": 1275, "excluded_gemma_trials": 15,
        "retained_trials": 1260, "fault_resource_rows": len(fault),
        "s2_eligible_fault_rows": sum(r["s2"] != "unknowable" for r in fault),
        "s2_unknowable": sum(r["s2"] == "unknowable" for r in fault),
        "static_s2_yes": 381, "static_s2_no": 152, "model_queue": len(queue),
        "model_counts": dict(Counter(r["model_s2"] for r in records)),
        "model_transitions": {"/".join(parts): n for parts, n in sorted(status.items())},
        "all_s2_counts": dict(Counter(r["s2"] for r in fault)),
        "labeling_static": 60, "labeling_model": 60, "labeling_model_unclear": 10,
    }
    Path("final_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
