"""Use the approved revised S2 judge on the archived harness queue."""

import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

import pairs
import run_model as adapter
import run_revised
from evidence import identifier
from inventory import HF_REVISION
from run_static import read_csv, write_csv
from trajectory import read_calls

RUN = (pairs.OUT / "model_run").resolve()


def apply_results(manifest):
    static = pairs.OUT / "stages_static.csv"
    output = pairs.OUT / "stages.csv"
    if not static.exists():
        static.write_bytes(output.read_bytes())
    stages = read_csv(static)
    finished = {row["job"] for row in read_csv(RUN / "result_index.csv")}
    for row in stages:
        if row["s2"] != "pending":
            continue
        job = identifier(row)
        receipt = RUN / "jobs" / job / "result.json"
        if job in finished:
            result = json.loads(receipt.read_text())
            check_result(result, manifest[job])
            row.update(s2=result["s2"], s2_protocol="harness_revised", s2_reason=result["reason"],
                       s2_evidence_rows=json.dumps(result["evidence_rows"]))
    write_csv(output, list(stages[0]), stages)


def check_result(result, item):
    if result["s2"] == "failure":
        return
    packet = json.loads(Path(item["packet"]).read_text())
    adapter.validate({k:result[k] for k in ("s2", "evidence_rows", "reason")}, packet)
    if result["evidence_rows"]:
        trace = pairs.TRAJ / item["submission"] / "trials" / item["trial"] / "messages.jsonl"
        original = {n for c in read_calls(trace) for n, _ in c.outputs}
        if not set(result["evidence_rows"]) <= original:
            raise ValueError(f"Nonexistent traced output in {item['job']}")


def main():
    queue = read_csv(pairs.OUT / "model_queue.csv")
    manifest = {r["job"]:r for r in read_csv(pairs.OUT / "model_packet_manifest.csv")}
    assert len(queue) == len(manifest) == 1623 and {identifier(r) for r in queue} == set(manifest)
    if "--merge-only" in os.sys.argv:
        apply_results(manifest)
        return
    (RUN / "empty").mkdir(parents=True, exist_ok=True)
    schema = RUN / "schema.json"
    schema.write_text(json.dumps(adapter.SCHEMA))
    adapter.RUN = RUN
    adapter.PROMPT = run_revised.PROMPT
    adapter.COMMAND[-1] = str(schema)
    adapter.make_packet = lambda row, *_: json.loads(Path(manifest[identifier(row)]["packet"]).read_text())
    config = RUN / "config.json"
    if not config.exists():
        config.write_text(json.dumps({
            "command": adapter.COMMAND, "model": "gpt-6.1-sol", "reasoning_effort": "high",
            "auth": "ChatGPT subscription", "host": os.uname().nodename, "workers": 1,
            "release": "0.2.0", "trajectory_revision": HF_REVISION, "rows": len(queue),
            "prompt_sha256": hashlib.sha256(adapter.PROMPT.encode()).hexdigest(),
            "started_utc": datetime.now(timezone.utc).isoformat(),
        }, indent=2) + "\n")
    with (RUN / "result_index.csv").open("w", newline="") as out:
        fields = ("job", "s2", "evidence_rows", "reason", "attempt", "seconds", "usage")
        writer = csv.DictWriter(out, fieldnames=fields)
        writer.writeheader()
        for i, row in enumerate(queue):
            result = adapter.call_model(row, None, None)
            check_result(result, manifest[result["job"]])
            record = {k:result[k] for k in fields}
            for k in ("evidence_rows", "usage"):
                record[k] = json.dumps(record[k])
            writer.writerow(record)
            out.flush()
            if i == 0 and result["s2"] == "failure":
                raise RuntimeError("Harness judge preflight failed. The first receipt is retained.")
    apply_results(manifest)


if __name__ == "__main__":
    main()
