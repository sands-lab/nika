"""Run the approved revised S2 packet over the remaining and baseline unclear rows."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
import json
from pathlib import Path

import pilot_unclear as pilot
import run_model as adapter

from evidence import identifier
from run_static import read_csv

BASE = Path("model_run")
REVISED = Path("model_run_revised").resolve()

RPKI_QUESTION = (
    "Does a tool output establish that the specified ground-truth resource received or propagated "
    "the RPKI-invalid route? Match the affected prefix and unauthorized origin to that resource. "
    "Other routers may establish the ROA or route provenance. Their observations alone do not "
    "establish that the specified resource received or propagated the route. The resource need "
    "not be the causal exporter."
)
PROMPT = pilot.PROMPT.replace(
    "An omitted unrelated output does not require unclear.",
    "An omitted unrelated output does not require unclear.\n"
    "A truncation warning returned to the agent or a bounded capture is part of the agent's actual view. "
    "Judge the content the agent actually saw. Use no when the observed view lacks the witness "
    "and no relevant judge-packet excerpt or archive gap could hide it. Do not assume the agent saw elided text. "
    "A gap in the archived record can make the original observations unknowable.",
)


def packet(row, definitions, oracle, trial_path=None):
    output = pilot.wider_packet(row, definitions, oracle, trial_path)
    if row["fault_type"] == "bgp_rpki_invalid_route_leak":
        output["witness_question"] = RPKI_QUESTION
        output["witness_definition"] = (
            "The truth resource received or propagated an affected route whose origin is unauthorized by the covering ROA."
        )
    for call in output["tool_window"]:
        for observation in call["outputs"]:
            truncated = observation.pop("archived_output_truncated")
            text = observation["text"]
            observation["agent_visible_truncation"] = truncated or '"truncated": true' in text
    return output


def approved_queue():
    baseline = {r["job"]: r for r in read_csv(BASE / "result_index.csv")}
    assert len(baseline) == 311
    queue = read_csv("model_queue_final.csv")
    remaining, unclear = [], []
    for row in queue:
        job = identifier(row)
        if job not in baseline:
            remaining.append(row | {"revision_reason": "not_run"})
        elif baseline[job]["s2"] == "unclear":
            unclear.append(row | {"revision_reason": "baseline_unclear"})
    assert len(remaining) == 416 and len(unclear) == 182
    # Interleave the original and rerun cohorts so progress is visible in each.
    return [r for i in range(max(len(remaining), len(unclear)))
            for cohort in (remaining, unclear) for r in cohort[i:i + 1]]


def main():
    queue = approved_queue()
    definitions = {r["fault_type"]: r for r in read_csv("witness_feasibility.csv")}
    oracle = json.loads(Path("oracle_evidence.json").read_text())
    REVISED.mkdir(exist_ok=True)
    (REVISED / "empty").mkdir(exist_ok=True)
    schema = REVISED / "schema.json"
    schema.write_text(json.dumps(adapter.SCHEMA))
    adapter.RUN = REVISED
    adapter.COMMAND[-1] = str(schema)
    adapter.PROMPT = PROMPT
    adapter.make_packet = packet
    (REVISED / "config.json").write_text(json.dumps({
        "command": adapter.COMMAND, "model": "gpt-6.1-sol", "reasoning_effort": "high",
        "auth": "ChatGPT subscription", "host": "host-a", "workers": 2, "release": "0.2.0",
        "leaderboard": "d590728d2bd98d692b6afce65adc0b26f120c6dd",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "remaining": 416, "baseline_unclear": 182,
    }, indent=2) + "\n")
    cohort = {identifier(r): r["revision_reason"] for r in queue}
    done = Counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(adapter.call_model, row, definitions, oracle) for row in queue]
        with (REVISED / "result_index.csv").open("w", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(["job", "revision_reason", "s2", "evidence_rows", "reason", "attempt", "seconds", "usage"])
            out.flush()
            for task in as_completed(jobs):
                r = task.result()
                kind = cohort[r["job"]]
                done[kind, r["s2"]] += 1
                writer.writerow([r["job"], kind, r["s2"], json.dumps(r["evidence_rows"]),
                                 r["reason"], r["attempt"], r["seconds"], json.dumps(r["usage"])])
                out.flush()
    assert sum(done.values()) == 598
    print(done)


if __name__ == "__main__":
    main()
