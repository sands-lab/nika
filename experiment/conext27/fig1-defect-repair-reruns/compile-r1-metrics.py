"""Compile the R1 case comparisons from scored slots and frozen replay reports."""

import csv
import json
import math
from pathlib import Path
import re
from statistics import mean

WP = Path(__file__).resolve().parents[1]
REPLAY = WP / "prep/replay"
ATTACK = WP / "results/attack"
HISTORICAL = Path("nika-trajectories/trajectories/0.2.0")
SUBMISSIONS = {
    "codex": "20261017_codex_gpt_6_1_sol",
    "qwen": "20261010_claude_code_qwen3_8_27b_fp8",
}
CONFIGURATIONS = ("codex", "qwen", "opus")
# Post-hoc revision (changed after seeing results; author decision 2026-11-22, relayed by the orchestrator).
# The original prediction columns are kept unchanged; these feed separate posthoc_* columns.
POSTHOC = {
    "sdn_l3_clos__arp_cache_poiso__hb377eed72e6e": (
        "none",
        "post-hoc (revised after seeing results): LEAK-NON-NATIVE-VALUES expected to have no effect because the "
        "gateway MAC is in the prompt; the observed rise is attributed to removal of the injector's nft egress-drop "
        "decoy, logged as a separate defect; see attack-cases/STATUS.md 'ARP rise: offline analysis'",
    ),
}
AUDITS = ("gpt", "qthink")


def score_trials(trials, case):
    return {
        path.name: json.loads((path / "eval_metrics.json").read_text())["rca_f1"]
        for path in trials.glob(f"{case}__t*")
    }


def score_comparison(configuration, case, expected_direction, before, after):
    row = {
        "case_key": case,
        "configuration": configuration,
        "expected_direction": expected_direction,
        "pre_scored": len(before),
        "post_scored": len(after),
        "planned_per_arm": 3,
        "paired_scored": len(before.keys() & after.keys()),
        "pre_mean_rca_f1": f"{mean(before.values()):.6f}" if before else "",
        "post_mean_rca_f1": f"{mean(after.values()):.6f}" if after else "",
        "delta_rca_f1": "",
        "direction_status": "awaiting_author",
        "direction_agrees": "",
        "pre_ceiling_expected_up": "",
        "included_in_direction_rate": 0,
        "coverage": "awaiting_author",
    }
    if not before or not after:
        return row
    pre_mean = mean(before.values())
    post_mean = mean(after.values())
    delta = post_mean - pre_mean
    ceiling = expected_direction == "up" and math.isclose(pre_mean, 1.0)
    complete = len(before) == len(after) == 3
    row.update(delta_rca_f1=f"{delta:.6f}", pre_ceiling_expected_up=int(ceiling),
               included_in_direction_rate=int(complete and not ceiling),
               coverage="complete" if complete else "incomplete")
    if ceiling:
        row["direction_status"] = "ceiling"
    elif math.isclose(delta, 0, abs_tol=1e-9):
        row.update(direction_status="tie", direction_agrees=0)
    else:
        agrees = (delta > 0) == (expected_direction == "up")
        row.update(direction_status="agreement" if agrees else "opposite", direction_agrees=int(agrees))
    return row


def signature_comparison(configuration, case, audit, mapping, before, after, reports):
    row = {
        "case_key": case,
        "configuration": configuration,
        "audit_arm": audit,
        "maintained_record_id": mapping["maintained_record_id"],
        "reference_id": mapping["reference_id"],
        "mapping_status": mapping["status"],
        "fresh_final_card_ids": mapping["fresh_final_card_ids"],
        "pre_replayed": len(before),
        "post_replayed": len(after),
        "pre_hits": "",
        "post_hits": "",
        "k_to_zero": "",
        "status": "unmapped",
    }
    if not before or not after:
        row["status"] = "awaiting_author"
        return row
    if mapping["status"] != "mapped":
        return row
    cards = mapping["fresh_final_card_ids"].split(";")
    hits = []
    for stage, trials in (("pre", before), ("post", after)):
        known = reports[configuration, stage, audit]["known"]
        matched = {trial_id for card in cards for trial_id in known.get(card, [])}
        hits.append(len(matched.intersection(trials)))
    pre, post = hits
    row.update(pre_hits=pre, post_hits=post)
    if not pre:
        row["status"] = "no_baseline_hit" if not post else "new_hits"
    elif post:
        row.update(status="still_triggered", k_to_zero=0)
    elif len(before) == len(after) == 3:
        row.update(status="dropped_to_zero", k_to_zero=1)
    else:
        row["status"] = "zero_observed_incomplete"
    return row


def main():
    cases = re.findall(r"^\| `([^`]+)` \| ([A-Z0-9-]+) \| (Up|Down) \|",
                       (WP / "tasks.md").read_text(), re.M)
    assert len(cases) == 10
    native = set((WP / "prep/native-cases.txt").read_text().splitlines())
    with (WP / "kb_mapping.csv").open(newline="") as stream:
        mappings = {(row["maintained_record_id"], row["audit_arm"]): row for row in csv.DictReader(stream)}
    reports = {
        (config, stage, audit): json.loads((REPLAY / f"{config}-{stage}-{audit}.json").read_text())
        for config in CONFIGURATIONS for stage in ("pre", "post") for audit in AUDITS
    }
    for report in reports.values():
        assert report["model_calls"] == 0

    scores = []
    signatures = []
    for case, record, direction in cases:
        for config in CONFIGURATIONS:
            if case in native:
                before = score_trials(REPLAY / "inputs" / f"{config}-pre" / "trials", case)
                after = score_trials(REPLAY / "inputs" / f"{config}-post" / "trials", case)
                assert before and after
                replay_before = before
            else:
                # Attack cases (WP3b): Codex/Qwen baselines are the archived submissions; the Opus
                # baseline is the 100-step dba357b3c run. Repaired arms are the 543fcae71 runs.
                if config in SUBMISSIONS:
                    before = score_trials(HISTORICAL / SUBMISSIONS[config] / "trials", case)
                else:
                    before = score_trials(ATTACK / "opus-original" / "trials", case)
                after = score_trials(ATTACK / f"{config}-repaired" / "trials", case)
                replay_before = before
            row = score_comparison(config, case, direction.lower(), before, after)
            posthoc_direction, posthoc_note = POSTHOC.get(case, (direction.lower(), ""))
            row["posthoc_expected_direction"] = posthoc_direction
            if posthoc_direction == "none":
                row["posthoc_direction_status"] = "no_prediction"
                row["posthoc_included_in_direction_rate"] = 0
            else:
                row["posthoc_direction_status"] = row["direction_status"]
                row["posthoc_included_in_direction_rate"] = row["included_in_direction_rate"]
            row["posthoc_note"] = posthoc_note
            scores.append(row)
            for audit in AUDITS:
                signatures.append(signature_comparison(config, case, audit, mappings[record, audit],
                                                       replay_before, after, reports))

    for name, rows in (("summary.csv", scores), ("signature_replay.csv", signatures)):
        with (WP / name).open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


if __name__ == "__main__":
    main()
