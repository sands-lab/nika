"""Live admission checks for one task.

Benchmark runs do not call this module. It deploys a lab and measures, on the
same lab:

1. the healthy lab and a same-metric healthy reading of the symptom signal;
2. a negative control: the symptom predicate evaluated on the healthy lab;
3. the injected artifact and the symptom after inject, with a control path;
4. the artifact and the symptom again at ``PERSISTENCE_WAIT_SEC`` and at
   ``PERSISTENCE_WAIT_SEC + FINAL_WAIT_SEC`` anchored to fault injection.

It also runs the stages in ``scripts.release_admission.agent_view`` and
``scripts.release_admission.leak_scan``: what an agent's default tools show on
the healthy lab, and a scan of the state inject added for artifacts that name
NIKA or the fault.

It closes only the session it started.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika.execution.presence import recheck_artifact_with_retry
from nika.failures.registry import get_failure_class
from nika.incident import is_healthy_case, nested_inject_map, row_failures
from nika.net_env.verify import (
    LabVerifyTimeoutError,
    verify_lab_with_retry,
)
from nika.runtime.shared.execution import collect_exec_failures
from nika.validation.symptom.contracts import get_symptom_contract
from nika.validation.symptom.custom import evaluate_custom_baseline
from nika.validation.symptom.evaluate import evaluate_symptom
from nika.validation.symptom.probe import (
    resolve_probe_path,
    run_probe_snapshot,
)
from scripts.release_admission.control_path import _control_stage, _note_sibling_control
from scripts.release_admission.environment import (
    CaseResult,
    StageResult,
    admission_status,
    classify_observation,
    identity_from_row,
)
from scripts.release_admission.oracle_checks import (
    _multi_sham_oracle_stage,
    _oracle_stage,
    _sham_oracle_stage,
    cross_observation,
    fallback_check,
    neighbor_rows,
    neighbor_stage,
)
from scripts.release_admission.provenance import (
    capture_provenance,
    case_helper_images,
    record_helper_images,
)
from scripts.release_admission.static_gate import stop_batfish_container

# The persistence read comes after the OSPF dead interval (40 s) and BGP hold
# timers used in the labs, so a fault that only perturbs a protocol briefly does
# not persist. The final read comes one more window later.
PERSISTENCE_WAIT_SEC = 60.0
FINAL_WAIT_SEC = 60.0
# Stages whose pass means "the symptom is present". A probe command that timed
# out or raised there reads as a broken path, so it fails the stage instead.
_SYMPTOM_STAGES = frozenset({"symptom", "persistence_symptom", "final_symptom"})


def declared_probe(fault: str) -> str:
    """Return the symptom probe the fault class declares, or ``undeclared``."""
    parts = [part for part in fault.split("+") if part]
    if len(parts) > 1:
        probes = [declared_probe(part) for part in parts]
        return "undeclared" if "undeclared" in probes else "+".join(probes)
    contract = get_symptom_contract(fault)
    return contract.probe if contract is not None else "undeclared"


def _stage(
    stage: str, status: str, reason: str | None = None, evidence: dict | None = None
) -> StageResult:
    return StageResult(
        stage=stage,
        status=status,  # type: ignore[arg-type]
        reason=reason,
        evidence=evidence or {},
    )


def _timed(name: str, measure: Callable[[], StageResult]) -> StageResult:
    """Run one stage, stamp its time, and fail a symptom read on command errors."""
    started = datetime.now(UTC).isoformat()
    clock = time.monotonic()
    with collect_exec_failures() as failures:
        try:
            stage = measure()
        except Exception as exc:  # noqa: BLE001 - one stage records its own error
            stage = _stage(name, "fail", f"{type(exc).__name__}: {exc}"[:500])
    stage.started_at = started
    stage.duration_sec = round(time.monotonic() - clock, 1)
    if failures:
        stage.evidence["exec_failures"] = failures[:20]
        if name in _SYMPTOM_STAGES and stage.status == "pass":
            stage.status = "fail"
            stage.reason = "a probe command timed out or raised"
    return stage


def _from_observation(
    stage: str, payload: dict[str, Any] | None, *, ok: bool | None
) -> StageResult:
    status, reason = classify_observation(payload, ok=ok)
    evidence = payload if isinstance(payload, dict) else {}
    return _stage(stage, status, reason, evidence)


def _baseline_path(probe: str, snapshot: Any) -> StageResult:
    data = snapshot.as_dict() if hasattr(snapshot, "as_dict") else {}
    if probe == "dns_answer":
        return _stage(
            "baseline_path",
            "pass" if data.get("dns_answers") else "fail",
            None
            if data.get("dns_answers")
            else "DNS name did not resolve before inject",
            data,
        )
    if probe == "bgp_hijack_route":
        absent = (
            data.get("bgp_query_ok") is True and data.get("bgp_target_present") is False
        )
        return _stage(
            "baseline_path",
            "pass" if absent else "fail",
            None if absent else "hijacked prefix was already present or unreadable",
            data,
        )
    if probe in {"custom", "undeclared"}:
        return _stage(
            "baseline_path",
            "unsupported",
            f"{probe} probe has no shared healthy baseline",
            data,
        )
    signals = [
        value
        for value in (
            getattr(snapshot, "ping_ok", None),
            getattr(snapshot, "http_ok", None),
            getattr(snapshot, "control_plane_ok", None),
            getattr(snapshot, "symptom_ok", None),
            getattr(snapshot, "control_ok", None),
        )
        if value is not None
    ]
    if not signals:
        return _stage("baseline_path", "no_evidence", "missing observation", data)
    if all(signals):
        return _stage("baseline_path", "pass", evidence=data)
    return _stage(
        "baseline_path",
        "fail",
        "target path was not healthy before inject",
        data,
    )


def _artifact_stage(stage: str, raw: dict[str, Any]) -> StageResult:
    present = bool(raw.get("present"))
    return _stage(
        stage,
        "pass" if present else "fail",
        None if present else str(raw.get("error") or "fault artifact absent"),
        raw.get("evidence") if isinstance(raw.get("evidence"), dict) else {},
    )


def _lab_stage(name: str, net_env: Any) -> StageResult:
    """Verify the lab within the same retry window as production startup."""
    try:
        result = verify_lab_with_retry(net_env, full=True)
    except LabVerifyTimeoutError as exc:
        stage = _from_observation(name, exc.last_result, ok=False)
        stage.evidence = {
            **stage.evidence,
            "failed": sorted(exc.failed_checks),
            "max_wait_sec": exc.max_wait_sec,
        }
        return stage
    if result is None:
        return _stage(name, "unsupported", "no_verify_lab")
    checks = result.get("checks") or {}
    ok = bool(result.get("verified")) and bool(checks) and all(checks.values())
    return _from_observation(name, result, ok=ok)


def _deployed_effect_stage(failure, directory):
    """Check the failure's declared intents against its deployed FRR configuration."""
    if hasattr(failure, "sub_faults"):
        return _stage(
            "deployed_effect",
            "not_applicable",
            "Deployed effect check is not applicable to multi-fault tasks",
        )
    from nika.net_env.isp.identity import is_isp_scenario
    from nika.validation.effect import (
        _faulty_batfish_report,
        build_failure_effect_contract,
    )
    from scripts.release_admission.static_gate import modeled_impact

    env = failure.net_env
    contract = env.get_validation_contract()
    if (
        contract is None
        or not is_isp_scenario(contract.scenario)
        or env.backend != "kathara"
        or env.device_profile != "frr"
    ):
        return _stage(
            "deployed_effect",
            "not_applicable",
            "No deployed configuration snapshot adapter for this environment",
        )
    effect = build_failure_effect_contract(failure, contract)
    if not effect.supported:
        return _stage("deployed_effect", "not_applicable", effect.reason)
    failed = {change.intent for change in effect.expected_change}
    scope = failed | set(effect.must_preserve)
    scoped = contract.model_copy(
        update={"intents": tuple(i for i in contract.intents if i.id in scope)}
    )
    try:
        report = _faulty_batfish_report(failure, scoped, directory)
    finally:
        stop_batfish_container()
    if (
        report is None
        or not report.sanity
        or not scope
        or (not failed and not effect.required_sanity)
        or not effect.has_required_sanity(report)
    ):
        return _stage(
            "deployed_effect",
            "no_evidence",
            "Missing configuration or fault expectation",
        )
    impact, exclusions = modeled_impact(report, scope, failed)
    if exclusions:
        impact["model_limitations"] = exclusions
    if effect.required_sanity:
        impact["required_sanity"] = effect.required_sanity
        if exclusions:
            return _stage(
                "deployed_effect",
                "no_evidence",
                "Incomplete adjacency evidence",
                impact,
            )
    elif impact["status"] == "passed" and not impact["must_fail_ids"]:
        return _stage(
            "deployed_effect",
            "not_applicable",
            "Expected violations are outside the deployed snapshot model",
            impact,
        )
    ok = impact["status"] == "passed"
    return _stage(
        "deployed_effect",
        "pass" if ok else "fail",
        None if ok else "Deployed configuration did not satisfy the fault contract",
        impact,
    )


def _traffic_stage(session, traffic):
    from nika.inspect.adapters import iter_jsonl
    from nika.traffic.profiles import normalize_traffic

    for event in iter_jsonl(Path(session.session_dir) / "nika.jsonl"):
        if event.get("event") != "env_traffic":
            continue
        data = event["data"]
        if (
            data.get("session_id") == session.session_id
            and normalize_traffic(data.get("traffic")) == normalize_traffic(traffic)
            and data.get("process_count", 0) > 0
        ):
            return _stage("baseline_traffic", "pass", evidence=data)
    return _stage(
        "baseline_traffic",
        "no_evidence",
        "Declared traffic has no recorded running processes",
    )


def _sham_stage(observe: Callable[[], tuple[bool, dict[str, Any]]]) -> StageResult:
    """Evaluate the symptom predicate on the healthy lab. It must not hold."""
    ok, payload = observe()
    payload = payload if isinstance(payload, dict) else {}
    status, reason = classify_observation(payload, ok=None)
    if status in {"fail", "no_evidence", "unsupported", "skipped"} and payload.get(
        "error"
    ):
        return _stage("sham_symptom", status, reason, payload)
    if ok:
        return _stage(
            "sham_symptom",
            "fail",
            "the symptom predicate holds on the healthy lab",
            payload,
        )
    return _stage("sham_symptom", "pass", None, payload)


def _custom_baseline_stage(fault: str, failure: Any, parsed: Any) -> StageResult:
    own = evaluate_custom_baseline(fault, failure, parsed)
    if own is None:
        return _stage(
            "baseline_path",
            "unsupported",
            "the fault declares no same-metric healthy baseline",
            {"scope": fault},
        )
    ok, evidence = own
    return _stage(
        "baseline_path",
        "pass" if ok else "fail",
        None if ok else "the symptom signal was not healthy before inject",
        evidence,
    )


def _member_baseline(
    runtime: Any,
    scenario: str,
    topo_size: str,
    fault: str,
    failure: Any,
    parsed: Any,
) -> tuple[StageResult, Any]:
    probe = declared_probe(fault)
    if probe == "custom":
        return _custom_baseline_stage(fault, failure, parsed), None
    path = resolve_probe_path(
        scenario, parsed, topo_size=topo_size, net_env=failure.net_env
    )
    if path is None:
        return _stage("baseline_path", "no_evidence", "no_probe_path"), None
    snap = run_probe_snapshot(runtime, probe, path, params=parsed)  # type: ignore[arg-type]
    return _baseline_path(probe, snap), snap


def _multi_baseline_path_stage(
    runtime: Any,
    scenario: str,
    topo_size: str,
    fault_pairs: list[tuple[str, Any]],
    sub_params: dict[str, Any],
    before_by_failure: dict[str, Any],
) -> StageResult:
    results: dict[str, StageResult] = {}
    for name, sub_fault in fault_pairs:
        stage, snap = _member_baseline(
            runtime, scenario, topo_size, name, sub_fault, sub_params.get(name)
        )
        before_by_failure[name] = snap
        results[name] = stage
    status = admission_status([stage.status for stage in results.values()])
    failed = [name for name, stage in results.items() if stage.status != "pass"]
    reason = (
        None
        if status == "pass"
        else f"member baseline_path failed for {', '.join(failed)}"
    )
    return _stage(
        "baseline_path",
        status,
        reason,
        {"failures": {name: stage.model_dump() for name, stage in results.items()}},
    )


def _multi_sham_symptom_stage(
    fault_pairs: list[tuple[str, Any]],
    observe_member: Callable[[str, Any], tuple[bool, dict[str, Any]]],
) -> StageResult:
    results = {
        name: _sham_stage(
            lambda name=name, sub_fault=sub_fault: observe_member(name, sub_fault)
        )
        for name, sub_fault in fault_pairs
    }
    status = admission_status([stage.status for stage in results.values()])
    failed = [name for name, stage in results.items() if stage.status != "pass"]
    reason = (
        None
        if status == "pass"
        else f"member sham_symptom failed for {', '.join(failed)}"
    )
    return _stage(
        "sham_symptom",
        status,
        reason,
        {"failures": {name: stage.model_dump() for name, stage in results.items()}},
    )


def _composite_symptom_stage(
    stage_name: str,
    fault_pairs: list[tuple[str, Any]],
    observe_member: Callable[[str, Any], tuple[bool, dict[str, Any]]],
) -> StageResult:
    """Evaluate each member symptom probe; pass when at least one observes a symptom."""
    per_member: dict[str, dict[str, Any]] = {}
    for name, sub_fault in fault_pairs:
        ok, payload = observe_member(name, sub_fault)
        member = _from_observation(stage_name, payload, ok=ok)
        per_member[name] = {
            "status": member.status,
            "reason": member.reason,
            "observed": bool(ok and member.status == "pass"),
            "evidence": member.evidence,
        }
    observed = [name for name, item in per_member.items() if item["observed"]]
    unobserved = [name for name in per_member if name not in observed]
    evidence = {
        "failures": per_member,
        "observed_failures": observed,
        "unobserved_failures": unobserved,
    }
    if observed:
        return _stage(stage_name, "pass", evidence=evidence)
    status = (
        admission_status([item["status"] for item in per_member.values()])
        if per_member
        else "no_evidence"
    )
    return _stage(
        stage_name,
        status,
        "no member symptom probe observed a network effect",
        evidence,
    )


def _agent_view_stage(
    name: str,
    measure: Callable[[], dict[str, Any]],
    *,
    require_complete_evidence: bool = False,
) -> StageResult:
    """Healthy agent view: fail on checks that failed in every round.

    With ``require_complete_evidence``, a check that could not be measured,
    such as a PingMesh latency pair without enough samples, or PingMesh
    without a calibrated healthy latency, gives ``no_evidence`` instead of a pass.
    """

    def stage() -> StageResult:
        try:
            evidence = measure()
        except Exception as exc:  # noqa: BLE001 - record probe errors separately from case failures
            return _stage(name, "no_evidence", f"{type(exc).__name__}: {exc}"[:500])
        violated = int(evidence.get("violated_count") or 0)
        if violated:
            return _stage(
                name,
                "fail",
                f"{violated} check(s) an agent would read as a fault failed in every round",
                evidence,
            )
        if require_complete_evidence:
            if errors := int(evidence.get("error_count") or 0):
                return _stage(
                    name,
                    "no_evidence",
                    f"{errors} agent-view check(s) could not be measured",
                    evidence,
                )
            if evidence.get("pingmesh_enabled") and not evidence.get(
                "pingmesh_calibrated_paths"
            ):
                return _stage(
                    name,
                    "no_evidence",
                    "PingMesh has no calibrated healthy latency",
                    evidence,
                )
        if not any(evidence.get("checks", {}).values()):
            return _stage(name, "no_evidence", "no agent-view check ran", evidence)
        return _stage(name, "pass", evidence=evidence)

    return _timed(name, stage)


def _leak_stage(measure: Callable[[], dict[str, Any]]) -> StageResult:
    """Injection leak scan: fail on any fault-revealing artifact."""

    def stage() -> StageResult:
        try:
            evidence = measure()
        except Exception as exc:  # noqa: BLE001 - record probe errors separately from case failures
            return _stage(
                "leak_scan", "no_evidence", f"{type(exc).__name__}: {exc}"[:500]
            )
        flagged = int(evidence.get("flagged_count") or 0)
        if flagged:
            return _stage(
                "leak_scan",
                "fail",
                f"inject left {flagged} artifact(s) that name NIKA or the fault, "
                "or copy pre-fault state",
                evidence,
            )
        if unreadable := evidence.get("unreadable_nodes"):
            return _stage(
                "leak_scan",
                "no_evidence",
                f"incomplete snapshots on {len(unreadable)} node(s): {', '.join(unreadable)}",
                evidence,
            )
        if evidence.get("p4runtime_unreadable"):
            return _stage(
                "leak_scan", "no_evidence", "P4Runtime tables were not read", evidence
            )
        if not evidence.get("nodes_scanned"):
            return _stage("leak_scan", "no_evidence", "no node was readable", evidence)
        return _stage("leak_scan", "pass", evidence=evidence)

    return _timed("leak_scan", stage)


def check_open_session(
    session_id: str, row: dict[str, Any], *, reverse=(), defer_neighbors=False
) -> CaseResult:
    """Check a case whose lab is already deployed. Does not close the session."""
    from nika.execution.fault_inject import inject_prepared_failure, prepare_failure
    from nika.net_env.isp.identity import is_isp_scenario
    from nika.net_env.net_env_pool import get_net_env_instance
    from nika.utils.session import Session

    identity = identity_from_row(row)
    fault = identity.fault
    probe = "" if is_healthy_case(fault) else declared_probe(fault)
    session = Session().load_running_session(session_id=session_id)
    kwargs = dict(getattr(session, "scenario_params", None) or {})
    kwargs.pop("traffic", None)
    kwargs.pop("telemetry", None)
    if is_isp_scenario(session.scenario_name):
        kwargs.pop("topo_size", None)
        kwargs.pop("topo", None)
    net_env = get_net_env_instance(session.scenario_name, **kwargs)
    provenance = capture_provenance(session_id, net_env.get_runtime())
    stages: list[StageResult] = []
    cross_checks = {}

    def done() -> CaseResult:
        record_helper_images(provenance, case_helper_images(row))
        return CaseResult(
            identity=identity,
            stages=stages,
            symptom_probe=probe,
            provenance=provenance,
            cross_checks=cross_checks,
        )

    if identity.traffic:
        stages.append(
            _timed(
                "baseline_traffic", lambda: _traffic_stage(session, identity.traffic)
            )
        )
    stages.append(_timed("baseline_lab", lambda: _lab_stage("baseline_lab", net_env)))
    from scripts.release_admission import agent_view

    # Kubernetes Warning events older than the converged lab are startup history.
    fence = agent_view.lab_k8s_fence(net_env)

    def view(
        name: str,
        *,
        during_gap: Callable[[], None] | None = None,
        require_complete: bool = False,
    ) -> StageResult:
        options: dict[str, Any] = {"k8s_fence_utc": fence}
        if during_gap is not None:
            options["during_gap"] = during_gap
        return _agent_view_stage(
            name,
            lambda: agent_view.run_agent_view(
                session_id, net_env, identity.scenario, identity.topo_size, **options
            ),
            require_complete_evidence=require_complete,
        )

    if is_healthy_case(fault):
        from nika.workflows.benchmark.healthy import write_healthy_session_artifacts

        # Read the agent view after the residence wait, so PingMesh has the
        # history to verify latency, then check that the lab stays healthy.
        waited = agent_view.healthy_residence_sec(
            session_id, net_env, PERSISTENCE_WAIT_SEC + FINAL_WAIT_SEC
        )
        time.sleep(waited)
        extra = (
            agent_view.healthy_residence_sec(
                session_id, net_env, PERSISTENCE_WAIT_SEC + FINAL_WAIT_SEC
            )
            - waited
        )
        if extra > 0:
            time.sleep(extra)
        stages.append(view("agent_view", require_complete=True))
        write_healthy_session_artifacts(session_id)
        stages.append(_oracle_stage(session_id))
        stages.append(_timed("final_lab", lambda: _lab_stage("final_lab", net_env)))
        return done()

    failures = row_failures(row)
    multi_fault = len(failures) > 1
    missing_classes = [name for name in failures if get_failure_class(name) is None]
    if missing_classes or probe == "undeclared":
        stages.append(_stage("baseline_path", "unsupported", f"no symptom for {fault}"))
        return done()

    prepared = prepare_failure(session, failures, identity.inject)
    failure, parsed = prepared.failure, prepared.params
    runtime = failure.runtime
    size = identity.topo_size or "s"
    before: Any = None
    before_by_failure: dict[str, Any] = {}
    fault_pairs: list[tuple[str, Any]] = (
        list(zip(failure.failure_names, failure.sub_faults, strict=True))
        if multi_fault
        else [(fault, failure)]
    )
    sub_params: dict[str, Any] = (
        parsed.sub_params
        if multi_fault and hasattr(parsed, "sub_params")
        else {fault: parsed}
    )

    def baseline() -> StageResult:
        nonlocal before
        if multi_fault:
            return _multi_baseline_path_stage(
                runtime,
                identity.scenario,
                size,
                fault_pairs,
                sub_params,
                before_by_failure,
            )
        stage, snap = _member_baseline(
            runtime, identity.scenario, size, fault, failure, parsed
        )
        before = snap
        return stage

    def observe() -> tuple[bool, dict[str, Any]]:
        ok, payload = evaluate_symptom(
            runtime,
            fault,
            parsed,
            scenario=identity.scenario,
            topo_size=size,
            before=before,
            instance=failure,
        )
        return ok, payload if isinstance(payload, dict) else {}

    def observe_member(name: str, sub_fault: Any) -> tuple[bool, dict[str, Any]]:
        ok, payload = evaluate_symptom(
            runtime,
            name,
            sub_params.get(name),
            scenario=identity.scenario,
            topo_size=size,
            before=before_by_failure.get(name),
            instance=sub_fault,
        )
        return ok, payload if isinstance(payload, dict) else {}

    stages.append(_timed("baseline_path", baseline))
    if multi_fault:
        stages.append(_multi_sham_oracle_stage(session_id, nested_inject_map(row)))
        stages.append(
            _timed(
                "sham_symptom",
                lambda: _multi_sham_symptom_stage(fault_pairs, observe_member),
            )
        )
    else:
        stages.append(_sham_oracle_stage(session_id, fault, identity.inject))
        stages.append(_timed("sham_symptom", lambda: _sham_stage(observe)))

    scan: Any = None
    scan_error = "the pre-inject snapshot did not run"
    before_captured = False
    from scripts.release_admission.leak_scan import GENERIC_TOKENS, leak_scan_for

    def capture_pre_inject() -> None:
        nonlocal scan, scan_error, before_captured
        if before_captured:
            return
        before_captured = True
        try:
            scan = leak_scan_for(net_env, failures[0])
            if multi_fault:
                from nika.audit.leaks import fault_tokens

                tokens = list(
                    dict.fromkeys(
                        [
                            *GENERIC_TOKENS,
                            *(
                                token
                                for name in failures
                                for token in fault_tokens(name)
                            ),
                        ]
                    )
                )
                scan.pattern = "|".join(tokens)
            scan.capture_before()
        except Exception as exc:  # noqa: BLE001 - recorded by the leak stage
            scan, scan_error = None, f"{type(exc).__name__}: {exc}"

    stages.append(view("baseline_agent_view", during_gap=capture_pre_inject))
    if not before_captured:
        capture_pre_inject()

    def leak() -> dict[str, Any]:
        if scan is None:
            raise RuntimeError(scan_error)
        return scan.capture_after_and_diff()

    def inject() -> StageResult:
        expected_root_causes = row.get("root_causes")
        if (
            "root_causes" in row
            and expected_root_causes is not None
            and not expected_root_causes
        ):
            raise ValueError("Fault task declares empty root_causes")
        verify = inject_prepared_failure(
            session,
            failures,
            prepared,
            param_overrides=identity.inject,
            expected_root_causes=expected_root_causes,
        )
        verified = bool(isinstance(verify, dict) and verify.get("verified"))
        details = verify.get("details") if isinstance(verify, dict) else {}
        return _stage(
            "inject_artifact",
            "pass" if verified else "fail",
            None if verified else "verify_fault reported the artifact absent",
            details if isinstance(details, dict) else {"details": details},
        )

    stages.append(_timed("inject_artifact", inject))
    injected_at = time.monotonic()
    # Read right after inject, before the admission probes touch the lab.
    stages.append(_leak_stage(leak))

    symptom_payload: dict[str, Any] = {}

    if multi_fault:
        stages.append(
            _timed(
                "symptom",
                lambda: _composite_symptom_stage(
                    "symptom", fault_pairs, observe_member
                ),
            )
        )
        stages.append(
            _stage(
                "control_path",
                "unsupported",
                "no_control_path",
                {
                    "fault": fault,
                    "why": "multi-fault tasks do not declare a single-fault control path",
                },
            )
        )
    else:

        def symptom() -> StageResult:
            nonlocal symptom_payload
            ok, payload = observe()
            symptom_payload = _note_sibling_control(
                runtime, identity.scenario, parsed, size, payload, failure
            )
            return _from_observation("symptom", symptom_payload, ok=ok)

        stages.append(_timed("symptom", symptom))
        stages.append(_control_stage(fault, symptom_payload))
    stages.append(
        _timed(
            "deployed_effect",
            lambda: _deployed_effect_stage(failure, Path(session.session_dir)),
        )
    )
    stages.append(_oracle_stage(session_id, expected_faults=set(failures)))
    if not multi_fault and all(
        stage.status == "pass"
        for stage in stages
        if stage.stage
        in {"baseline_lab", "baseline_traffic", "inject_artifact", "symptom"}
    ):
        for source in reverse:
            cross_checks[identity_from_row(source).key()] = cross_observation(
                session_id, source
            )
    if not defer_neighbors:
        targets, skipped = neighbor_rows(row)
        checks = {
            identity_from_row(target).key(): fallback_check(row, target)
            for target in targets
        }
        stages.append(neighbor_stage(checks, skipped))

    for label, deadline_offset in (
        ("persistence", PERSISTENCE_WAIT_SEC),
        ("final", PERSISTENCE_WAIT_SEC + FINAL_WAIT_SEC),
    ):
        time.sleep(max(0.0, (injected_at + deadline_offset) - time.monotonic()))
        stages.append(
            _timed(
                f"{label}_artifact",
                lambda label=label: _artifact_stage(
                    f"{label}_artifact", recheck_artifact_with_retry(failure, parsed)
                ),
            )
        )

        def again(label: str = label) -> StageResult:
            if multi_fault:
                return _composite_symptom_stage(
                    f"{label}_symptom", fault_pairs, observe_member
                )
            ok, payload = observe()
            return _from_observation(f"{label}_symptom", payload, ok=ok)

        stages.append(_timed(f"{label}_symptom", again))
    return done()


@contextmanager
def deployed(row):
    """Start the selected deployment and close the owned session on exit."""
    from nika.execution.env_start import start_net_env
    from nika.execution.session_close import close_session
    from nika.net_env.net_env_pool import scenario_requires_topo_size
    from nika.utils.session_id import resolve_session_tag

    scenario = str(row["scenario"])
    size = row.get("topo_size") or None
    if size and not scenario_requires_topo_size(scenario):
        size = None
    kwargs: dict[str, Any] = {}
    for key in (
        "topo",
        "igp",
        "bgp_mode",
        "rpki",
        "backend",
        "device_profile",
        "traffic",
        "telemetry",
    ):
        if key in row and row[key] is not None:
            kwargs[key] = row[key]
    session_id = start_net_env(
        scenario,
        size,
        session_tag=resolve_session_tag(context="test"),
        **kwargs,
    )
    try:
        if release := row.get("_release"):
            from nika.utils.session import Session

            session = Session().load_running_session(session_id=session_id)
            session.update_session(benchmark_version=release)
        yield session_id
    finally:
        close_session(session_id, undeploy=True, status="finished")


def check_case(row, *, reverse=(), shared=(), defer_fallbacks: bool = False):
    """Check one deployment, then collect any controls absent from the batch."""
    with deployed(row) as sid:
        case_result = check_open_session(
            sid, row, reverse=reverse, defer_neighbors=True
        )
    if not is_healthy_case(row["failure"]):
        targets, skipped = neighbor_rows(row, shared)
        checks = {
            actual: _stage(
                "neighbor_oracle", "no_evidence", "pending matrix observation"
            )
            for keys in dict(shared).values()
            for actual in keys
        }
        if defer_fallbacks:
            for target in targets:
                key = identity_from_row(target).key()
                checks[key] = _stage(
                    "neighbor_oracle", "no_evidence", "pending fallback observation"
                )
        else:
            for target in targets:
                key = identity_from_row(target).key()
                checks[key] = _timed(
                    "neighbor_oracle", lambda target=target: fallback_check(row, target)
                )
        case_result.stages.append(neighbor_stage(checks, skipped))
    if case_result.provenance is not None and not defer_fallbacks:
        case_result.provenance.completed_at = datetime.now(UTC).isoformat()
    return case_result
