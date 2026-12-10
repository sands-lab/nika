"""Symptom checks on a case image, the VM snapshot that every trial restores.

Untimed case images carry injected faults; timed images carry a healthy
network and start their timeline after restore. Every symptom baseline is
read on the healthy network before saving either kind of image.
:func:`capture_baseline` reads it in the lab host process and keeps it in
memory; the snapshot saves that memory with the lab. After a restore,
:func:`evaluate_on_snapshot` compares the restored task against it on the
failure instance the snapshot carries.
"""

from __future__ import annotations

import json
from typing import Any

from nika.validation.presence import bound_injected_problem
from nika.validation.symptom.contracts import get_symptom_contract

# Baselines read before injection, keyed by the session of the case image build.
_BASELINES: dict[str, dict[str, Any]] = {}
_TASKS: dict[str, dict[str, Any]] = {}


def clear_session_baseline(session_id: str) -> None:
    _BASELINES.pop(session_id, None)
    _TASKS.pop(session_id, None)


def _key(fault: str, inject: dict[str, Any]) -> str:
    return json.dumps(
        [fault, {str(k): str(v) for k, v in inject.items()}], sort_keys=True
    )


# Problem attributes the symptom baselines set for the post-inject check.
_BASELINE_ATTR_PREFIX = "_audit_"


def _topo_size(problem: Any) -> str:
    return str(getattr(problem.net_env, "topo_size", "") or "s")


def capture_baseline(
    session_id: str, fault: str, inject: dict[str, Any]
) -> dict[str, Any]:
    """Read ``fault``'s healthy symptom baseline before it is injected."""
    from nika.utils.session import Session
    from nika.validation.symptom.custom import evaluate_custom_baseline
    from nika.validation.symptom.probe import _resolve_path, run_probe_snapshot
    from nika.workflows.failure.inject import prepare_failure

    contract = get_symptom_contract(fault)
    if contract is None:
        return {"status": "unsupported", "reason": "undeclared symptom"}
    session = Session().load_running_session(session_id=session_id)
    prepared = prepare_failure(session, [fault], inject)
    if session_id not in _TASKS:
        _TASKS[session_id] = {
            "scenario": session.scenario_name,
            "problem": fault,
            "inject": inject,
        }
    problem, params = prepared.problem, prepared.params
    record: dict[str, Any] = {"before": None, "attrs": {}}
    if contract.probe == "custom":
        own = evaluate_custom_baseline(fault, problem, params)
        if own is None:
            return {"status": "unsupported", "reason": "no custom baseline"}
        ok, evidence = own
        record["attrs"] = {
            key: value
            for key, value in vars(problem).items()
            if key.startswith(_BASELINE_ATTR_PREFIX)
        }
    else:
        path = _resolve_path(
            problem.scenario_name,
            params,
            topo_size=_topo_size(problem),
            net_env=problem.net_env,
        )
        if path is None:
            return {"status": "no_evidence", "reason": "no probe path"}
        record["before"] = run_probe_snapshot(
            problem.runtime, contract.probe, path, params=params
        )
        ok, evidence = True, record["before"].as_dict()
    _BASELINES.setdefault(session_id, {})[_key(fault, inject)] = record
    return {"status": "pass" if ok else "fail", "evidence": evidence}


def capture_task_baseline(session_id: str, row: dict[str, Any]) -> dict[str, Any]:
    """Read the symptom signal before injecting a single fault."""
    from nika.schedule import schedule_for_task

    events = [event for event in schedule_for_task(row).events if event.problem]
    if len(events) != 1:
        return {"ok": False, "error": "A single scheduled fault is required"}
    event = events[0]
    _TASKS[session_id] = row
    result = capture_baseline(session_id, event.problem, event.inject)
    return {"ok": result["status"] == "pass", "baseline": result}


def evaluate_on_snapshot(session_id: str, baseline_session: str) -> dict[str, Any]:
    """Compare the restored task's symptom with its healthy baseline."""
    from nika.schedule import schedule_for_task
    from nika.validation.presence import recheck_artifact_with_retry
    from nika.validation.symptom.evaluate import evaluate_symptom

    row = _TASKS.get(baseline_session)
    bound = bound_injected_problem(session_id)
    if row is None or bound is None:
        return {"ok": False, "payload": {"error": "Missing baseline or active fault"}}
    event = next(e for e in schedule_for_task(row).events if e.problem)
    record = _BASELINES.get(baseline_session, {}).get(_key(event.problem, event.inject))
    if record is None:
        return {"ok": False, "payload": {"error": "Missing symptom baseline"}}
    problem, params = bound
    for key, value in record["attrs"].items():
        setattr(problem, key, value)
    ok, evidence = evaluate_symptom(
        problem.runtime,
        event.problem,
        params,
        scenario=problem.scenario_name,
        topo_size=_topo_size(problem),
        before=record["before"],
        problem=problem,
    )
    artifact = recheck_artifact_with_retry(problem, params)
    return {"ok": ok and bool(artifact.get("present")), "payload": evidence}
