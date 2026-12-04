"""Render the CoNEXT RQ1 v2 report from round receipts."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path

from .metrics import live_pass
from .v2_summary import collect, group_rows, table_header, table_row

SYSTEMS = {"netdojo": "NetDojo", "opus": "Claude Opus 5.5", "gpt": "GPT-6.1-sol"}
PLATFORMS = {
    "frr": "FRR",
    "iosxr": "IOS XR",
    "routeros": "RouterOS",
    "nokia_srlinux": "SR Linux",
    "sonic": "SONiC",
}


def receipt(round_, root):
    filename = round_["receipt"]
    return root / filename


def link(round_):
    return f"[Round {round_['round']} receipt](full/{round_['receipt']})"


def metric_title(pair):
    return f"{pair['variant']} · {SYSTEMS[pair['system']]}"


def layer_table(pairs):
    lines = [
        "## Verification layers",
        "",
        "Each denominator counts receipts with a determinate result for that layer.",
        "",
        "| System | Round | Startup | Reachability | Live intent | Batfish |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for system, name in SYSTEMS.items():
        measured = [
            pair["rounds"]
            for pair in pairs
            if pair["system"] == system and pair["rounds"]
        ]
        for index, label in ((0, "Round 0"), (-1, "Final")):
            cells = []
            for layer in ("L1", "L2", "L3", "batfish"):
                values = Counter(rounds[index][layer] for rounds in measured)
                total = values["passed"] + values["failed"]
                cells.append(f"{values['passed']}/{total}" if total else "—")
            lines.append(f"| {name} | {label} | " + " | ".join(cells) + " |")
    return lines


def example_predicate(root, round_):
    directory = receipt(round_, root).parent
    candidates = []
    for path in sorted(
        directory.glob("runtime-*.json"),
        key=lambda path: (not path.name.startswith("runtime-healthy"), path.name),
    ):
        if path.name == "runtime-ping.json":
            continue
        report = json.loads(path.read_text())
        candidates.extend(
            (row, path) for row in report["results"] if row["status"] == "failed"
        )
    if not candidates:
        return link(round_)
    row, path = candidates[0]
    detail = {
        key: value
        for key, value in row.get("evidence", {}).items()
        if key.startswith(("expected", "observed"))
        or key in {"full_router_ids", "local_node", "remote_node", "peer_router_id"}
    }
    evidence = f" — `{json.dumps(detail, sort_keys=True)}`" if detail else ""
    return f"`{row['intent']}`{evidence}. [Verifier receipt](full/{path.relative_to(root)})"


def explain_divergence(root, bucket, round_):
    directory = receipt(round_, root).parent
    if bucket == "live passed / Batfish failed":
        path = next(
            (
                path
                for path in sorted(directory.glob("static-*.json"))
                if json.loads(path.read_text())["status"] == "failed"
            ),
            None,
        )
        if path:
            result = json.loads(path.read_text())
            failed = [
                row["intent"] for row in result["results"] if row["status"] == "failed"
            ]
            failed.extend(
                row["check"]
                for row in result.get("sanity", [])
                if row["status"] == "failed"
            )
            if failed:
                return f"`{failed[0]}`. [Static receipt](full/{path.relative_to(root)})"
    elif round_["L3"] == "failed":
        return example_predicate(root, round_)
    return link(round_)


def round_zero_findings(root, pairs):
    lines = ["## Round 0 silent intent violations and Batfish divergence", ""]
    observed = [
        pair for pair in pairs if pair["rounds"] and pair["rounds"][0]["round"] == 0
    ]
    first = [(pair, pair["rounds"][0]) for pair in observed]
    comparable = [
        (pair, round_)
        for pair, round_ in first
        if round_["batfish"] in {"passed", "failed"}
        and (
            live_pass(round_) or "failed" in {round_["L1"], round_["L2"], round_["L3"]}
        )
    ]
    silent = [
        (pair, round_)
        for pair, round_ in first
        if round_["L2"] == "passed" and round_["L3"] == "failed"
    ]
    l2_pass = sum(
        round_["L2"] == "passed" and round_["L3"] in {"passed", "failed"}
        for _, round_ in first
    )
    lines.append(
        f"{len(silent)} of {l2_pass} pairs with passing L2 and measured L3 failed a live intent at Round 0. There are {len(first)}/{len(pairs)} Round 0 receipts."
    )
    if silent:
        lines.append("")
        lines.extend(
            f"- {metric_title(pair)}. {example_predicate(root, round_)}"
            for pair, round_ in silent
        )
    lines.extend(
        [
            "",
            f"Both live and Batfish outcomes were determinate for {len(comparable)}/{len(pairs)} pairs.",
            "",
        ]
    )
    for title, predicate in [
        (
            "live passed / Batfish failed",
            lambda round_: live_pass(round_) and round_["batfish"] == "failed",
        ),
        (
            "Batfish passed / live failed",
            lambda round_: not live_pass(round_) and round_["batfish"] == "passed",
        ),
    ]:
        mismatches = [
            (pair, round_) for pair, round_ in comparable if predicate(round_)
        ]
        lines.append(
            f"- **{title}** occurred in {len(mismatches)}/{len(comparable)} cases."
        )
        lines.extend(
            f"  - {metric_title(pair)}. {explain_divergence(root, title, round_)}"
            for pair, round_ in mismatches
        )
    statuses = Counter(round_["batfish"] for _, round_ in first)
    if statuses:
        lines.extend(
            [
                "",
                "Batfish Round 0 outcomes by status. "
                + ", ".join(
                    f"{status} {count}" for status, count in sorted(statuses.items())
                )
                + ".",
            ]
        )
    return lines


def startup_schema_error(round_):
    for message in round_.get("startup_errors", {}).values():
        error = re.search(
            r"Schema '([^']+)' (has no child with name '[^']+'|is a leaf-list)",
            message,
        )
        if error:
            return error[0]
    return None


def startup_oscillation(pair):
    errors = [startup_schema_error(round_) for round_ in pair["rounds"]]
    return any(
        first and middle and first == last and first != middle
        for first, middle, last in zip(errors, errors[1:], errors[2:])
    )


def trajectory_tables(pairs):
    lines = ["## Representative repair trajectories", ""]
    repaired = [pair for pair in pairs if len(pair["rounds"]) >= 2]
    choices = (
        (
            "Gradual improvement",
            lambda pair: (
                live_pass(pair["rounds"][-1])
                and sum(
                    right["intent_pct"] > left["intent_pct"] >= 0
                    and 0 < right["intent_pct"] < 100
                    for left, right in zip(pair["rounds"], pair["rounds"][1:])
                )
                >= 1
            ),
        ),
        (
            "Mid-repair regression",
            lambda pair: any(
                round_.get("predicates_regressed") for round_ in pair["rounds"][1:]
            ),
        ),
        (
            "Persistent native or Large failure",
            lambda pair: (
                pair["rounds"][-1]["round"] == 8
                and not live_pass(pair["rounds"][-1])
                and (pair["scale"] == "large" or pair["platform"] != "frr")
            ),
        ),
        (
            "Repair after a passing ping check",
            lambda pair: (
                pair["rounds"][0]["L2"] == "passed"
                and pair["rounds"][0]["L3"] == "failed"
                and live_pass(pair["rounds"][-1])
            ),
        ),
        ("Startup schema oscillation", startup_oscillation),
    )
    used = set()
    for title, select in choices:
        pair = next(
            (
                pair
                for pair in repaired
                if metric_title(pair) not in used and select(pair)
            ),
            None,
        )
        if pair is None:
            if title == "Mid-repair regression" and not any(
                select(candidate) for candidate in repaired
            ):
                lines.extend(
                    [
                        "No live predicate moved from a measured pass to a measured failure in adjacent rounds. The tables below include regressions at router startup.",
                        "",
                    ]
                )
                continue
            lines.extend(
                [f"No measured trajectory met the criterion for {title.lower()}.", ""]
            )
            continue
        used.add(metric_title(pair))
        lines.extend(
            [
                f"### {title} · {metric_title(pair)}",
                "",
                "| Round | Changed devices | Lines added / removed | Router startup | Live intent passed | Predicates fixed / regressed |",
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        for item in pair["rounds"]:
            percentage = item.get("intent_pct")
            intent = f"{percentage:.1f}%" if percentage is not None else "—"
            lines.append(
                f"| {link(item)} | {item.get('changed_device_count', '—')} | "
                f"{item.get('diff_lines_added', '—')} / {item.get('diff_lines_removed', '—')} | "
                f"{item.get('startup_ok_routers', '—')}/{item.get('total_routers', '—')} | "
                f"{intent} | {len(item.get('predicates_fixed', []))} / {len(item.get('predicates_regressed', []))} |"
            )
        lines.append("")
        if title == "Startup schema oscillation":
            for item in pair["rounds"]:
                if (error := startup_schema_error(item)) is not None:
                    lines.append(
                        f"- Round {item['round']} reported `{error}`. {link(item)}"
                    )
            lines.append("")
    return lines


def retries(root, pairs):
    lines = ["## Retries", ""]
    variants = dict.fromkeys(pair["variant"] for pair in pairs)
    for key in variants:
        for path in sorted((root / key / "baseline-retries").glob("*/result.json")):
            prior = json.loads(path.read_text())
            error = (
                prior.get("error")
                or prior.get("runtime_error")
                or (
                    f"L1 {prior['L1']}, L2 {prior['L2']}, L3 {prior['L3']}, Batfish {prior['batfish']}"
                )
            )
            lines.append(
                f"- {key} baseline retry after {error}. [Original attempt](full/{path.relative_to(root)})"
            )
    for pair in pairs:
        for round_ in pair["rounds"]:
            directory = receipt(round_, root).parent
            provider = directory / "provider-retries.json"
            if provider.is_file():
                failures = json.loads(provider.read_text())
                reasons = Counter(item["error"] for item in failures)
                summary = ", ".join(
                    f"{reason} ×{count}" for reason, count in reasons.items()
                )
                lines.append(
                    f"- {metric_title(pair)}, Round {round_['round']}. {summary}. [Provider retry log](full/{provider.relative_to(root)})"
                )
            if round_.get("live_retries"):
                count = len(round_["live_retries"])
                lines.append(
                    f"- {metric_title(pair)}, Round {round_['round']} repeated live verification {count} time(s). {link(round_)}"
                )
    if len(lines) == 2:
        lines.append("No retries have been recorded in the selected receipts.")
    return lines


def report(root, preface):
    data = root / "full"
    pairs = collect(data)
    lines = ["# RQ1 v2 configuration synthesis comparison", ""]
    lines.extend(preface.rstrip().splitlines())
    lines.extend(
        [
            "",
            "## Live outcomes",
            "",
            "The median and maximum count repair rounds among successful pairs. Wall time sums the measured round durations and can exceed elapsed execution time because rounds ran concurrently.",
            "",
            table_header(),
        ]
    )
    lines.extend(
        table_row(row | {"system": SYSTEMS[row["system"]]}) for row in group_rows(pairs)
    )
    lines.append("")
    lines.extend(layer_table(pairs))
    for field in ("platform", "scale", "protocol"):
        lines.extend(["", f"## Outcomes by {field}", ""])
        for value in dict.fromkeys(pair[field] for pair in pairs):
            label = PLATFORMS.get(value, value.title() if field == "scale" else value)
            lines.extend([f"### {label}", "", table_header()])
            lines.extend(
                table_row(row | {"system": SYSTEMS[row["system"]]})
                for row in group_rows([pair for pair in pairs if pair[field] == value])
            )
            lines.append("")
    lines.extend(round_zero_findings(data, pairs))
    lines.append("")
    lines.extend(trajectory_tables(pairs))
    lines.extend(retries(data, pairs))
    lines.append("")
    lines.extend(["## Gated or incomplete pairs", ""])
    incomplete = [
        pair
        for pair in pairs
        if not pair["rounds"] or pair["rounds"][-1]["status"] == "error"
    ]
    if incomplete:
        for pair in incomplete:
            if pair["rounds"]:
                round_ = pair["rounds"][-1]
                reason = round_.get("error") or round_.get("runtime_error") or "Error"
                lines.append(
                    f"- {metric_title(pair)}. {reason} [{pair['state']}](full/{round_['receipt']})."
                )
            else:
                lines.append(f"- {metric_title(pair)}. {pair['state']}.")
    else:
        lines.append("All pairs have measured round receipts.")
    lines.extend(
        [
            "",
            "[Round CSV](full/summary.csv) · [Full trajectories](full/trajectories.json) · [Variant inventory](full/inventory.json) · [Archived v1 report](archive/v1-2round-reachability/REPORT.md)",
            "",
        ]
    )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("preface", type=Path)
    args = parser.parse_args()
    (args.root / "REPORT.md").write_text(report(args.root, args.preface.read_text()))


if __name__ == "__main__":
    main()
