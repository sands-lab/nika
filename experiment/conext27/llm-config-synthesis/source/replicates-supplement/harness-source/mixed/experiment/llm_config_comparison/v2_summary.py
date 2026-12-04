"""Export round-level data and the Block A interim results."""

import csv
import json
from collections import Counter
from statistics import median

from .metrics import live_pass

SYSTEMS = ("netdojo", "opus", "gpt")
ROUND_FIELDS = (
    "round",
    "model",
    "status",
    "L1",
    "L2",
    "L3",
    "batfish",
    "reused_v1_round_0",
    "startup_ok_routers",
    "total_routers",
    "startup_pct",
    "reachability_passed",
    "reachability_total",
    "reachability_pct",
    "intent_passed",
    "intent_total",
    "intent_pct",
    "intent_categories",
    "batfish_passed",
    "batfish_total",
    "batfish_pct",
    "predicates_fixed",
    "predicates_regressed",
    "changed_devices",
    "changed_device_count",
    "diff_lines_added",
    "diff_lines_removed",
    "llm_wall_s",
    "deploy_verify_wall_s",
    "total_wall_s",
    "live_wall_s",
    "batfish_wall_s",
    "admission_wait_s",
    "error",
    "runtime_error",
)


def collect(root):
    inventory = json.loads((root / "inventory.json").read_text())
    pairs = []
    for key, metadata in inventory.items():
        baseline = root / key / "netdojo/round-0/result.json"
        for system in SYSTEMS:
            directory = root / key / system
            receipts = sorted(
                directory.glob("round-*/result.json"),
                key=lambda path: int(path.parent.name.split("-")[1]),
            )
            rounds = [
                json.loads(path.read_text()) | {"receipt": str(path.relative_to(root))}
                for path in receipts
            ]
            if rounds:
                status = "passed" if live_pass(rounds[-1]) else rounds[-1]["status"]
            else:
                if not baseline.exists():
                    status = "pending-baseline"
                else:
                    baseline_result = json.loads(baseline.read_text())
                    static = (
                        "unsupported"
                        if metadata["platform"] in {"routeros", "nokia_srlinux"}
                        else "passed"
                    )
                    ready = (
                        live_pass(baseline_result)
                        and baseline_result["batfish"] == static
                    )
                    status = "pending-model" if ready else "baseline-gated"
            pairs.append(
                {
                    "variant": key,
                    "system": system,
                    **metadata,
                    "state": status,
                    "rounds": rounds,
                }
            )
    return pairs


def group_rows(pairs):
    for system in SYSTEMS:
        selected = [pair for pair in pairs if pair["system"] == system]
        measured = [pair for pair in selected if pair["rounds"]]
        first = [
            pair["rounds"][0]
            for pair in measured
            if pair["rounds"][0]["status"] == "evaluated"
        ]
        final = [
            pair["rounds"][-1]
            for pair in measured
            if pair["rounds"][-1]["status"] == "evaluated"
        ]
        one_shot = sum(live_pass(round_) for round_ in first)
        converged = [
            pair["rounds"][-1]["round"]
            for pair in measured
            if live_pass(pair["rounds"][-1])
        ]
        wall = [
            round_["total_wall_s"]
            for pair in measured
            for round_ in pair["rounds"]
            if round_.get("total_wall_s") is not None
        ]
        unknown = sum(
            round_.get("total_wall_s") is None
            for pair in measured
            for round_ in pair["rounds"]
        )
        yield {
            "system": system,
            "target": len(selected),
            "observed": len(measured),
            "one_shot": one_shot,
            "measured_first": len(first),
            "measured_final": len(final),
            "final": len(converged),
            "median_round": median(converged) if converged else None,
            "max_round": max(converged) if converged else None,
            "wall_s": round(sum(wall), 1),
            "missing_times": unknown,
        }


def table_header():
    return (
        "| System | Round 0 pass | Final pass | Pairs with receipts | Median repairs | Max repairs | Observed wall (s) | Rounds without timing |\n"
        "|---|---:|---:|---:|---:|---:|---:|---:|"
    )


def table_row(row):
    def display(value):
        return "—" if value is None else value

    return (
        f"| {row['system']} | {row['one_shot']}/{row['measured_first']} | {row['final']}/{row['measured_final']} "
        f"| {row['observed']}/{row['target']} | {display(row['median_round'])} | {display(row['max_round'])} "
        f"| {row['wall_s']} | {row['missing_times']} |"
    )


def block_a_summary(root, pairs):
    selected = [pair for pair in pairs if pair["block"] == "A"]
    lines = ["# Block A convergence", "", table_header()]
    lines.extend(table_row(row) for row in group_rows(selected))
    for system in SYSTEMS:
        histogram = Counter(
            pair["rounds"][-1]["round"]
            for pair in selected
            if pair["system"] == system
            and pair["rounds"]
            and live_pass(pair["rounds"][-1])
        )
        lines.append(
            f"\n{system} successful pairs by number of repair rounds. "
            + (
                ", ".join(
                    f"{round_} → {count}" for round_, count in sorted(histogram.items())
                )
                or "No successful pairs."
            )
        )
    (root / "block-a-summary.md").write_text("\n".join(lines) + "\n")


def export(root, *, completed_block=None):
    pairs = collect(root)
    temporary = root / "trajectories.tmp"
    temporary.write_text(json.dumps(pairs, indent=2) + "\n")
    temporary.replace(root / "trajectories.json")
    fields = (
        "variant",
        "system",
        "block",
        "platform",
        "scale",
        "protocol",
        "nodes",
        "receipt",
        *ROUND_FIELDS,
    )
    temporary = root / "summary.tmp"
    with temporary.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for pair in pairs:
            for round_ in pair["rounds"] or [{}]:
                values = pair | round_
                row = {field: values.get(field) for field in fields}
                if not round_:
                    row["status"] = pair["state"]
                for key, value in row.items():
                    if isinstance(value, (dict, list)):
                        row[key] = json.dumps(value, separators=(",", ":"))
                writer.writerow(row)
    temporary.replace(root / "summary.csv")
    if completed_block == "A":
        block_a_summary(root, pairs)
