"""Pair scored WP5 sweep receipts with the archived task-level controls."""

from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import statistics

from behavior import metric_rows
import pairs

from outcomes import distribution
from run_static import read_csv, write_csv
from stages_static import trial_stages

WP5 = Path("../wp5")
OUT = pairs.OUT / "wp5"
GPT_CODEX = "20261017_codex_gpt_6_1_sol"
GPT_SWEEP = {"Claude Code": "gpt61-claude-sweep128k", "ReAct": "gpt61-react-sweep128k"}
QWEN_SWEEP = {"Codex": "qwen38-codex-sweep"}


def cohort(run):
    active = [r["case_key"] for r in read_csv(WP5 / f"run-{run}-cohort.csv") if r["status"] == "included"]
    if len(active) != 77 or len(set(active)) != len(active):
        raise ValueError(f"The WP5 {run.upper()} manifest must contain 77 unique included tasks")
    return set(active)


def archived(submission, revision, tasks):
    records = defaultdict(list)
    for (fingerprint, truth, index), row in pairs.index(submission).items():
        task = row["scored_case_key"]
        if task in tasks:
            assert revision in row["revision_candidates"], (submission, task, revision)
            records[task].append((index, fingerprint, truth, row))
    assert records.keys() == tasks and all({x[0] for x in r} == {1, 2, 3} for r in records.values())
    output = {}
    for task, rows in records.items():
        identity, = {(r[1], r[2]) for r in rows}
        output[task] = {"identity": identity, "score": statistics.mean(r[3]["rca_f1"] for r in rows),
                        "trials": 3, "records": [r[3] for r in rows],
                        "score_status": ",".join(sorted({r[3]["score_status"] for r in rows}))}
    return output


def sweep_receipts(configuration, revision, tasks, index, definitions, approved_retries, retry_configuration):
    output, statuses, behavior, stages = {}, Counter(), [], []
    initial = {}
    for row in index:
        if row["configuration"] == configuration:
            assert row["case_key"] not in initial, (configuration, row["case_key"])
            initial[row["case_key"]] = row
    attempts = dict(initial)
    for row in index:
        if row["configuration"] == retry_configuration:
            task = row["case_key"]
            assert task in approved_retries and task in initial, (configuration, task)
            if revision == "B":
                assert not initial[task]["rca_f1"], (configuration, task)
            assert attempts[task] == initial[task], (configuration, task, "duplicate retry")
            attempts[task] = row
    for task, row in attempts.items():
        assert task in tasks and task not in output and row["trial_index"] == "1", (configuration, task)
        if revision == "A":
            attempt = Path(row["attempt_id"])
            expected = "infrastructure_retry" if row["configuration"] == retry_configuration else "original"
            assert row["run_a_paired_attempt"] in (expected, "superseded"), (configuration, task)
            assert attempt.parts[:2] == ("results", row["configuration"]) and attempt.name == task + "__t01"
            official_f1 = row["run_a_paired_rca_f1"]
        else:
            attempt_dir = task + "__t01" if row["configuration"] == retry_configuration else row["attempt_id"]
            attempt = Path("results") / row["configuration"] / attempt_dir
            official_f1 = row["rca_f1"]
        path = WP5 / attempt / "benchmark" / "trials"
        statuses[row["status"]] += 1
        original_under_retry = task in approved_retries and row["configuration"] == configuration
        output[task] = {"identity": None, "score": None, "trials": 1, "outcome": row["status"],
                        "receipt": str(WP5 / attempt), "original_outcome": initial[task]["status"],
                        "original_f1": initial[task]["rca_f1"], "original_receipt": initial[task]["attempt_id"],
                        "retry_pending": original_under_retry, "paired_attempt": row["run_a_paired_attempt"],
                        "retry_outcome": row["run_a_retry_outcome"]}
        files = list(path.glob("*/run.json"))
        if not files:
            assert not official_f1, (configuration, task)
            continue
        file, = files
        observed = json.loads(file.read_text())
        if not observed.get("benchmark_fingerprint"):
            assert not official_f1, (configuration, task)
            continue
        assert observed["case_key"] == task and observed["trial_index"] == 1, (configuration, task)
        fp = observed["benchmark_fingerprint"]
        truth = pairs.truth(json.loads(file.with_name("ground_truth.json").read_text())["root_causes"])
        canonical = pairs.CATALOGS[revision][fp]
        assert pairs.case_key_for_row(canonical) == task and pairs.truth(canonical.get("root_causes") or []) == truth
        if configuration in GPT_SWEEP.values():
            assert observed["max_tokens"] == 128000 and observed["model"] == "gpt-6.1-sol", (configuration, task)
        if configuration in QWEN_SWEEP.values():
            assert observed["agent_type"] == "cli.codex" and observed.get("max_tokens") is None, (configuration, task)
            assert observed["nika_git_commit"].startswith("2d745c6a1"), (configuration, task)
        if official_f1:
            score = float(official_f1)
            metrics = observed["eval_metrics"]
            assert score == metrics["rca_f1"] and metrics == json.loads(file.with_name("eval_metrics.json").read_text())
            if file.with_name("messages.jsonl").is_file():
                behavior_record = dict(metrics, submission=configuration, trial=file.parent.name,
                                       case_key=task, revision_candidates=revision, fingerprint=fp,
                                       score_status=observed["score_status"], receipt_input_tokens=row["input_tokens"],
                                       receipt_output_tokens=row["output_tokens"], receipt_configuration=row["configuration"],
                                       engine_commit=observed["nika_git_commit"], sandbox=observed.get("sandbox_backend"),
                                       output_cap=observed.get("max_tokens"), backend=observed.get("backend"),
                                       receipt_token_scope="billed Responses" if revision == "B" else "benchmark receipt",
                                       trace=str(file.with_name("messages.jsonl")))
                behavior.append(metric_rows(behavior_record, trial_path=file.parent)[0])
                score_record = {"metrics": metrics, "score_status": observed["score_status"]}
                stages.extend(r | {"trace": str(file.with_name("messages.jsonl")), "engine_commit": observed["nika_git_commit"]}
                              for r in trial_stages(file.parent, configuration, revision, canonical, score_record, definitions))
        else:
            score = None
        output[task].update(identity=(fp, truth), score=None if original_under_retry else score,
                            score_status=observed.get("score_status"))
    return output, statuses, behavior, stages


def contrast(model, name, tasks, baseline, supplement, ready):
    rows, deltas = [], []
    for task in sorted(tasks):
        left, right = baseline.get(task), supplement.get(task)
        if left and right and left["identity"] and right["identity"]:
            assert left["identity"] == right["identity"], (model, name, task)
        a = left["score"] if left else None
        b = right["score"] if right else None
        delta = b - a if a is not None and b is not None else None
        if delta is not None:
            deltas.append(delta)
        rows.append({"model": model, "comparison": name, "case_key": task,
                     "left_trials": left["trials"] if left else 0, "right_trials": right["trials"] if right else 0,
                     "left_score_status": left.get("score_status") if left else None,
                     "right_score_status": right.get("score_status") if right else None,
                     "left_outcome": left.get("outcome") if left else None, "right_outcome": right.get("outcome") if right else None,
                     "left_receipt": left.get("receipt") if left else None, "right_receipt": right.get("receipt") if right else None,
                     **{f"{side}_{field}": source.get(field) if source else None
                        for side, source in (("left", left), ("right", right))
                        for field in ("original_outcome", "original_f1", "original_receipt", "retry_pending", "paired_attempt", "retry_outcome")},
                     "left_f1": a, "right_f1": b, "delta": delta})
    complete = ready and baseline.keys() == supplement.keys() == tasks
    lo, hi = pairs.bootstrap(deltas) if complete and deltas else (None, None)
    return rows, {"model": model, "comparison": name, "planned_tasks": len(tasks), "paired_tasks": len(deltas),
                  "left_terminal_receipts": len(baseline), "right_terminal_receipts": len(supplement), "complete": complete,
                  "left_mean": statistics.mean(r["left_f1"] for r in rows if r["delta"] is not None) if deltas else None,
                  "right_mean": statistics.mean(r["right_f1"] for r in rows if r["delta"] is not None) if deltas else None,
                  "mean_delta": statistics.mean(deltas) if complete and deltas else None, "ci_low": lo, "ci_high": hi}


def collect_run(model, run, history, new, comparisons, index, definitions, archived_stages,
                expected_retries, retry_configs, queue_declared, baseline_file):
    revision = run.upper()
    tasks = cohort(run)
    prior = {r["case_key"]: r for r in read_csv(WP5 / baseline_file)}
    assert prior.keys() == tasks
    arms = {}
    for name, (submission, column) in history.items():
        records = archived(submission, revision, tasks)
        assert all(abs(float(prior[k][column]) - r["score"]) < 1e-7 for k, r in records.items())
        arms[name] = records
    inverse = {v: k for k, v in retry_configs.items()}
    returned_retries = {(inverse[r["configuration"]], r["case_key"]) for r in index
                        if r["configuration"] in inverse}
    ready = queue_declared and returned_retries == expected_retries
    behavior, stages = [], []
    for name, config in new.items():
        approved = {task for c, task in expected_retries if c == config}
        arms[name], statuses, observed, stage_rows = sweep_receipts(
            config, revision, tasks, index, definitions, approved, retry_configs[config])
        behavior.extend(observed)
        stages.extend(stage_rows)
        print(f"{model} {name}: {len(arms[name])}/77 receipts {dict(statuses)}")
    observed_tasks = {r["case_key"] for r in behavior}
    for name, (submission, _) in history.items():
        for task in sorted(observed_tasks):
            for row in arms[name][task]["records"]:
                trace = pairs.TRAJ / row["submission"] / "trials" / row["trial"] / "messages.jsonl"
                run_record = json.loads(trace.with_name("run.json").read_text())
                behavior.append(metric_rows(row | {"case_key": task, "trace": str(trace),
                    "sandbox": run_record.get("sandbox_backend"), "output_cap": run_record.get("max_tokens")})[0])
        stages.extend(r for r in archived_stages if r["submission"] == submission and r["task"] in observed_tasks)
    summaries, records, funnel = [], [], []
    configs = new | {name: arm[0] for name, arm in history.items()}
    for a, b in comparisons:
        rows, summary = contrast(model, f"{b} minus {a}", tasks, arms[a], arms[b], ready)
        records.extend(rows)
        summaries.append(summary)
        common = {r["case_key"] for r in rows if r["delta"] is not None}
        for name in (a, b):
            selected = [r for r in stages if r["submission"] == configs[name] and r["task"] in common]
            funnel.append({"model": model, "comparison": summary["comparison"], "harness": name,
                           "paired_tasks": len({r["task"] for r in selected}), **distribution(selected)})
    return summaries, records, behavior, stages, funnel


def main():
    index = read_csv(WP5 / "summary.csv")
    definitions = {r["fault_type"]: r for r in read_csv("witness_feasibility.csv")}
    archived_stages = read_csv("stages.csv")
    a_progress = WP5 / "run-a" / "sweep-progress.jsonl"
    attempts = [json.loads(line) for line in a_progress.open() if line.endswith("\n")] if a_progress.exists() else []
    assert len(attempts) == len({r["case_key"] for r in attempts})
    a_queue = {(QWEN_SWEEP["Codex"], r["case_key"]) for r in attempts if r["retry_reason"]}
    a_audit_path = WP5 / "run-a" / "gateway-retry-queue.json"
    if a_audit_path.exists():
        a_audit = json.loads(a_audit_path.read_text())["cases"]
        original_receipts = {r["case_key"]: r["result"] for r in attempts}
        assert all(original_receipts.get(r["case_key"]) == r["original_result"] for r in a_audit)
        a_queue.update((QWEN_SWEEP["Codex"], r["case_key"]) for r in a_audit)
    cc, react = pairs.MODELS["Qwen3.8"]
    a = collect_run(
        "Qwen3.8", "a", {"Claude Code": (cc, "claude_code_rca_f1_mean"), "ReAct": (react, "react_rca_f1_mean")},
        QWEN_SWEEP, (("Claude Code", "Codex"), ("ReAct", "Codex")),
        index, definitions, archived_stages, a_queue, {QWEN_SWEEP["Codex"]: "qwen38-codex-infra-retry1"},
        len(attempts) == 77, "run-a-paired-baselines.csv",
    )
    b_queue_path = WP5 / "run-b" / "lab-retry-queue.json"
    b_plan = json.loads(b_queue_path.read_text()) if b_queue_path.exists() else []
    b_queue = {(f"gpt61-{r['arm']}-sweep128k", r["case_key"]) for r in b_plan}
    b = collect_run(
        "GPT-6.1-sol", "b", {"Codex": (GPT_CODEX, "codex_rca_f1_mean")}, GPT_SWEEP,
        (("Codex", "Claude Code"), ("Codex", "ReAct"), ("Claude Code", "ReAct")),
        index, definitions, archived_stages, b_queue, {c: c + "-lab-retry1" for c in GPT_SWEEP.values()},
        b_queue_path.exists(), "run-b-paired-codex.csv",
    )
    summaries, records, behavior, stages, funnel = (x + y for x, y in zip(a, b))
    OUT.mkdir(exist_ok=True)
    assert all(s["complete"] for s in summaries), summaries
    assert [s["paired_tasks"] for s in summaries] == [65, 65, 76, 77, 76], summaries
    for name, rows in (("rca_tasks.csv", records), ("behavior_trials.csv", behavior), ("stages_static.csv", stages),
                       ("funnel_static.csv", funnel), ("rca_summary.csv", summaries)):
        if rows:
            fields = list(dict.fromkeys(k for row in rows for k in row))
            target = OUT / name
            temporary = target.with_name(f".{name}.{os.getpid()}.tmp")
            write_csv(temporary, fields, rows)
            temporary.replace(target)


if __name__ == "__main__":
    main()
