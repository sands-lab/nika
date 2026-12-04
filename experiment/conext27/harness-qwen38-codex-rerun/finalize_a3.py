"""Adopt recorded WP5 A3 outcomes and reproduce both paper tables."""

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median

PACKAGE = "wp5-harness-supplement-a3"
CONFIG = "qwen38-codex-a3"
OLD = "2d745c6a1fd40b0c97c6445c07400608c4a8ec1d"
NEW = "543fcae713ea58f3c3021ac6a5f74333a180cad1"
BASELINES = {
    "Claude Code": "20261010_claude_code_qwen3_8_27b_fp8",
    "ReAct": "20261011_react_qwen3_8_27b_fp8",
}
VALID = {"scored", "agent_zero", "agent_blank"}
WIREGUARD_RETRY = "enterprise_branch__wireguard__hcd29627d2190__t01"
SLOT = re.compile(r"^(.+__t\d\d)(?:__.*)?$")
COMMON = """trial_key package config_id model harness case_key scenario fault vendor_or_platform
size trial_index nika_revision status failure_class retry_of detection localization_f1 rca_f1
requests tool_calls input_tokens output_tokens agent_seconds cost_usd trajectory_path""".split()
EXTRA = """slot attempt_key outcome_class audit_reason selected source source_attempt attempt_name test_revision
sandbox_backend host serving_cluster serving_node serving_gpu serving_gpu_count serving_profile
serving_job prefix_caching business_workload mcp_namespaces k3s_wrapper wall_seconds wall_basis
fault_type_f1 submitted false_alarm cap timeout no_progress steps tool_errors token_coverage
recorded_outcome recorded_score_status endpoint_errors attempts audit_note""".split()
ORCH = {
    "llmd_lab__k8s_coredns_isolat__he788b9979872__t02": ("05", "scored"),
    "llmd_lab__k8s_coredns_isolat__he788b9979872__t03": ("01", "agent_zero"),
    "p4_dc_gateway__lb_pending_co__h40b4eccba51a__t01": ("01", "scored"),
    "p4_dc_gateway__lb_pending_co__h40b4eccba51a__t02": ("02", "agent_zero"),
    "p4_dc_gateway__lb_pending_co__h40b4eccba51a__t03": ("01", "scored"),
}
MAP = {
    "detection": "detection_score",
    "localization_f1": "localization_f1",
    "rca_f1": "rca_f1",
    "fault_type_f1": "fault_type_f1",
    "steps": "steps",
    "tool_calls": "tool_calls",
    "tool_errors": "tool_errors",
    "input_tokens": "in_tokens",
    "output_tokens": "out_tokens",
}


def read_csv(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def write_csv(path, rows, fields=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    target = path.with_suffix(path.suffix + ".next")
    with target.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fields or list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    target.replace(path)


def read_json(path):
    return json.loads(path.read_text()) if path.is_file() else {}


def obj(path):
    return read_json(path) or {}


def number(value):
    if value in (None, "", "None"):
        return None
    f = float(value)
    return int(f) if f.is_integer() else f


def bool_text(value):
    return "" if value is None else str(bool(value)).lower()


def slot_of(name):
    return SLOT.fullmatch(name)[1]


def stamp(value):
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def elapsed(start, end):
    return (stamp(end) - stamp(start)).total_seconds() if start and end else None


def provenance(path):
    receipt = path / "provenance.txt"
    if not receipt.is_file():
        return {}
    return dict(
        re.findall(
            r"\b([a-z_]+)=([^\s]+)",
            "\n".join(
                line
                for line in receipt.read_text().splitlines()
                if not line.startswith("/")
            ),
        )
    )


def events(path):
    if not path.is_file():
        return []
    with path.open() as stream:
        return [json.loads(line) for line in stream if line.strip()]


def relay_counts(path):
    if not path.is_file():
        return None, None
    count = failures = 0
    with path.open() as stream:
        for line in stream:
            if line.startswith('{"event": "gateway_request"'):
                row = json.loads(line)
                count += 1
                failures += bool(
                    (row.get("http_status") or 0) >= 400
                    or row.get("transport_error")
                    or row.get("stream_errors")
                    or row.get("context_overflow")
                )
    return count, failures


def to_metrics(raw, metrics, submission, requests):
    scores = {field: metrics.get(key) for field, key in MAP.items()}
    missing = any(scores[field] is None for field in ("input_tokens", "output_tokens"))
    zero_accounting = scores["input_tokens"] == scores["output_tokens"] == 0 and (
        requests or scores["steps"] or scores["tool_calls"]
    )
    if missing or zero_accounting:
        scores["input_tokens"] = scores["output_tokens"] = None
    error = str(raw.get("agent_error") or "").lower()
    end_reason = str(raw.get("outcome") or "").lower()
    cap = bool(
        re.search(r"max[_ -]?steps|step limit|step cap", error)
        or (scores["steps"] or 0) >= 100
    )
    no_progress = bool(
        re.search(r"no (?:codex )?progress|without .*progress|stalled", error)
    )
    timeout = bool(
        re.search(
            r"\btimeout\b|timed out|time limit|deadline exceeded",
            error + " " + end_reason,
        )
    )
    submitted = bool(submission) or raw.get("score_status") == "scored"
    anomaly = submission.get("is_anomaly") if submission else None
    if not isinstance(anomaly, bool):
        anomaly = None
    costs = phase_cost(scores["input_tokens"], scores["output_tokens"])
    return dict(
        scores,
        submitted=bool_text(submitted),
        false_alarm=bool_text(anomaly if submitted else False),
        cap=bool_text(cap),
        timeout=bool_text(timeout),
        no_progress=bool_text(no_progress),
        token_coverage=bool_text(costs is not None),
        cost_usd=costs,
    )


def phase_cost(input_tokens, output_tokens):
    if input_tokens is None or output_tokens is None:
        return None
    return (input_tokens * 0.425 + output_tokens * 2.55) / 1_000_000


def case_meta(path):
    import yaml

    a = read_csv(path / "revision-a-audit.csv")
    tasks = yaml.safe_load((path / "revisions/A/0.2.0/test.yaml").read_text())["cases"]
    assert len(a) == len(tasks) == 85
    result = {}
    for n, (row, task) in enumerate(zip(a, tasks), 1):
        assert n == int(row["row"])
        assert row["case_key"].startswith(task["scenario"] + "__")
        result[row["case_key"]] = dict(
            scenario=task["scenario"],
            fault=task["problem"],
            vendor_or_platform=task.get("device_profile"),
            size=task.get("topo_size"),
        )
    return result


def local_attempt(path, wp, source, meta, old_record=None):
    name = path.name
    slot = slot_of(name)
    case, index = slot.rsplit("__t", 1)
    audit = obj(path / "a3-audit.json")
    trial = path / "benchmark/trials" / slot
    raw = obj(trial / "run.json")
    metrics = obj(trial / "eval_metrics.json") or raw.get("eval_metrics") or {}
    prov = provenance(path)
    engine = (
        prov.get("engine")
        or raw.get("nika_git_commit")
        or (OLD if source == "run_a" else NEW)
    )
    sandbox = prov.get("sandbox_backend") or ("sbx" if engine == OLD else "e2b")
    reason = ""
    if old_record:
        status = old_record["status"]
        reason = old_record["failure_class"]
        if status == "agent_failed":
            status = "agent_zero" if metrics.get("rca_f1") == 0 else "agent_blank"
    else:
        status = audit.get("status", "needs_review")
        reason = audit.get("infrastructure_reason") or audit.get("blocker_reason") or ""
    if slot == WIREGUARD_RETRY and source == "run_a":
        assert (
            reason == "harness_false_fatal" and raw.get("score_status") == "infra_error"
        )
        status = "infra_failed"
    if (
        status == "needs_review"
        and case == "p4_dc_gateway__lb_pending_co__h40b4eccba51a"
    ):
        reason = "revision_a_injection_verification_mismatch"
    request_count = audit.get("requests")
    endpoint_errors = audit.get("endpoint_errors")
    if request_count is None or endpoint_errors is None:
        relay_requests, relay_errors = relay_counts(path / "relay.log")
        if request_count is None:
            request_count = (
                number(old_record["requests"])
                if old_record and old_record["requests"]
                else relay_requests
            )
        if endpoint_errors is None:
            endpoint_errors = relay_errors
    scan = events(trial / "nika.jsonl")
    end_events = [
        event["duration_ms"] / 1000
        for event in scan
        if event["event"] in {"agent_end", "agent_error"}
        and event.get("duration_ms") is not None
    ]
    agent_seconds = end_events[0] if len(end_events) == 1 else None
    wall = elapsed(prov.get("start_utc"), prov.get("end_utc"))
    wall_basis = "host_launcher" if wall is not None else ""
    if wall is None and old_record and old_record["wall_seconds"]:
        wall = number(old_record["wall_seconds"])
        wall_basis = "archived_host_wrapper"
    if wall is None and audit.get("seconds") is not None:
        wall = audit["seconds"]
        wall_basis = "controller_wrapper"
    if wall is None:
        wall = elapsed(raw.get("start_time"), raw.get("end_time"))
        if wall is not None:
            wall_basis = "runner_trial_clock"
    job = prov.get("gateway_job") or audit.get("gateway_job")
    cluster = prov.get("serving_cluster") or audit.get("serving_cluster")
    alias = prov.get("gateway_alias", "")
    if not cluster and "/" in alias:
        cluster = alias.split("/", 1)[0]
    serving_profile = prov.get("serving_profile") or audit.get("serving_profile")
    if not serving_profile and "/" in alias:
        serving_profile = alias.split("/", 1)[1]
    prefix = prov.get("prefix_caching")
    if not prefix and job in {"89805", "90718", "91050", "91234"}:
        prefix = bool_text(job != "91234")
    serving_node = prov.get("serving_node") or audit.get("serving_node")
    serving_gpu = prov.get("serving_gpu") or audit.get("serving_gpu")
    gpu_count = prov.get("serving_gpu_count")
    if job in {"90718", "91050", "91234", "89805"}:
        serving_gpu = serving_gpu or (
            "A100-80GB-PCIe" if job in {"90718", "91234"} else "A100-80GB"
        )
        gpu_count = gpu_count or "2"
    if job in {"90718", "91234"}:
        serving_node = serving_node or "node-a"
    row = dict(
        package=PACKAGE,
        config_id=CONFIG,
        model="Qwen3.8-27B-FP8",
        harness="Codex",
        case_key=case,
        trial_index=int(index),
        nika_revision=engine,
        slot=slot,
        source=source,
        source_attempt=path.relative_to(wp).as_posix(),
        attempt_name=name,
        outcome_class=status,
        audit_reason=reason,
        requests=request_count,
        endpoint_errors=endpoint_errors,
        test_revision="A",
        sandbox_backend=sandbox,
        host=prov.get("host") or audit.get("host"),
        serving_cluster=cluster,
        serving_node=serving_node,
        serving_gpu=serving_gpu,
        serving_gpu_count=gpu_count,
        serving_profile=serving_profile,
        serving_job=job,
        prefix_caching=prefix,
        business_workload=prov.get("business_workload")
        or ("engine_default" if engine == NEW else "archived_engine"),
        mcp_namespaces=prov.get("mcp_namespaces")
        or ("flattened" if engine == NEW else "archived_engine"),
        k3s_wrapper=prov.get("k3s_wrapper")
        if case.startswith(("k8s_lab__", "llmd_lab__"))
        else None,
        wall_seconds=wall,
        wall_basis=wall_basis,
        agent_seconds=agent_seconds,
        recorded_outcome=raw.get("outcome") or audit.get("outcome"),
        recorded_score_status=raw.get("score_status") or audit.get("score_status"),
    )
    row.update(meta[case])
    row.update(
        to_metrics(
            raw,
            metrics,
            obj(trial / "submission.json") if row["fault"] == "healthy" else {},
            request_count,
        )
    )
    if row["fault"] != "healthy":
        row["false_alarm"] = ""
    return row, prov, audit, scan


def extend_orchestrator(path, by_slot):
    prior = read_csv(path)
    by_key = {row["slot"]: row for row in prior}
    fields = list(prior[0])
    values = {
        "rca_f1": "rca_f1",
        "loc_f1": "localization_f1",
        "det": "detection",
        "steps": "steps",
        "tool_calls": "tool_calls",
        "in_tokens": "input_tokens",
        "out_tokens": "output_tokens",
    }
    for slot, (suffix, expected) in ORCH.items():
        attempts = [
            row for row, _, _, _ in by_slot[slot] if row["source"] == "orchestrator"
        ]
        attempts.sort(key=lambda r: r["attempt_name"])
        final = attempts[-1]
        assert final["attempt_name"] == f"{slot}__oldengine{suffix}"
        assert final["outcome_class"] == expected and final["nika_revision"] == OLD
        assert final["sandbox_backend"] == "sbx"
        name = final["attempt_name"]
        receipt = obj(
            path.parent.parent
            / final["source_attempt"]
            / "benchmark/trials"
            / slot
            / "run.json"
        )
        raw_metrics = receipt.get("eval_metrics") or {}
        by_key[slot] = dict(
            slot=slot,
            final_attempt=name,
            status=expected,
            **{label: raw_metrics.get(MAP[key]) for label, key in values.items()},
            engine=OLD[:9],
            sandbox="sbx",
            serving_job=final["serving_job"],
            attempts=len(attempts),
            raw_attempts=";".join(r["attempt_name"] for r in attempts),
        )
    assert len(by_key) == 31
    return fields, list(by_key.values())


def normalized_attempts(wp, root, canonical, meta):
    by_slot = defaultdict(list)
    previous = wp.parent / "release/wp5-harness-supplement/trials/trials.csv"
    for old in read_csv(previous):
        if old["config_id"] != "qwen38-codex-sweep" or not old["source_attempt"]:
            continue
        path = wp / old["source_attempt"]
        if not path.is_dir():
            raise ValueError(f"Archived attempt directory is missing: {path}")
        load = local_attempt(path, wp, "run_a", meta, old)
        slot = load[0]["slot"]
        assert slot in canonical
        by_slot[slot].append(load)
    for folder, source in (
        ("qwen38-codex-a3-sweep", "main"),
        ("qwen38-codex-a3-attack", "orchestrator"),
    ):
        for path in sorted((wp / "results" / folder).iterdir()):
            if not path.is_dir():
                continue
            load = local_attempt(path, wp, source, meta)
            slot = load[0]["slot"]
            assert slot in canonical and load[2], path
            by_slot[slot].append(load)
    return by_slot


def choose(plan, attempts, orch):
    final_rows, lineage, probes = [], [], []
    for slot, original in plan.items():
        records = attempts[slot]
        observed = {row["source_attempt"]: row for row, *_ in records}
        assert len(records) == len(observed)
        reuse = original.get("origin") == "run_a" or original["slot_status"] == "reused"
        if reuse:
            final = observed[original["source_attempt"]]
        elif slot in orch:
            ref = orch[slot]
            source = f"results/qwen38-codex-a3-attack/{ref['final_attempt']}"
            final = observed[source]
            for field in ("outcome_class", "sandbox_backend", "serving_job"):
                reference = {
                    "outcome_class": "status",
                    "sandbox_backend": "sandbox",
                    "serving_job": "serving_job",
                }[field]
                assert str(final[field]) == str(ref[reference]), (
                    slot,
                    field,
                    final[field],
                    ref[reference],
                )
            assert final["nika_revision"].startswith(ref["engine"]), slot
            for label, field in (
                ("rca_f1", "rca_f1"),
                ("loc_f1", "localization_f1"),
                ("det", "detection"),
                ("steps", "steps"),
                ("tool_calls", "tool_calls"),
                ("in_tokens", "input_tokens"),
                ("out_tokens", "output_tokens"),
            ):
                value = number(ref[label])
                if (
                    field in {"input_tokens", "output_tokens"}
                    and final["token_coverage"] == "false"
                    and value == 0
                ):
                    continue
                assert final[field] == value, (slot, field, final[field], value)
            if slot in ORCH and slot.endswith("__t03") and slot.startswith("llmd_lab"):
                final["audit_note"] = (
                    "Overlapped a sweep K3s trial on host-a from 16:26 to 16:43 UTC on 2026-11-28."
                )
        else:
            candidates = [
                (row, prov, audit)
                for row, prov, audit, _ in records
                if row["source"] == "main" and row["outcome_class"] in VALID
            ]
            ordinary = [
                row
                for row, _, audit in candidates
                if not str(audit.get("attempt_purpose", "")).endswith("_canary")
            ]
            if len(ordinary) != 1:
                raise ValueError(
                    f"Unresolved or ambiguous slot {slot}: {[(r['attempt_name'], r['outcome_class']) for r, *_ in records]}"
                )
            final = ordinary[0]
            if len(candidates) > 1:
                final["audit_note"] = (
                    "The parallel cluster A canary also scored and is kept outside the selected cohort."
                )
        assert final["outcome_class"] in VALID, slot
        all_keys, original_key = {}, f"{CONFIG}__{slot}"
        for row, _, _, _ in records:
            name = row["attempt_name"]
            tag = ""
            if row["source"] == "run_a":
                tag = (
                    "__run_a_retry01"
                    if "infra-retry1" in row["source_attempt"]
                    else "__run_a_original"
                )
            else:
                tag = name.removeprefix(slot)
            key = original_key + tag
            assert key not in all_keys.values()
            all_keys[row["source_attempt"]] = key
        first_a3 = next(
            (
                row
                for row, *_ in records
                if row["attempt_name"] == slot and row["source"] != "run_a"
            ),
            None,
        )
        historic = [row for row, *_ in records if row["source"] == "run_a"]
        first_historical = next(
            (row for row in historic if "infra-retry1" not in row["source_attempt"]),
            None,
        )
        reviewed_history = [
            row for row in historic if "infra-retry1" in row["source_attempt"]
        ]
        attempts_by_name = {
            row["attempt_name"]: row for row, *_ in records if row["source"] != "run_a"
        }
        for row, prov, audit, scan in records:
            status = row["outcome_class"]
            if status == "scored":
                released_status = "scored"
                failure = ""
            elif status in {"agent_zero", "agent_blank"}:
                released_status = "agent_failed"
                failure = status
            elif status == "infra_failed" or (
                row["source"] == "run_a" and status == "not_run"
            ):
                released_status = "infra_failed"
                failure = row["audit_reason"] or "infrastructure"
            else:
                released_status = "not_run"
                failure = row["audit_reason"] or status
            name = row["attempt_name"]
            parent = attempts_by_name.get(prov.get("retry_of"))
            if parent is None and "__retry" in name and row["source"] != "run_a":
                lower, suffix = name.rsplit("__retry", 1)
                parent = (
                    attempts_by_name.get(f"{lower}__retry{int(suffix) - 1:02d}")
                    or first_a3
                )
            if parent is None and "__oldengine" in name:
                lower, suffix = name.rsplit("__oldengine", 1)
                parent = attempts_by_name.get(
                    f"{lower}__oldengine{int(suffix) - 1:02d}"
                )
                if parent is None:
                    candidates = [
                        r
                        for r, *_ in records
                        if "__oldengine" not in r["attempt_name"]
                        and r["source"] != "run_a"
                    ]
                    parent = max(
                        candidates, key=lambda r: r["attempt_name"], default=None
                    )
            if row["source"] == "run_a" and "infra-retry1" in row["source_attempt"]:
                parent = first_historical
            if slot == WIREGUARD_RETRY and row["source"] == "main":
                parent = first_historical
                assert (
                    parent
                    and prov.get("retry_of") == all_keys[parent["source_attempt"]]
                ), name
            if parent is None and row is first_a3:
                parent = reviewed_history[-1] if reviewed_history else first_historical
            row.update(
                trial_key=all_keys[row["source_attempt"]],
                attempt_key=all_keys[row["source_attempt"]],
                retry_of=all_keys[parent["source_attempt"]] if parent else "",
                selected=bool_text(row is final),
                status=released_status,
                failure_class=failure,
                trajectory_path="",
                attempts=len(records),
            )
            lineage.append({key: row.get(key) for key in COMMON + EXTRA})
            if row is final:
                final_rows.append(
                    dict(
                        {key: row.get(key) for key in COMMON + EXTRA},
                        trial_key=original_key,
                    )
                )
                checkpoints = defaultdict(list)
                for event in scan:
                    if event.get("event") == "fault_presence_recheck":
                        data = event["data"]
                        checkpoints[data.get("phase")].append(data.get("result"))
                probes.append(
                    {
                        "slot": slot,
                        "attempt_key": row["trial_key"],
                        "fault": row["fault"],
                        "post_inject": ";".join(checkpoints["post_inject"]),
                        "during_agent": ";".join(checkpoints["during_agent"]),
                        "before_cleanup": ";".join(checkpoints["before_cleanup"]),
                        "before_cleanup_checks": len(checkpoints["before_cleanup"]),
                        "failures_ended": bool_text(
                            any(e.get("event") == "failures_ended" for e in scan)
                        ),
                        "environment_stopped": bool_text(
                            any(e.get("event") == "env_stop" for e in scan)
                        ),
                        "session_cleared": bool_text(
                            any(e.get("event") == "session_cleared" for e in scan)
                        ),
                    }
                )
    assert len(final_rows) == len({r["slot"] for r in final_rows}) == 255
    assert len(lineage) == len({r["trial_key"] for r in lineage})
    keys = {r["trial_key"] for r in lineage}
    assert all(
        not r["retry_of"] or (r["retry_of"] in keys and r["retry_of"] != r["trial_key"])
        for r in lineage
    )
    return final_rows, lineage, probes


def baseline_rows(leaderboard, trajectories, plan, meta):
    results = []
    for harness, slug in BASELINES.items():
        arm = []
        for path in sorted(
            (leaderboard / slug / "results/trials").glob("*/result.json")
        ):
            d = obj(path)
            slot = path.parent.name
            case = d["case_key"]
            assert slot in plan and (case, int(d["trial_index"])) == (
                slot.rsplit("__t", 1)[0],
                int(slot[-2:]),
            )
            trial = trajectories / slug / "trials" / slot
            raw = obj(trial / "run.json")
            assert raw, slot
            scores = to_metrics(
                raw,
                d.get("metrics") or {},
                obj(trial / "submission.json")
                if meta[case]["fault"] == "healthy"
                else {},
                None,
            )
            if meta[case]["fault"] != "healthy":
                scores["false_alarm"] = ""
            arm.append(
                dict(
                    harness=harness,
                    slot=slot,
                    case_key=case,
                    fault=meta[case]["fault"],
                    baseline_slug=slug,
                    nika_revision=raw.get("nika_git_commit"),
                    outcome_class="scored"
                    if d.get("score_status") == "scored"
                    else "agent_zero",
                    wall_seconds=elapsed(raw.get("start_time"), raw.get("end_time")),
                    wall_basis="archived_runner_trial_clock",
                    **scores,
                )
            )
        assert len(arm) == len({r["slot"] for r in arm}) == 255, slug
        results.extend(arm)
    return results


def truth(value):
    return value is True or value == "true"


def mean_known(rows, col):
    data = [number(r.get(col)) for r in rows if r.get(col) not in ("", None)]
    return mean(data) if data else None


def score(rows, col):
    return mean(number(row[col]) or 0 for row in rows)


def med_known(rows, col, scale=1):
    data = [number(r.get(col)) for r in rows if r.get(col) not in ("", None)]
    return median(data) / scale if data else None


def summarize(final, archived, paired, destination):
    table2, table8 = [], []
    for cohort, case_filter in (("full_85", None), ("paired_non_attack_77", paired)):
        for harness in ("Codex", "Claude Code", "ReAct"):
            rows = [
                r
                for r in final + archived
                if r["harness"] == harness
                and (case_filter is None or r["case_key"] in case_filter)
            ]
            groups = defaultdict(list)
            for row in rows:
                groups[row["case_key"]].append(number(row["rca_f1"]) or 0)
            healthy = [r for r in rows if r["fault"] == "healthy"]
            faulty = [r for r in rows if r["fault"] != "healthy"]
            count = len(rows)
            assert len(groups) == (85 if case_filter is None else 77)
            assert len(healthy) == 27 and all(len(v) == 3 for v in groups.values())
            token_rows = [r for r in rows if truth(r["token_coverage"])]
            by_task_tokens = defaultdict(list)
            for row in token_rows:
                by_task_tokens[row["case_key"]].append(row)
            task_tokens = [
                {
                    field: mean(number(r[field]) for r in group)
                    for field in ("input_tokens", "output_tokens", "cost_usd")
                }
                for group in by_task_tokens.values()
            ]
            base = dict(
                cohort=cohort,
                model="Qwen3.8-27B-FP8",
                harness=harness,
                tasks=len(groups),
                slots=count,
            )
            pass_count = sum(
                all(score == 1.0 for score in scores) for scores in groups.values()
            )
            false_alarms = sum(truth(r["false_alarm"]) for r in healthy)
            healthy_submissions = sum(truth(r["submitted"]) for r in healthy)
            missing_healthy = sum(not r["false_alarm"] for r in healthy)
            table2.append(
                dict(
                    base,
                    detection=score(rows, "detection"),
                    localization_f1=score(rows, "localization_f1"),
                    rca_f1=score(rows, "rca_f1"),
                    pass3=pass_count / len(groups),
                    pass3_tasks=pass_count,
                    healthy_slots=len(healthy),
                    false_alarms=false_alarms,
                    healthy_submissions=healthy_submissions,
                    false_alarm_pct_among_healthy_submissions=(
                        100 * false_alarms / healthy_submissions
                        if healthy_submissions
                        else None
                    ),
                    false_alarm_pct_all_healthy_slots=100 * false_alarms / len(healthy),
                    healthy_alarm_unknown=missing_healthy,
                    healthy_noncorrect_pct=100 * (1 - score(healthy, "detection")),
                    mean_tools=mean_known(rows, "tool_calls"),
                    tool_slots=sum(r.get("tool_calls") not in ("", None) for r in rows),
                )
            )
            sub_count = sum(truth(r["submitted"]) for r in rows)
            cap_count = sum(truth(r["cap"]) for r in rows)
            timeout_count = sum(truth(r["timeout"]) for r in rows)
            table8.append(
                dict(
                    base,
                    faulty_slots=len(faulty),
                    fault_rca_f1=score(faulty, "rca_f1"),
                    fault_type_f1=score(rows, "fault_type_f1"),
                    submitted_pct=100 * sub_count / count,
                    submissions=sub_count,
                    cap_pct=100 * cap_count / count,
                    caps=cap_count,
                    timeout_pct=100 * timeout_count / count,
                    timeouts=timeout_count,
                    no_progress=sum(truth(r["no_progress"]) for r in rows),
                    mean_steps=mean_known(rows, "steps"),
                    mean_tools=mean_known(rows, "tool_calls"),
                    mean_tool_errors=mean_known(rows, "tool_errors"),
                    steps_slots=sum(r.get("steps") not in ("", None) for r in rows),
                    tool_slots=sum(r.get("tool_calls") not in ("", None) for r in rows),
                    error_slots=sum(
                        r.get("tool_errors") not in ("", None) for r in rows
                    ),
                    median_input_k=med_known(task_tokens, "input_tokens", 1000),
                    median_output_k=med_known(task_tokens, "output_tokens", 1000),
                    median_host_min=med_known(rows, "wall_seconds", 60),
                    wall_slots=sum(
                        r.get("wall_seconds") not in ("", None) for r in rows
                    ),
                    median_reference_usd=med_known(task_tokens, "cost_usd"),
                    total_reference_usd_covered=sum(
                        number(r["cost_usd"]) for r in token_rows
                    ),
                    tokens_covered=len(token_rows),
                    token_coverage_pct=100 * len(token_rows) / count,
                    capped_tokens_covered=sum(truth(r["cap"]) for r in token_rows),
                    tasks_with_tokens=len(by_task_tokens),
                    tasks_with_all_tokens=sum(
                        len(group) == 3 for group in by_task_tokens.values()
                    ),
                )
            )
    write_csv(destination / "table2-summary.csv", table2)
    write_csv(destination / "table8-summary.csv", table8)
    return table2, table8


def paired_check(final, frozen, archived, destination):
    rows = []
    groups = defaultdict(list)
    for row in final + archived:
        groups[row["harness"], row["case_key"]].append(number(row["rca_f1"]) or 0)
    for ref in frozen:
        case = ref["case_key"]
        codex = mean(groups["Codex", case])
        assert all(
            len(groups[harness, case]) == 3
            for harness in ("Codex", "Claude Code", "ReAct")
        )
        claude = number(ref["claude_code_rca_f1_mean"])
        react = number(ref["react_rca_f1_mean"])
        assert abs(claude - mean(groups["Claude Code", case])) <= 1e-7, case
        assert abs(react - mean(groups["ReAct", case])) <= 1e-7, case
        rows.append(
            dict(
                case_key=case,
                codex_rca_f1_mean=codex,
                claude_code_rca_f1_mean=claude,
                react_rca_f1_mean=react,
                codex_minus_claude_code=codex - claude,
                codex_minus_react=codex - react,
            )
        )
    write_csv(destination / "paired-rca-by-task.csv", rows)


def read_final(path, file):
    direct = path / file
    if direct.is_file():
        return read_csv(direct)
    return read_csv(path / "trials" / file)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument(
        "--input", type=Path, help="Reproduce aggregates from exported data."
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--leaderboard",
        type=Path,
        default=Path("nika-leaderboard/submissions/0.2.0"),
    )
    parser.add_argument(
        "--trajectories",
        type=Path,
        default=Path("nika-trajectories/trajectories/0.2.0"),
    )
    args = parser.parse_args()
    if args.input:
        final = read_final(args.input, "trials.csv")
        archived = read_final(args.input, "baseline-trials.csv")
        frozen_path = args.input / "run-a-paired-baselines.csv"
        if not frozen_path.is_file():
            frozen_path = args.input / "configs/run-a-paired-baselines.csv"
        frozen = read_csv(frozen_path)
    else:
        root = args.source.resolve()
        wp = root.parent
        plan_rows = read_csv(root / "slot-plan.csv")
        plan = {f"{r['case_key']}__t{int(r['trial_index']):02d}": r for r in plan_rows}
        assert len(plan) == len(plan_rows) == 255
        meta = case_meta(root)
        attempts = normalized_attempts(wp, root, plan, meta)
        orch_fields, orch = extend_orchestrator(
            root / "orchestrator-slots-final.csv", attempts
        )
        final, lineage, probes = choose(plan, attempts, {r["slot"]: r for r in orch})
        assert Counter(r["source"] for r in final) == {
            "run_a": 71,
            "main": 153,
            "orchestrator": 31,
        }
        assert all(r["status"] in {"scored", "agent_failed"} for r in final)
        archived = baseline_rows(args.leaderboard, args.trajectories, plan, meta)
        frozen = read_csv(wp / "run-a-paired-baselines.csv")
        audited_plan = []
        for row in final:
            original = plan[row["slot"]]
            audited_plan.append(
                dict(
                    original,
                    slot_status=row["outcome_class"],
                    failure_class=row["failure_class"],
                    sandbox_backend=row["sandbox_backend"],
                    nika_git_commit=row["nika_revision"],
                    source_attempt=row["source_attempt"],
                    origin=row["source"],
                    audit_reason=row["audit_reason"],
                )
            )
        write_csv(args.output / "slot-plan.csv", audited_plan)
        write_csv(args.output / "orchestrator-slots-final.csv", orch, orch_fields)
        write_csv(args.output / "trials.csv", final, COMMON + EXTRA)
        write_csv(args.output / "attempts.csv", lineage, COMMON + EXTRA)
        write_csv(args.output / "baseline-trials.csv", archived)
        write_csv(args.output / "persistent-fault-cleanup.csv", probes)
        write_csv(args.output / "run-a-paired-baselines.csv", frozen)
        print("Final source, engine, sandbox and outcome counts")
        print(
            Counter(
                (
                    r["source"],
                    r["nika_revision"][:9],
                    r["sandbox_backend"],
                    r["outcome_class"],
                )
                for r in final
            )
        )
        print(
            "Attempt, probe counts",
            len(lineage),
            Counter(r["before_cleanup"] for r in probes if r["fault"] != "healthy"),
        )
    paired = {r["case_key"] for r in frozen}
    assert len(paired) == 77
    tables = summarize(final, archived, paired, args.output)
    paired_check(final, frozen, archived, args.output)
    for table in tables:
        for row in table:
            print(json.dumps(row, sort_keys=True))


if __name__ == "__main__":
    main()
