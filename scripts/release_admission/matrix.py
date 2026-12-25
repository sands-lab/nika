"""Run admission checks in Docker for each release task.

Labs of every resource class run concurrently, admitted one at a time while
free memory stays above a per-class floor and load stays under a ceiling.
Each class has a fixed number of concurrent slots, and the queue interleaves
classes with heavy labs first in each round. Each worker closes only the session
it started.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from itertools import zip_longest
from pathlib import Path
from typing import IO, Any

from nika.config import BENCHMARK_VERSION, RUNTIME_DIR
from nika.net_env.net_env_pool import (
    scenario_fixed_topo_size,
)
from nika.utils.session_artifacts import write_json_atomic
from nika.workflows.benchmark.admission_receipt import (
    AdmissionReceipt,
    CaseVerdict,
    case_id,
)
from nika.workflows.benchmark.admit import resource_class_for_row
from nika.workflows.benchmark.healthy import is_healthy_case
from nika.workflows.benchmark.load_config import load_benchmark_yaml
from nika.workflows.benchmark.multi_fault import row_problems
from nika.workflows.benchmark.release import read_git_commit
from scripts.release_admission import admission
from scripts.release_admission.environment import (
    CaseResult,
    StageResult,
    identity_from_row,
)
from scripts.release_admission.live import (
    check_case,
    declared_probe,
    load_neighbor_environment,
    neighbor_stage,
)
from scripts.release_admission.provenance import (
    AdmissionProvenance,
    evidence_digest,
    provenance_current,
    record_image_ids,
)

_ROW_KEYS = (
    "scenario",
    "problem",
    "problems",
    "topo_size",
    "inject",
    "root_causes",
    "topo",
    "igp",
    "bgp_mode",
    "rpki",
    "backend",
    "device_profile",
    "traffic",
    "telemetry",
    "_release",
)


RESULTS_DIR = Path(
    os.environ.get("NIKA_ADMISSION_RESULTS_DIR")
    or RUNTIME_DIR / "release-admission-results"
)


def _release_rows(release) -> list[dict[str, Any]]:
    from nika.workflows.benchmark.release import load_release

    rows = []
    for split in ("dev", "test"):
        catalog = load_release(release, split=split)
        rows.extend({**row, "_release": catalog.version} for row in catalog.cases)
    return rows


def effective_class(row: dict[str, Any]) -> str:
    """Resource class, including a scenario's baked topo size."""
    enriched = dict(row)
    if not str(enriched.get("topo_size") or ""):
        fixed = scenario_fixed_topo_size(str(enriched.get("scenario") or ""))
        if fixed:
            enriched["topo_size"] = fixed
    return resource_class_for_row(enriched)


def _copy_row(row: dict[str, Any]) -> dict[str, Any]:
    copied = {key: row[key] for key in _ROW_KEYS if key in row and row[key] is not None}
    copied["scenario"] = str(row["scenario"])
    problems = row_problems(row)
    copied["problem"] = str(
        row.get("problem") or row.get("fault") or "+".join(problems)
    )
    if "problems" in copied and isinstance(copied["problems"], list):
        copied["problems"] = [str(item) for item in copied["problems"]]
    if "inject" in copied and isinstance(copied["inject"], dict):
        copied["inject"] = {
            key: dict(value) if isinstance(value, dict) else value
            for key, value in copied["inject"].items()
        }
    if "root_causes" in copied and isinstance(copied["root_causes"], list):
        copied["root_causes"] = [
            dict(item) if isinstance(item, dict) else item
            for item in copied["root_causes"]
        ]
    return copied


def admission_plan(release=None, cases_file=None) -> list[dict[str, Any]]:
    """Return each concrete case from the frozen release exactly once."""
    source = (
        [row for path in cases_file for row in load_benchmark_yaml(path)]
        if cases_file
        else _release_rows(release or BENCHMARK_VERSION)
    )
    rows = []
    for row in source:
        concrete = _copy_row(row)
        if row.get("schedule"):
            raise ValueError("Live admission does not support scheduled tasks")
        if case_id(concrete) != case_id(row):
            raise ValueError(
                "Live admission requires a concrete fault, multi-fault, or healthy task"
            )
        rows.append(concrete)
    seen: set[str] = set()
    plan: list[dict[str, Any]] = []
    for row in rows:
        key = identity_from_row(row).key()
        if key not in seen:
            seen.add(key)
            plan.append(row)
    return plan


def result_path(row: dict[str, Any], repeat: int = 0) -> Path:
    identity = identity_from_row(row)
    digest = hashlib.sha256(identity.key().encode()).hexdigest()[:10]
    return (
        RESULTS_DIR / f"{identity.scenario}__{identity.fault}__{digest}__r{repeat}.json"
    )


def agent_view_stages(row: dict[str, Any]) -> set[str]:
    """Agent-view stages this case records."""
    if is_healthy_case(str(row["problem"])):
        return {"agent_view"}
    return {"baseline_agent_view", "leak_scan"}


def result_current(
    row: dict[str, Any],
    repeat: int = 0,
) -> bool:
    """True when the current clean commit has complete evidence for this case."""
    path = result_path(row, repeat)
    if not path.is_file():
        return False
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        case_result = CaseResult.model_validate(record["result"])
    except (ValueError, KeyError, TypeError):
        return False
    if any(k in row for k in ("_shared", "_reverse", "_release")) and record.get(
        "plan"
    ) != plan_digest(row):
        return False
    provenance = case_result.provenance
    probe = (
        ""
        if is_healthy_case(str(row["problem"]))
        else declared_probe(str(row["problem"]))
    )
    if (agent_view_stages(row) | {"oracle"}) - {s.stage for s in case_result.stages}:
        return False
    return (
        case_result.identity.key() == identity_from_row(row).key()
        and case_result.symptom_probe == probe
        and provenance_current(provenance)
    )


# Labs keep growing after admission, so heavy classes also hold a slot for the whole case.
_CLASS_SLOTS = {"light": 8, "large": 3, "clab": 1, "k8s": 2}
_LOAD_CEILING = 2 * (os.cpu_count() or 1)
# Host-wide, so runs from several worktrees share the class slots.
_ADMISSION_LOCK = (
    Path(os.environ.get("NIKA_ADMISSION_LOCK_DIR") or "/tmp/nika-admission-locks")
    / "admission.lock"
)


def _hold_class_slot(resource_class: str) -> IO[str]:
    return admission.hold_class_slot(
        resource_class, slots=_CLASS_SLOTS, lock_path=_ADMISSION_LOCK
    )


def wait_for_slot(row: dict[str, Any]) -> None:
    """Keep a per-class memory floor and a load ceiling while other NIKA workloads run."""
    admission.wait_for_admission(
        effective_class(row),
        lock_path=_ADMISSION_LOCK,
        ceiling=_LOAD_CEILING,
        on_wait=lambda info: print(
            f"waiting memory={info['memory_gib']}GiB floor={info['floor_gib']}GiB "
            f"load={info['load']:.0f} ceiling={_LOAD_CEILING} scenario={row['scenario']}",
            flush=True,
        ),
    )


def _evidence_text(stage: StageResult | None) -> str:
    if stage is None:
        return ""
    # Shrunk evidence stores a JSON snippet inside a string, so unescape once.
    return json.dumps(stage.evidence, default=str).replace('\\"', '"')


def diagnose(case_result: CaseResult, error: str | None = None) -> str:
    """Say whether a bad result comes from the fault or from the check."""
    if error:
        text = error.lower()
        if "not found locally" in text or "build it with" in text:
            return "verify: the scenario image is not installed on this host"
        if "cpu-sensitive http server failed" in text or "exceeded 20s" in text:
            return "verify: the HTTP readiness command timed out before a status code returned"
        if "verify_lab" in text or "evaluate_scenario" in text:
            return "verify: the lab health check raised before inject"
        return f"runner: {error.splitlines()[-1][:240]}"
    by_stage = {stage.stage: stage for stage in case_result.stages}
    baseline = by_stage.get("baseline_lab")
    if baseline is not None and baseline.status == "fail":
        blob = _evidence_text(baseline)
        if '"rpki_rtr_connected": false' in blob:
            fault_ok = all(
                by_stage[name].status == "pass"
                for name in ("inject_artifact", "symptom", "final_symptom")
                if name in by_stage
            )
            if fault_ok and "inject_artifact" in by_stage:
                return (
                    "verify: verify_lab failed on rpki_rtr_connected; "
                    "the fault artifact and symptom passed"
                )
            return (
                "verify: verify_lab failed on rpki_rtr_connected; "
                "the other lab checks passed"
            )
        return "verify: verify_lab failed before inject"
    path = by_stage.get("baseline_path")
    if path is not None and path.status == "fail":
        evidence = path.evidence or {}
        probe = case_result.symptom_probe or "the path probe"
        if evidence.get("control_plane_ok") is False:
            return f"verify: {probe} was already down before inject"
        if evidence.get("ping_ok") is False:
            return f"verify: {probe} was already down before inject"
        if evidence.get("http_ok") is False:
            return f"verify: {probe} was already down before inject"
        return "verify: the healthy path probe failed before inject"
    injected = by_stage.get("inject_artifact")
    if injected is not None and injected.status == "fail":
        return "case: verify_fault did not accept the injected artifact"
    for name in ("persistence_artifact", "final_artifact"):
        stage = by_stage.get(name)
        if stage is not None and stage.status == "fail":
            return "case: the artifact was absent before cleanup"
    symptom_stages = [
        by_stage[name]
        for name in ("symptom", "persistence_symptom", "final_symptom")
        if name in by_stage
    ]
    symptom_failed = [stage for stage in symptom_stages if stage.status == "fail"]
    if symptom_failed:
        blob = " ".join(_evidence_text(stage) for stage in symptom_failed)
        passed = any(stage.status == "pass" for stage in symptom_stages)
        if '"drops_delta": 0' in blob:
            return "case: the incast probe saw no queue-drop increase on the recorded egress"
        if '"nginx_saturated": false' in blob:
            return "case: nginx CPU stayed under the saturation ratio after inject"
        if "throughput_ratio" in blob:
            return "case: the transfer comparison did not show the contention effect"
        if (
            case_result.identity.fault
            in {
                "link_packet_corruption",
                "device_forwarding_packet_corruption",
            }
            and '"ping_loss_percent": 0' in blob
            and passed
        ):
            return (
                "case: the corruption artifact stayed attached; "
                "some samples saw no ping loss"
            )
        if (
            case_result.identity.fault
            in {
                "link_packet_corruption",
                "device_forwarding_packet_corruption",
            }
            and '"ping_loss_percent": 0' in blob
        ):
            return "case: the corruption artifact stayed attached and the samples saw no ping loss"
        return "case: the symptom probe did not observe the network effect"
    view = _agent_view_diagnosis(by_stage)
    if view:
        return view
    if case_result.admission() == "pass":
        return "pass"
    neighbor = by_stage.get("neighbor_oracle")
    if neighbor and case_result.admission() == "no_evidence":
        missing = {
            check.get("reason")
            for check in neighbor.evidence.get("checks", {}).values()
            if check.get("status") != "pass"
        }
        if missing == {"pending matrix observation"}:
            # Missing required stages also count as no evidence.
            stages = [
                s.model_copy(update={"status": "pass"}) if s is neighbor else s
                for s in case_result.stages
            ]
            if case_result.model_copy(update={"stages": stages}).admission() == "pass":
                return "pending: awaiting shared neighbor observations"
    if case_result.admission() == "unsupported":
        weak = [stage for stage in case_result.stages if stage.status != "pass"]
        if weak and all(
            stage.stage == "control_path" and stage.reason == "no_control_path"
            for stage in weak
        ):
            return "verify: the behavioral stages passed and this fault has no separate control path"
        return "verify: a recorded stage has no behavioral check"
    return case_result.admission()


def _agent_view_diagnosis(by_stage: dict[str, StageResult]) -> str | None:
    """Name the first findings of a failed agent-view stage."""
    leak = by_stage.get("leak_scan")
    if leak is not None and leak.status == "fail":
        items = [
            f"{item.get('node')}:{item.get('path') or item.get('section')}"
            f" ({','.join(item.get('why') or [])})"
            for item in leak.evidence.get("flagged") or []
        ]
        return (
            f"leak: inject left {len(items)} fault-revealing artifact(s): "
            + "; ".join(items[:3])
        )[:300]
    for name in ("agent_view", "baseline_agent_view"):
        stage = by_stage.get(name)
        if stage is not None and stage.status == "fail":
            violated = stage.evidence.get("violated") or []
            count = stage.evidence.get("violated_count") or len(violated)
            return (
                f"agent-view: the healthy lab shows {count} fault-like reading(s): "
                + "; ".join(violated[:3])
            )[:300]
    return None


def _failed_result(row: dict[str, Any], message: str) -> CaseResult:
    fault = str(row.get("problem") or "")
    probe = "" if is_healthy_case(fault) else declared_probe(fault)
    status = "fail"
    if "not found locally" in message or "Build it with" in message:
        status = "unsupported"
    return CaseResult(
        identity=identity_from_row(row),
        stages=[
            StageResult(stage="admission", status=status, reason=message[:500]),
        ],
        symptom_probe=probe,
    )


def run_admission_row(row: dict[str, Any]) -> dict[str, Any]:
    """Deploy, check, and undeploy one case. The caller stores the record."""
    with _hold_class_slot(effective_class(row)):
        wait_for_slot(row)
        started = time.monotonic()
        error: str | None = None
        try:
            case_result = check_case(
                row, reverse=row.get("_reverse", ()), shared=row.get("_shared", {})
            )
        except Exception as exc:  # noqa: BLE001 - one case must not stop the matrix
            error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=8)}"
            case_result = _failed_result(row, f"{type(exc).__name__}: {exc}")
    return {
        "plan": plan_digest(row),
        "result": case_result.model_dump(mode="json"),
        "diagnosis": diagnose(case_result, None if error is None else error),
        "elapsed_sec": round(time.monotonic() - started, 1),
        # Keep the traceback tail: the first line alone hides where it failed.
        "error": None if error is None else error[-4000:],
        "resource_class": effective_class(row),
    }


def _store(row: dict[str, Any], repeat: int, record: dict[str, Any]) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = result_path(row, repeat)
    write_json_atomic(path, record)
    case_result = CaseResult.model_validate(record["result"])
    print(
        f"{case_result.identity.scenario} {case_result.identity.fault} r{repeat} "
        f"{case_result.admission()} {record['diagnosis']}",
        flush=True,
    )


def plan_digest(row):
    return evidence_digest(
        [
            sorted(identity_from_row(other).key() for other in row.get("_reverse", ())),
            row.get("_shared", {}),
            row.get("_release"),
        ]
    )


def share_neighbors(rows):
    """Route observations from selected labs with overlapping injection targets."""
    from collections import defaultdict

    from nika.problems.rca.inventory import iter_link_termination_points, parse_endpoint
    from scripts.release_admission.confusable import neighbors

    by_deployment = defaultdict(list)
    links_by_deployment = {}

    def binding(row, fault=""):
        return identity_from_row({**row, "inject": {}, "problem": fault}).key()

    def targets(row):
        params = row.get("inject") or {}
        return [
            (node, port or "")
            for node, port in (
                (
                    params.get("forwarding_device") or params.get("host_name"),
                    params.get("intf_name") or params.get("port_name"),
                ),
                (params.get("host_name_2"), params.get("port_name_2")),
            )
            if node
        ]

    def overlaps(source, other):
        left, right = targets(source), targets(other)
        for node, port in left:
            for peer, peer_port in right:
                if node == peer and (not port or not peer_port or port == peer_port):
                    return True
        if not left or not right or not any(port for _, port in left + right):
            return False
        deployment = binding(source)
        if deployment not in links_by_deployment:
            env, _ = load_neighbor_environment(source)
            links = defaultdict(set)
            for index, (_, ends) in enumerate(iter_link_termination_points(env)):
                for end in ends:
                    node, port = parse_endpoint(end)
                    links[node, port].add(index)
                    links[node, ""].add(index)
            links_by_deployment[deployment] = links
        links = links_by_deployment[deployment]
        return any(
            (port or peer_port) and links[node, port] & links[peer, peer_port]
            for node, port in left
            for peer, peer_port in right
        )

    for row in rows:
        row.pop("_reverse", None)
        if len(row_problems(row)) == 1:
            by_deployment[binding(row, row["problem"])].append(row)
    for row in rows:
        source = _copy_row(row)
        row["_shared"] = {}
        if is_healthy_case(row["problem"]) or len(row_problems(row)) > 1:
            continue
        for fault in neighbors(row["problem"]):
            matches = [
                other
                for other in by_deployment[binding(source, fault)]
                if overlaps(source, other)
            ]
            if matches:
                row["_shared"][fault] = sorted(
                    identity_from_row(match).key() for match in matches
                )
                for match in matches:
                    match.setdefault("_reverse", []).append(source)


def shard_rows(rows, count):
    """Keep each source with the labs that collect its negative controls."""
    remaining = {identity_from_row(row).key(): row for row in rows}
    groups = []
    while remaining:
        pending = [next(iter(remaining))]
        group = []
        while pending:
            row = remaining.pop(pending.pop(), None)
            if row is None:
                continue
            group.append(row)
            pending.extend(
                identity_from_row(source).key() for source in row.get("_reverse", ())
            )
            for keys in row["_shared"].values():
                pending.extend(keys)
        groups.append(group)
    shards = [[] for _ in range(count)]
    for group in sorted(groups, key=len, reverse=True):
        min(shards, key=len).extend(group)
    return shards


def resolved_result(row, repeat, selected):
    case_result = read_result(row, repeat)
    for stage in case_result.stages:
        if stage.stage != "neighbor_oracle" or not row.get("_shared"):
            continue
        checks = {
            k: StageResult.model_validate(v)
            for k, v in stage.evidence["checks"].items()
        }
        for keys in row["_shared"].values():
            for key in keys:
                target = selected[key]
                if not result_current(target, repeat):
                    continue
                other = read_result(target, repeat)
                observation = other.cross_checks.get(case_result.identity.key())
                if observation is not None:
                    observation.evidence["provenance"] = other.provenance.model_dump()
                    checks[key] = observation
        case_result.stages[case_result.stages.index(stage)] = neighbor_stage(
            checks, stage.evidence.get("skipped", {})
        )
    return case_result


def read_result(row, repeat):
    return CaseResult.model_validate(
        json.loads(result_path(row, repeat).read_text())["result"]
    )


def run_matrix(
    *,
    rows=None,
    shard_index=0,
    shard_count=1,
    static=None,
    output=None,
    jobs: int = 2,
    retry_failed: bool = False,
    scenario: str | None = None,
    fault: str | None = None,
    resource_class: str | None = None,
    force: bool = False,
    repeats: int = 1,
    allow_dirty: bool = False,
) -> bool:
    """Check missing cases, or also rerun recorded non-passing cases.

    Each case runs ``repeats`` times on a fresh lab. A case passes only when
    every repeat passes.
    """
    if not allow_dirty and read_git_commit()[1]:
        raise SystemExit(
            "the working tree has uncommitted changes; commit them or pass --allow-dirty"
        )
    pending: list[tuple[dict[str, Any], int]] = []
    selected: list[dict[str, Any]] = []
    if not 0 <= shard_index < shard_count or repeats < 1:
        raise ValueError("Invalid shard bounds or repeat count")
    for row in sorted(rows if rows is not None else admission_plan(), key=case_id):
        if scenario and row["scenario"] != scenario:
            continue
        if fault and row["problem"] != fault:
            continue
        if resource_class and effective_class(row) != resource_class:
            continue
        selected.append(_copy_row(row))
    if not selected:
        return _refuse("no candidate case matches the selection")
    share_neighbors(selected)
    selected = shard_rows(selected, shard_count)[shard_index]
    from scripts.release_admission.static_gate import run_static

    if static:
        static_report = json.loads(static.read_text())
    else:
        from nika.validation.batfish.service import stop_batfish_service

        try:
            static_report = run_static(selected, RESULTS_DIR / "static")
        finally:
            stop_batfish_service()
    if any(case_id(row) not in static_report["cases"] for row in selected):
        return _refuse("static evidence does not cover the selection")
    commit, dirty = read_git_commit()
    if not allow_dirty:
        reason = _evidence_mismatch(static_report, commit, dirty)
        if reason:
            return _refuse(reason)
    by_key = {identity_from_row(row).key(): row for row in selected}
    for row in selected:
        if force:
            # Repeats beyond this run's count would still feed the report.
            for stale in result_path(row, 0).parent.glob(
                result_path(row, 0).name.replace("__r0.json", "__r*.json")
            ):
                if int(stale.stem.rsplit("__r", 1)[1]) >= repeats:
                    stale.unlink()
        for repeat in range(repeats):
            if force or not result_current(row, repeat):
                pending.append((row, repeat))
            elif retry_failed:
                case_result = resolved_result(row, repeat, by_key)
                if case_result.admission() != "pass":
                    pending.append((row, repeat))
                    for stage in case_result.stages:
                        if stage.stage == "neighbor_oracle":
                            for key, check in stage.evidence.get("checks", {}).items():
                                if key in by_key and check["status"] != "pass":
                                    pending.append((by_key[key], repeat))
    pending = list(
        {(case_id(row), repeat): (row, repeat) for row, repeat in pending}.values()
    )
    by_class: dict[str, list[tuple[dict[str, Any], int]]] = {}
    for item in sorted(pending, key=lambda item: item[1]):
        by_class.setdefault(effective_class(item[0]), []).append(item)
    # Interleave classes so workers waiting for a heavy slot do not idle the pool.
    groups = [by_class.get(name, []) for name in ("k8s", "clab", "large", "light")]
    queue = [
        item for batch in zip_longest(*groups) for item in batch if item is not None
    ]
    _run_group(queue, jobs=max(1, jobs))
    after, dirty = read_git_commit()
    reason = (
        f"HEAD moved from {commit} to {after} during live admission checks"
        if after != commit
        else _evidence_mismatch(static_report, commit, dirty)
    )
    if reason:
        return _refuse(reason)
    images = {}
    cases = {}
    for row in selected:
        key = case_id(row)
        static_case = static_report["cases"][key]
        statuses = dict(static_case["stages"])
        reasons = dict(static_case["reasons"])
        digests = [static_case["evidence_sha256"]]
        verdict = "pass"
        for repeat in range(repeats):
            case_result = resolved_result(row, repeat, by_key)
            if row.get("_shared"):
                print(
                    f"{row['scenario']} {row['problem']} r{repeat} resolved: {diagnose(case_result)}",
                    flush=True,
                )
            digests.append(evidence_digest(case_result.model_dump()))
            if case_result.admission() != "pass" or not result_current(row, repeat):
                verdict = "fail"
            for stage in case_result.stages:
                status = stage.status
                if (
                    stage.stage == "control_path"
                    and status == "unsupported"
                    and stage.reason == "no_control_path"
                ):
                    status = "not_applicable"
                if statuses.get(stage.stage) in (None, "pass", "not_applicable"):
                    statuses[stage.stage] = status
                if stage.reason:
                    reasons[stage.stage] = stage.reason[:320]
            provenances = [case_result.provenance]
            for stage in case_result.stages:
                if stage.stage == "neighbor_oracle":
                    for check in stage.evidence.get("checks", {}).values():
                        raw = check["evidence"].get("provenance")
                        provenances.append(
                            AdmissionProvenance.model_validate(raw) if raw else None
                        )
            for provenance in provenances:
                if not provenance_current(provenance):
                    verdict = "fail"
                    reasons["provenance"] = "admission evidence is not from this commit"
                    continue
                try:
                    record_image_ids(provenance, images)
                except ValueError as exc:
                    verdict = "fail"
                    reasons["provenance"] = str(exc)[:320]
                    print(
                        f"admission: {row['scenario']} {row['problem']}: {exc}",
                        file=sys.stderr,
                    )
        case = CaseVerdict(
            verdict=verdict,
            stages=statuses,
            reasons=reasons,
            evidence_sha256=evidence_digest(digests),
        )
        if not case.passing(row):
            case.verdict = "fail"
        cases[key] = case
    receipt = AdmissionReceipt(
        version=1, git_commit=commit, git_dirty=False, images=images, cases=cases
    )
    write_receipt(output or RESULTS_DIR / "admission.json", receipt)
    return all(case.verdict == "pass" for case in cases.values())


def _refuse(reason: str) -> bool:
    """Report why no admission receipt can be written, and fail the run."""
    print(f"admission: no receipt written: {reason}", file=sys.stderr)
    return False


def _evidence_mismatch(static_report, commit, dirty) -> str | None:
    """Why static evidence and the working tree cannot back a receipt, if they cannot."""
    if not commit:
        return "the git commit could not be read"
    if dirty:
        return "the working tree has uncommitted changes"
    if static_report["git_dirty"]:
        return "the static gate ran on a dirty working tree"
    if static_report["git_commit"] != commit:
        return (
            f"static evidence is from commit {static_report['git_commit']}, "
            f"not HEAD {commit}"
        )
    return None


def write_receipt(path, receipt):
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        path, json.loads(json.dumps(receipt.model_dump(), sort_keys=True))
    )


def merge_receipts(paths, rows, output):
    merged = None
    for path in paths:
        receipt = AdmissionReceipt.model_validate_json(path.read_bytes())
        if merged is None:
            merged = receipt
            continue
        if (
            receipt.git_commit != merged.git_commit
            or merged.cases.keys() & receipt.cases.keys()
        ):
            raise ValueError("Shard commits differ or case coverage overlaps")
        for ref, digest in receipt.images.items():
            if merged.images.setdefault(ref, digest) != digest:
                raise ValueError(f"Shard image IDs differ for {ref}")
        merged.cases.update(receipt.cases)
    if (
        merged is None
        or not merged.cases
        or set(merged.cases) != {case_id(row) for row in rows}
        or read_git_commit() != (merged.git_commit, False)
    ):
        raise ValueError("Shard evidence does not cover the current candidate")
    write_receipt(output, merged)
    return all(merged.cases[case_id(row)].passing(row) for row in rows)


def _run_group(items: list[tuple[dict[str, Any], int]], *, jobs: int) -> None:
    if not items:
        return
    workers = 1 if jobs < 2 or len(items) == 1 else jobs
    if workers == 1:
        for row, repeat in items:
            _store(row, repeat, run_admission_row(row))
        return
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=workers, mp_context=context) as pool:
        futures = {
            pool.submit(run_admission_row, row): (row, repeat) for row, repeat in items
        }
        for future in as_completed(futures):
            row, repeat = futures[future]
            try:
                record = future.result()
            except Exception as exc:  # noqa: BLE001 - persist the worker failure
                record = {
                    "result": _failed_result(
                        row, f"{type(exc).__name__}: {exc}"
                    ).model_dump(mode="json"),
                    "diagnosis": f"runner: {exc}",
                    "elapsed_sec": 0,
                    "error": f"{type(exc).__name__}: {exc}",
                    "resource_class": effective_class(row),
                }
            _store(row, repeat, record)


def input_arguments(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--release")
    group.add_argument(
        "--cases-file",
        type=Path,
        action="append",
        help="Candidate split YAML (repeatable)",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run release admission checks for benchmark tasks"
    )
    input_arguments(parser)
    parser.add_argument("--output", type=Path, default=RESULTS_DIR / "admission.json")
    if sys.argv[1:2] == ["merge"]:
        parser.add_argument("receipts", type=Path, nargs="+")
        args = parser.parse_args(sys.argv[2:])
        raise SystemExit(
            0
            if merge_receipts(
                args.receipts,
                admission_plan(args.release, args.cases_file),
                args.output,
            )
            else 1
        )
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument(
        "--static", type=Path, help="Static gate result for this commit"
    )
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument(
        "--force", action="store_true", help="Rerun every selected case"
    )
    parser.add_argument("--scenario")
    parser.add_argument("--fault")
    parser.add_argument("--resource-class", choices=("light", "large", "k8s", "clab"))
    parser.add_argument(
        "--repeats", type=int, default=1, help="Fresh-lab runs per case"
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Run on uncommitted edits; such records never count for a release report",
    )
    args = parser.parse_args()
    ok = run_matrix(
        rows=admission_plan(args.release, args.cases_file),
        shard_index=args.shard_index,
        shard_count=args.shard_count,
        static=args.static,
        output=args.output,
        jobs=args.jobs,
        retry_failed=args.retry_failed,
        scenario=args.scenario,
        fault=args.fault,
        resource_class=args.resource_class,
        force=args.force,
        repeats=args.repeats,
        allow_dirty=args.allow_dirty,
    )
    raise SystemExit(0 if ok else 1)
