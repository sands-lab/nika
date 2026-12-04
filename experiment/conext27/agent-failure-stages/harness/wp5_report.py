"""Summarize task-paired behavior and resource-level stage migration for WP5."""

from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import mean

from behavior import tool_actions
from outcomes import distribution, earliest_failure
import pairs
from run_static import read_csv, write_csv
from wp5 import GPT_CODEX, GPT_SWEEP, OUT, QWEN_SWEEP

CC, REACT = pairs.MODELS["Qwen3.8"]
ARMS = {"Qwen3.8": {"Claude Code": CC, "ReAct": REACT} | QWEN_SWEEP,
        "GPT-6.1-sol": {"Codex": GPT_CODEX} | GPT_SWEEP}
METRICS = ("steps", "tool_calls", "diagnosis_tool_calls", "diagnosis_tool_types", "all_diagnosis_tool_calls",
           "all_diagnosis_tool_types", "recorded_diagnosis_requests", "first_touch_tool_step", "first_touch_request_step",
           "devices", "commands", "attempted_submission", "submitted", "stop_before_cap",
           "stop_before_cap_no_submission", "step_limit", "in_tokens", "out_tokens")
RATIOS = (("touch_rate", "first_touch_tool_step", "scope_fault"),
          ("tool_error_rate", "structured_tool_errors", "observed_tool_outcomes"),
          *((label, label, "structured_tool_errors") for label in (
              "error_retry_same_args", "error_change_args_same_tool", "error_switch_tool", "error_no_later_tool",
              "error_no_later_tool_then_submission", "error_no_later_tool_no_submission")))


def groups(records, task_key):
    grouped = defaultdict(list)
    for r in records:
        grouped[r["submission"], r[task_key]].append(r)
    return grouped


def comparisons():
    selected = defaultdict(list)
    for row in read_csv(OUT / "rca_tasks.csv"):
        if row["delta"]:
            selected[row["model"], row["comparison"]].append(row["case_key"])
    for (model, label), cases in selected.items():
        right, left = label.split(" minus ")
        yield {"model": model, "comparison": label}, cases, (left, right), (ARMS[model][left], ARMS[model][right])


def summarize_behavior(behavior):
    metrics, tools = [], []
    tool_cache = {}
    for info, tasks, arm_names, arms in comparisons():
        observations = [tuple(behavior[arm, task] for arm in arms) for task in tasks]
        expected = [3 if arm.startswith("2026") else 1 for arm in arms]
        assert all([len(l), len(r)] == expected for l, r in observations), (info, expected)
        for name in METRICS:
            eligible = []
            for pair in observations:
                values = [[float(r[name]) for r in side if r.get(name) not in (None, "")] for side in pair]
                if all(values):
                    eligible.append(values)
            means = [mean(mean(pair[i]) for pair in eligible) for i in range(2)] if eligible else [None, None]
            n = [sum(len(p[i]) for p in eligible) for i in range(2)]
            metrics.append(info | {"metric": name, "aggregate": "mean_of_task_means",
                                    "paired_tasks": len(eligible), "left_denominator": n[0], "right_denominator": n[1],
                                    "left": means[0], "right": means[1], "delta": means[1] - means[0] if eligible else None})
        for label, numerator, denominator in RATIOS:
            n, y = [0, 0], [0, 0]
            for pair in observations:
                for i, side in enumerate(pair):
                    n[i] += sum(int(r[denominator]) for r in side)
                    y[i] += sum(bool(r[numerator]) for r in side) if label == "touch_rate" else sum(int(r[numerator]) for r in side)
            left, right = [y[i] / n[i] if n[i] else None for i in range(2)]
            metrics.append(info | {"metric": label, "aggregate": "pooled_rate", "paired_tasks": len(tasks),
                                    "left_denominator": n[0], "right_denominator": n[1],
                                    "left": left, "right": right, "delta": right-left if left is not None and right is not None else None})
        for i, name in enumerate(arm_names):
            counts = Counter()
            for pair in observations:
                for row in pair[i]:
                    path = row["trace"]
                    if path not in tool_cache:
                        calls, _, _, _, steps = tool_actions(Path(path))
                        tool_cache[path] = Counter(("network_diagnosis", c.tool) for c in calls)
                        tool_cache[path].update(("all_diagnosis", s.tool) for s in steps if s.phase == "diagnosis" and s.kind == "tool_call")
                    counts.update(tool_cache[path])
            totals = Counter()
            for (scope, _), n in counts.items():
                totals[scope] += n
            tools.extend(info | {"harness": name, "scope": scope, "tool": tool, "calls": n,
                                 "scope_calls": totals[scope], "share": n/totals[scope]}
                         for (scope, tool), n in sorted(counts.items()))
    return metrics, tools


def retrospective():
    rows = read_csv(OUT / "stages.csv")
    history = read_csv("opus_validation/historical_s2/decisions.csv")
    labels = {(r["submission"], r["trial"], r["fault_type"], r["resource_id"]): r for r in history}
    for row in rows:
        prior = labels.get(tuple(row[k] for k in ("submission", "trial", "fault_type", "resource_id")))
        row["archive_original_s2"] = row.get("s2", "") if row["submission"].startswith("2026") else ""
        if prior:
            assert prior["s2_original"] == row["s2"]
            row.update(s2=prior["s2_historical"], s2_reason=prior["reason"],
                       s2_evidence_rows=prior["agent_visible_rows"], s2_protocol="wp5_historical_archive_overlay")
    return rows


def summarize_stages(stages):
    funnel, moves = [], []
    for info, tasks, names, arms in comparisons():
        transition = Counter()
        weighted = Counter()
        compared = [[], []]
        for task in tasks:
            by_key = [defaultdict(list), defaultdict(list)]
            for i, arm in enumerate(arms):
                for row in stages[arm, task]:
                    by_key[i][row["fault_type"], row["resource_id"]].append(row)
                    compared[i].append(row)
            assert by_key[0] and by_key[0].keys() == by_key[1].keys(), (info, task)
            for key, left in by_key[0].items():
                right = by_key[1][key]
                assert (len(left), len(right)) == tuple(3 if arm.startswith("2026") else 1 for arm in arms)
                if not key[0]:
                    continue
                for a in left:
                    for b in right:
                        k = a["family"], earliest_failure(a), earliest_failure(b)
                        transition[k] += 1
                        weighted[k] += 1/(len(left)*len(right))
        for i, (name, rows) in enumerate(zip(names, compared)):
            stats = distribution(rows)
            funnel.append(info | {"side": ("left", "right")[i], "harness": name, "paired_tasks": len(tasks), **stats})
        total = sum(weighted.values())
        totals = Counter()
        raw_totals = Counter()
        for (family, source, dest), count in sorted(transition.items()):
            w = weighted[family, source, dest]
            totals[source, dest] += w
            raw_totals[source, dest] += count
            moves.append(info | {"family": family, "left_first_loss": source, "right_first_loss": dest,
                                 "raw_pairs": count, "weighted_pairs": round(w, 6), "total_weight": round(total, 6)})
        moves.extend(info | {"family": "all", "left_first_loss": a, "right_first_loss": b,
                             "raw_pairs": raw_totals[a, b], "weighted_pairs": round(w, 6), "total_weight": round(total, 6)}
                     for (a, b), w in sorted(totals.items()))
    return funnel, moves


def main():
    behavior = groups(read_csv(OUT / "behavior_trials.csv"), "case_key")
    metrics, tools = summarize_behavior(behavior)
    corrected = retrospective()
    stages = groups(corrected, "task")
    funnel, moves = summarize_stages(stages)
    archived = groups([r | {"s2": r["archive_original_s2"] or r["s2"]} for r in corrected], "task")
    archive_funnel, archive_moves = summarize_stages(archived)
    for name, rows in (("behavior_summary.csv", metrics), ("tool_distribution.csv", tools), ("funnel.csv", funnel),
                       ("stage_transitions.csv", moves), ("funnel_archive_original.csv", archive_funnel),
                       ("stage_transitions_archive_original.csv", archive_moves), ("stages_version_matched.csv", corrected)):
        write_csv(OUT / name, list(rows[0]), rows)
    print(f"Wrote {len(metrics)} behavior metrics, {len(tools)} tool shares, and {len(moves)} stage transitions")


if __name__ == "__main__":
    main()
