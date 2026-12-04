"""Search all diagnosis results for a missed static witness before applying S1."""

import json
from pathlib import Path

import nika
import yaml

nika.__path__.append("nika/src/nika")
from nika.agents.oracle.plan import row_plans
from nika.problems.rca import RootCause
from nika.workflows.benchmark.trials import case_key_for_row

from run_static import read_csv, write_csv
from static_s2 import (
    POLICY, TRUNCATED, WITHHELD, authored_command, command_text, direct_witness,
    load_injection, oracle_witness, output_text,
)
from trajectory import ROOT, read_calls


def main():
    catalogs = {
        (rev, case_key_for_row(c)): c
        for rev in "AB"
        for c in yaml.safe_load(Path(f"inputs/test-{rev}.yaml").read_text())["cases"]
    }
    decisions = []
    rows = read_csv("static_s2_final.csv")
    for row in rows:
        if row["s2_source"] != "no_s1_or_matched_witness":
            continue
        case = catalogs[row["revision"], row["task"]]
        fault_type, resource_id = row["fault_type"], row["resource_id"]
        resource = next(c["resource"] for c in case["root_causes"]
                        if RootCause.model_validate(c).pair_key() == (resource_id, fault_type))
        trial = ROOT / "trajectories/0.2.0" / row["submission"] / "trials" / row["trial"]
        params, expected = load_injection(trial / "nika.jsonl", fault_type, case)
        samples = []
        for call in read_calls(trial / "messages.jsonl"):
            if authored_command(call):
                break
            if command_text(call).lstrip().startswith(("echo ", "printf ")):
                continue
            for index, raw in call.outputs:
                text = output_text(raw)
                if text.strip() and not (
                    POLICY.truncated_regex.search(text) or TRUNCATED.search(text)
                    or POLICY.tool_error_regex.search(text) or WITHHELD.search(text)
                ):
                    samples.append((call, index, text))
        hits = [
            index for call, index, text in samples
            if direct_witness(fault_type, resource, call, text, params, expected, row["task"])
        ]
        if not hits:
            try:
                plans = row_plans(case, release="0.2.0")
            except Exception:
                plans = []
            hits = oracle_witness(plans, fault_type, resource, samples, len(case["root_causes"]) == 1)
        decisions.append({
            "submission": row["submission"], "trial": row["trial"], "resource_id": resource_id,
            "fault_type": fault_type, "tool_output_rows_checked": len(samples),
            "missed_witness_rows": json.dumps(sorted(set(hits))),
        })
    write_csv("gate_verification.csv", list(decisions[0]), decisions)
    print(len(decisions), "gate rows checked.", sum(r["missed_witness_rows"] != "[]" for r in decisions), "missed witnesses.")


if __name__ == "__main__":
    main()
