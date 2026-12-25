"""Human-readable failure diagnosis for release admission case records."""

from __future__ import annotations

import json

from scripts.release_admission.environment import CaseResult, StageResult


def _evidence_text(stage: StageResult | None) -> str:
    if stage is None:
        return ""
    # Shrunk evidence stores a JSON snippet inside a string, so unescape once.
    return json.dumps(stage.evidence, default=str).replace('\\"', '"')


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
        if missing <= {"pending matrix observation", "pending fallback observation"}:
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
