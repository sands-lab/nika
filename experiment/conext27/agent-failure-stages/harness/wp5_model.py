"""Prepare, judge, and merge S2 decisions for the selected WP5 traces."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import run_model as adapter
import run_revised
from evidence import identifier
from historical_s2 import FAULTS, incast, partial_write, flap, sender, flow_loop, tcam, log_receipts
from run_static import read_csv, write_csv
from static_s2 import authored_command, output_text
from trajectory import read_calls
from window_review import redact_operational_commands

from wp5 import OUT

RUN = (OUT / "model_run").resolve()
MANIFEST = OUT / "model_manifest.csv"
STATIC = OUT / "stages_prepared.csv"


def historical_witness(row, trace):
    fault = row["fault_type"]
    if fault not in FAULTS:
        return None
    details = log_receipts(trace, fault)["verify"][1]
    calls = read_calls(trace)
    cutoff = next((c.row for c in calls if authored_command(c)), float("inf"))
    observations = [(n, call, output_text(text)) for call in calls if call.row < cutoff
                    for n, text in call.outputs]
    if fault == "incast_traffic_network_limitation":
        cites, reason = incast(observations, details)
        question = f"Does the affected interface {details['egress']} show its injected TBF at 1 Mbit/s, 32 KiB burst, and 16 KiB limit?"
    elif fault == "p4runtime_partial_write":
        mode, cites, reason = partial_write(observations, details)
        if mode == "route_deleted":
            question = f"Does a complete live LPM read on leaf_1 show the table is nonempty but missing {details['artifact']['prefix']}?"
        else:
            question = (f"Does the live read on leaf_1 show the selector memberships {details['groups']} "
                        f"with the unchanged route mappings {details['routes']}?")
    elif fault == "link_flap":
        _, cites, reason = flap(observations, None)
        question = ("Does the affected link show a timestamped interface deletion followed by re-addition, "
                    "periodic loss and recovery, or an OpenFlow port renumbering on leaf_1:eth1 with a stale rule sending to port 2?")
    elif fault == "p4_tcam_entry_corruption":
        cites, reason = tcam(observations, details, None)
        question = (f"Does a live result show the exact internal_fault_drop entry for {details['target_ip']} on spine_1, "
                    "or a controlled target probe with an increase at spine_1 ingress and unchanged egress? "
                    "An INT path that stops at gateway_2 alone leaves the drop location unresolved.")
    elif fault == "sender_resource_contention":
        cites, reason = sender(observations, details)
        question = (f"Does web report its realized {details['expected_nano_cpus'] / 1_000_000_000:g}-CPU quota "
                    "with observed throttling or stress-ng workers? A command timeout is a symptom.")
    elif fault == "flow_rule_loop":
        mode, cites, reason = flow_loop(observations, details, None)
        port = details.get("ofport0") or "3"
        action = "returns to reserved IN_PORT" if mode == "ttl_bounded_loop" else f"numerically outputs to port {port}"
        question = f"Does a live flow on leaf_1 match priority 50000 and ingress port {port}, and {action}?"
    else:
        raise ValueError(f"Unexpected attack case in the WP5 non-attack cohort: {fault}")
    return question, cites, reason


def prepare():
    definitions = {r["fault_type"]: r for r in read_csv("witness_feasibility.csv")}
    oracle = json.loads(Path("oracle_evidence.json").read_text())
    prepared = read_csv(OUT / "stages_static.csv")
    directory = RUN / "input"
    directory.mkdir(parents=True, exist_ok=True)
    queue = []
    for row in prepared:
        if not row["trace"] or not row["fault_type"]:
            continue
        trace = Path(row["trace"]).resolve()
        historical = historical_witness(row, trace)
        if historical:
            question, evidence, reason = historical
            if evidence:
                row.update(s2="yes", s2_reason=reason, s2_evidence_rows=json.dumps(evidence), s2_layer="static",
                           s2_protocol="wp5_historical_static")
            elif row["s2"] == "yes":
                row.update(s2="pending", s2_layer="model", s2_reason="historical_witness_requires_review",
                           s2_evidence_rows="[]")
        if row["s2"] != "pending":
            continue
        job = identifier(row)
        packet = run_revised.packet(row, definitions, oracle, trace.parent)
        if historical:
            packet.update(witness_definition=question, witness_question=question, oracle_expected_observations=[])
        redact_operational_commands(packet)
        target = directory / f"{job}.json"
        target.write_text(json.dumps(packet, ensure_ascii=False) + "\n")
        queue.append({"job": job, "submission": row["submission"], "trial": row["trial"], "fault_type": row["fault_type"],
                      "resource_id": row["resource_id"], "trace": str(trace), "packet": str(target),
                      "historical_witness": bool(historical), "reason": row["s2_reason"]})
    assert queue and len({r["job"] for r in queue}) == len(queue)
    assert all(row["trace"] for row in prepared if row["s2"] == "pending")
    write_csv(STATIC, list(prepared[0]), prepared)
    write_csv(MANIFEST, list(queue[0]), queue)
    print(f"Prepared {len(queue)} blinded packets")


def verified_result(item):
    receipt = RUN / "jobs" / item["job"] / "result.json"
    if not receipt.exists():
        return None
    result = json.loads(receipt.read_text())
    assert result["job"] == item["job"]
    if result["s2"] != "failure":
        packet = json.loads(Path(item["packet"]).read_text())
        adapter.validate({k: result[k] for k in ("s2", "evidence_rows", "reason")}, packet)
        original = {n for call in read_calls(Path(item["trace"])) for n, _ in call.outputs}
        assert set(result["evidence_rows"]) <= original
    return result


def merge(items, complete=False):
    receipts = {item["job"]: result for item in items if (result := verified_result(item))}
    assert not complete or len(receipts) == len(items)
    stages = read_csv(STATIC)
    for row in stages:
        if row["s2"] != "pending":
            continue
        if result := receipts.get(identifier(row)):
            row.update(s2=result["s2"], s2_evidence_rows=json.dumps(result["evidence_rows"]),
                       s2_reason=result["reason"], s2_protocol="wp5_revised")
    write_csv(OUT / "stages.csv", list(stages[0]), stages)
    if receipts:
        records = list(receipts.values())
        fields = list(records[0])
        write_csv(RUN / "result_index.csv", fields, [{k: json.dumps(r[k]) if k in {"evidence_rows", "usage", "errors"}
                                                      else r[k] for k in fields} for r in records])
    print(f"Merged {len(receipts)}/{len(items)} receipts")


def run(items, workers):
    by_id = {r["job"]: r for r in items}
    (RUN / "empty").mkdir(exist_ok=True)
    schema = RUN / "schema.json"
    schema.write_text(json.dumps(adapter.SCHEMA))
    adapter.RUN = RUN
    adapter.COMMAND[-1] = str(schema)
    adapter.PROMPT = run_revised.PROMPT
    adapter.make_packet = lambda row, *_: json.loads(Path(by_id[identifier(row)]["packet"]).read_text())
    config = RUN / "config.json"
    config.write_text(json.dumps({"model": "gpt-6.1-sol", "reasoning": "high", "auth": "ChatGPT subscription",
                                 "workers": workers, "started_utc": datetime.now(timezone.utc).isoformat(),
                                 "summary_sha256": hashlib.sha256(Path("../wp5/summary.csv").read_bytes()).hexdigest(),
                                 "prompt": adapter.PROMPT}, indent=2) + "\n")
    outstanding = [item for item in items if not verified_result(item)]
    if outstanding:
        first = adapter.call_model(outstanding[0], None, None)
        if first["s2"] == "failure":
            merge(items)
            raise RuntimeError("WP5 judge preflight failed. Its raw receipt was retained.")
        with ThreadPoolExecutor(max_workers=workers) as executor:
            for _ in executor.map(lambda item: adapter.call_model(item, None, None), outstanding[1:]):
                pass
    merge(items, complete=True)


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("mode", choices=("prepare", "run", "merge"))
    cli.add_argument("--workers", type=int, choices=(1, 2, 3, 4), default=1)
    args = cli.parse_args()
    if args.mode == "prepare":
        prepare()
    elif args.mode == "run":
        run(read_csv(MANIFEST), args.workers)
    else:
        merge(read_csv(MANIFEST))


if __name__ == "__main__":
    main()
