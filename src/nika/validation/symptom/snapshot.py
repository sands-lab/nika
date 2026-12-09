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
    session_id: str,
    fault: str,
    inject: dict[str, Any],
    *,
    instance_key: str | None = None,
) -> dict[str, Any]:
    """Read ``fault``'s healthy symptom baseline before it is injected.

    ``instance_key`` names one placement of a multi-fault task; it defaults to
    ``fault`` so a single fault keeps its baseline key.
    """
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
    _BASELINES.setdefault(session_id, {})[_key(instance_key or fault, inject)] = record
    return {"status": "pass" if ok else "fail", "evidence": evidence}


def _fault_events(row: dict[str, Any]) -> list[tuple[int, str, Any]]:
    """``(event index, instance key, event)`` for every failure event of ``row``."""
    from nika.problems.multi import fault_instance_keys
    from nika.schedule import schedule_for_task

    events = [
        (index, event)
        for index, event in enumerate(schedule_for_task(row).events)
        if event.problem
    ]
    keys = fault_instance_keys([event.problem for _, event in events])
    return [
        (index, key, event) for (index, event), key in zip(events, keys, strict=True)
    ]


def capture_task_baseline(session_id: str, row: dict[str, Any]) -> dict[str, Any]:
    """Read every failure placement's baseline on the healthy environment.

    A single fault keeps the ``baseline`` response; a multi-fault task reports
    one baseline per placement under ``members``, keyed by instance key.
    """
    events = _fault_events(row)
    if not events:
        return {"ok": False, "error": "A scheduled fault is required"}
    _TASKS[session_id] = row
    if len(events) == 1:
        _, _, event = events[0]
        result = capture_baseline(session_id, event.problem, event.inject)
        return {"ok": result["status"] == "pass", "baseline": result}
    results = {
        key: capture_baseline(session_id, event.problem, event.inject, instance_key=key)
        for _, key, event in events
    }
    return {
        "ok": all(result["status"] == "pass" for result in results.values()),
        "members": results,
    }


def _bound_members(
    session_id: str, row: dict[str, Any], events: list[tuple[int, str, Any]]
) -> list[tuple[str, str, dict[str, Any], Any, Any]]:
    """Active ``(instance key, fault, inject, problem, params)`` placements.

    Timed tasks read the scheduler's active events; untimed tasks read the
    composite bound at injection.
    """
    from nika.problems.multi import MultiFaultProblem
    from nika.schedule import schedule_for_task
    from nika.workflows.schedule import scheduler_for

    plan = schedule_for_task(row)
    scheduler = scheduler_for(session_id)
    members = []
    if scheduler is not None and not plan.static:
        by_index = {index: (key, event) for index, key, event in events}
        for action_key, prepared in scheduler._prepared.items():
            if action_key in scheduler._active and action_key[0] in by_index:
                key, event = by_index[action_key[0]]
                members.append(
                    (
                        key,
                        event.problem,
                        event.inject,
                        prepared.problem,
                        prepared.params,
                    )
                )
        return members
    bound = bound_injected_problem(session_id)
    if bound is None:
        return members
    problem, params = bound
    if isinstance(problem, MultiFaultProblem):
        for (label, member), (_, key, event) in zip(
            problem._fault_pairs(), events, strict=True
        ):
            members.append(
                (key, event.problem, event.inject, member, params.sub_params[label])
            )
    elif len(events) == 1:
        _, key, event = events[0]
        members.append((key, event.problem, event.inject, problem, params))
    return members


def evaluate_on_snapshot(session_id: str, baseline_session: str) -> dict[str, Any]:
    """Compare the restored task's symptoms with their healthy baselines.

    A single fault returns its symptom evidence. A multi-fault task restores
    each active placement's baseline, rechecks each placement's artifact, and
    evaluates the catalog combination's joint or masked relation.
    """
    from nika.problems.combinations import combination_for_row, task_placement
    from nika.validation.presence import recheck_artifact_with_retry
    from nika.validation.symptom.combinations import CHECKS, ProbeContext
    from nika.validation.symptom.evaluate import evaluate_symptom

    row = _TASKS.get(baseline_session)
    records = _BASELINES.get(baseline_session, {})
    if row is None or not records:
        return {"ok": False, "payload": {"error": "Missing baseline or active fault"}}
    events = _fault_events(row)
    members = _bound_members(session_id, row, events)
    if not members:
        return {"ok": False, "payload": {"error": "Missing baseline or active fault"}}
    results: dict[str, dict[str, Any]] = {}
    for key, fault, inject, problem, params in members:
        record = records.get(_key(key, inject))
        if record is None:
            return {"ok": False, "payload": {"error": "Missing symptom baseline"}}
        for attr, value in record["attrs"].items():
            setattr(problem, attr, value)
        ok, evidence = evaluate_symptom(
            problem.runtime,
            fault,
            params,
            scenario=problem.scenario_name,
            topo_size=_topo_size(problem),
            before=record["before"],
            problem=problem,
        )
        results[key] = {
            "observed": bool(ok),
            "evidence": evidence,
            "artifact": recheck_artifact_with_retry(problem, params),
        }
    if len(events) == 1:
        result = next(iter(results.values()))
        return {
            "ok": result["observed"] and bool(result["artifact"].get("present")),
            "payload": result["evidence"],
        }
    name = combination_for_row(row)
    if name is None:
        return {
            "ok": False,
            "payload": {
                "unsupported": True,
                "error": "no declared combination relation",
                "members": results,
            },
        }
    check = CHECKS[name]
    context = ProbeContext(
        runtime=members[0][3].runtime,
        net_env=members[0][3].net_env,
        inject=task_placement(row),
        problems={key: problem for key, _, _, problem, _ in members},
    )
    if check.probe is not None:
        observed, relation = check.probe(context)
    else:
        # The first member's own evaluator reads the masked symptom.
        observed = next(iter(results.values()))["observed"]
        relation = {"masked_symptom_observed": observed}
    expected = check.mode != "masked"
    # A masked symptom must be absent while both faults are present. Latent
    # members of joint outages can have no standalone user-facing symptom, so
    # only their artifacts and probe errors gate the result.
    valid = all(
        result["artifact"].get("present")
        and not any(
            (result["evidence"] or {}).get(flag)
            for flag in ("error", "skipped", "unsupported")
        )
        for result in results.values()
    )
    return {
        "ok": valid and bool(observed) == expected,
        "payload": {
            "members": results,
            "relation": {
                "combination": name,
                "mode": check.mode,
                "observed": bool(observed),
                "expected": expected,
                "evidence": relation,
            },
        },
    }
