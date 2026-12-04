"""Join stage outcomes to the pinned 0.2.0 scores without changing any scores."""

import csv
from collections import Counter, defaultdict
import json
from pathlib import Path

import nika

nika.__path__.append("nika/src/nika")
from nika.audit.trace import parse_messages
from nika.evaluator.submissions import RootCauseSubmission

from evidence import identifier
from run_static import read_csv, write_csv
from trajectory import ROOT, SUBMISSIONS

RESULTS = Path("inputs/submissions/0.2.0")
MODEL = Path("model_run/jobs")
REVISED = Path("model_run_revised/jobs")
STAGES = ("s0", "s1", "s2", "s3", "s4")


def model_result(row):
    """Select the approved final result and preserve the earlier abstention."""
    job = identifier(row)
    original = MODEL / job / "result.json"
    revised = REVISED / job / "result.json"
    previous = json.loads(original.read_text()) if original.exists() else None
    if previous and previous["s2"] in {"yes", "no", "failure"}:
        return original, previous, "baseline"
    if revised.exists():
        return revised, json.loads(revised.read_text()), "revised"
    return None, previous, "pending"


def adjudications():
    rows = read_csv("static_s2_final.csv")
    censored = {
        identifier(row): row["reason"] for row in read_csv("s2_unknowable.csv")
    } if Path("s2_unknowable.csv").exists() else {}
    for row in rows:
        job = identifier(row)
        if job in censored:
            row.update(s2="unknowable", s2_layer="archive", s2_reason=censored[job],
                       s2_protocol="archive", s2_evidence_rows="[]", model_receipt="")
        elif row["model_queue"] == "0":
            row.update(s2=row["static_s2"], s2_layer="static", s2_reason=row["s2_source"],
                       s2_protocol="static", model_receipt="")
        else:
            path, result, protocol = model_result(row)
            if path is not None:
                row.update(s2=result["s2"], s2_evidence_rows=json.dumps(result["evidence_rows"]),
                           s2_layer="model", s2_reason=result["reason"], s2_protocol=protocol,
                           model_receipt=str(path))
            else:
                row.update(s2="pending", s2_layer="model", s2_reason="", s2_protocol="pending",
                           model_receipt="")
    return rows


def stage_row(row, extra, resource, fault):
    return row | extra | {"fault_type": fault, "resource_id": resource}


def scored_trial(path, truth, record):
    metrics = record["metrics"]
    submission_file = path / "submission.json"
    submission = json.loads(submission_file.read_text()) if submission_file.exists() else {}
    detection_value = submission.get("is_anomaly")
    if detection_value in ("True", "true", "1", 1, True, "yes", "Yes"):
        detected = "yes"
    elif detection_value in ("False", "false", "0", 0, False, "no", "No"):
        detected = "no"
    else:
        detected = "missing"
    score = metrics.get("detection_score")
    expected_score = float(detected == ("yes" if truth else "no"))
    assert score == expected_score, (path, score, detected)
    predicted_resources = set()
    predicted_types = set()
    if submission and record["score_status"] == "scored":
        raw = submission.get("root_causes")
        if raw is not None:
            pred = RootCauseSubmission.model_validate({"root_causes": raw})
            predicted_resources = {c.resource.id for c in pred.root_causes}
            predicted_types = {c.fault_type for c in pred.root_causes}
    # The 0.2.0 release scorers use exact resource IDs and exact type sets.
    if "predicted_fault_types" in record:
        assert predicted_types == set(record["predicted_fault_types"] or []), (path, predicted_types)
    for got, expected, metric in (
        (predicted_resources, {r["resource_id"] for r in truth}, "localization_recall"),
        (predicted_types, {r["fault_type"] for r in truth}, "fault_type_recall"),
    ):
        if expected:
            recall = round(len(got & expected) / len(expected), 4)
            assert recall == metrics[metric], (path, metric, recall, metrics[metric])
    return detected, "yes" if score == 1 else "no", predicted_resources, predicted_types


def stage_outcomes():
    ruled = defaultdict(list)
    for row in adjudications():
        ruled[row["submission"], row["trial"]].append(row)
    excluded = {(r["submission"], r["trial"]) for r in read_csv("provenance_conflicts.csv")}
    families = {r["fault_type"]: r["family"] for r in read_csv("witness_feasibility.csv")}
    output = []
    for sub, revision in SUBMISSIONS.items():
        path = ROOT / "trajectories/0.2.0" / sub / "trials"
        for trial in sorted(path.iterdir()):
            if (sub, trial.name) in excluded:
                continue
            record = json.loads((RESULTS / sub / "results/trials" / trial.name / "result.json").read_text())
            root = json.loads((trial / "ground_truth.json").read_text())["root_causes"]
            truth = ruled.get((sub, trial.name), [])
            assert {(c["resource_id"], c["fault_type"]) for c in root} == {
                (r["resource_id"], r["fault_type"]) for r in truth
            }
            detected, s0, locations, types = scored_trial(trial, truth, record)
            extra = {
                "submission": sub, "revision": revision, "task": record["case_key"],
                "trial": trial.name, "score_status": record["score_status"],
                "ground_truth_anomaly": int(bool(truth)), "detected_anomaly": detected, "s0": s0,
            }
            if not truth:
                output.append(stage_row({}, extra | {"family": "healthy"}, "", ""))
            for row in truth:
                resource, fault = row["resource_id"], row["fault_type"]
                output.append(stage_row(row, extra | {
                    "family": families[fault], "s1": "yes" if row["s1"] == "1" else "no",
                    "s3": "yes" if resource in locations else "no",
                    "s4": "yes" if fault in types else "no",
                    "joint_rca": int(any(
                        (c.get("resource_id") or (c.get("resource") or {}).get("id")) == resource
                        and c.get("fault_type") == fault
                        for c in _root_causes(trial)
                    )),
                }, resource, fault))
    assert len({(r["submission"], r["trial"]) for r in output}) == 1260
    assert len([r for r in output if r["fault_type"]]) == 1260
    return output


def _root_causes(trial):
    file = trial / "submission.json"
    return (json.loads(file.read_text()).get("root_causes") or []) if file.exists() else []


def earliest_failure(row):
    for stage in STAGES:
        verdict = row.get(stage, "")
        if verdict not in ("yes", "no"):
            return "unresolved"
        if verdict == "no":
            return stage
    return "all_pass"


def distribution(rows):
    first = Counter(earliest_failure(r) for r in rows if r["fault_type"])
    trial_rows = list({(r["submission"], r["trial"]): r for r in rows}.values())
    record = {
        "trials": len(trial_rows),
        "fault_resource_rows": sum(bool(r["fault_type"]) for r in rows),
        "s2_eligible_fault_rows": sum(bool(r["fault_type"]) and r.get("s2") != "unknowable" for r in rows),
        "s2_unknowable": sum(r.get("s2") == "unknowable" for r in rows),
        "healthy_trials": sum(not r["fault_type"] for r in rows),
        "healthy_false_alarms": sum(not r["fault_type"] and r["detected_anomaly"] == "yes" for r in rows),
        "healthy_no_verdict": sum(not r["fault_type"] and r["detected_anomaly"] == "missing" for r in rows),
        "fault_detection_miss_trials": sum(bool(r["fault_type"]) and r["s0"] == "no" for r in trial_rows),
        "fault_no_verdict_trials": sum(bool(r["fault_type"]) and r["detected_anomaly"] == "missing" for r in trial_rows),
    }
    for stage in STAGES:
        for status in ("yes", "no", "unclear", "failure", "pending"):
            observations = rows
            if stage == "s0":
                # S0 is trial-level, including healthy trials.
                observations = trial_rows
            record[f"{stage}_{status}"] = sum(r.get(stage) == status for r in observations)
    for stage in (*STAGES, "all_pass", "unresolved"):
        record["first_failure_" + stage] = first[stage]
    for earlier, later in zip(STAGES, STAGES[1:]):
        record[f"{later}_yes_after_{earlier}_no"] = sum(r.get(later) == "yes" and r.get(earlier) == "no" for r in rows)
    for stage in STAGES:
        denominator = {
            "s0": record["trials"], "s2": record["s2_eligible_fault_rows"],
        }.get(stage, record["fault_resource_rows"])
        record[f"{stage}_denominator"] = denominator
        record[f"{stage}_yes_fraction"] = round(record[f"{stage}_yes"] / denominator, 6) if denominator else ""
    record["first_failure_denominator"] = record["fault_resource_rows"]
    evidence = [r for r in rows if r.get("s2") == "yes"]
    record["s2_yes_later_failure_denominator"] = len(evidence)
    for name, count in (
        ("s3_no", sum(r["s3"] == "no" for r in evidence)),
        ("s4_no", sum(r["s4"] == "no" for r in evidence)),
        ("s3_or_s4_no", sum("no" in (r["s3"], r["s4"]) for r in evidence)),
    ):
        record[f"s2_yes_{name}"] = count
        record[f"s2_yes_{name}_fraction"] = round(count / len(evidence), 6) if evidence else ""
    return record


def main():
    stage = stage_outcomes()
    fields = list(dict.fromkeys(key for r in stage for key in r))
    write_csv("stages.csv", fields, stage)
    groups = defaultdict(list)
    for row in stage:
        for key in (
            ("all", "all"), ("agent", row["submission"]), ("family", row["family"]),
            ("fault_type", row["fault_type"] or "healthy"),
            ("agent_family", f'{row["submission"]}/{row["family"]}'),
        ):
            groups[key].append(row)
    funnel = [{"group": group, "key": key, **distribution(rows)}
              for (group, key), rows in sorted(groups.items())]
    write_csv("funnel.csv", list(funnel[0]), funnel)
    print(Counter(r.get("s2") for r in stage))


if __name__ == "__main__":
    main()
