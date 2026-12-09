"""Inject configured faults for the current session and write ground truth."""

import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from nika.problems.registry import (
    get_problem_class,
    get_problem_instance,
    resolve_problem_name,
)
from nika.utils.logger import bind_session_dir, elapsed_ms, log_error_event, log_event
from nika.utils.session import Session
from nika.utils.session_artifacts import json_safe
from nika.utils.session_log_summaries import summarize_fault_verify, summarize_injection
from nika.utils.session_store import SessionStore


def _failure_verify_settings() -> tuple[int, float]:
    try:
        from nika.run_config.loader import get_run_config

        lab = get_run_config().nika.lab
        return int(lab.failure_verify_max_attempts), float(
            lab.failure_verify_retry_delay_sec
        )
    except Exception:  # noqa: BLE001
        return 3, 5.0


def _failure_effect_enabled() -> bool:
    try:
        from nika.run_config.loader import get_run_config

        return bool(get_run_config().nika.runtime_validation.failure_effect)
    except Exception:  # noqa: BLE001
        return False


def _extract_injection_params(problem: Any) -> dict[str, Any]:
    params: dict[str, Any] = {"problem_class": problem.__class__.__name__}
    for attr in problem.RECORDED_ATTRS:
        if hasattr(problem, attr):
            params[attr] = json_safe(getattr(problem, attr))
    return params


def _refresh_injection_params(
    inject_problem: Any,
    resolved_names: list[str],
    failure_rows: list[tuple[int, str, dict[str, Any]]],
) -> None:
    """Copy RECORDED_ATTRS that inject_fault just set into each stored snapshot."""
    if len(resolved_names) > 1 and hasattr(inject_problem, "sub_faults"):
        sub_faults = list(getattr(inject_problem, "sub_faults"))
        for idx, (_failure_id, _problem_name, row_params) in enumerate(failure_rows):
            sub_problem = sub_faults[idx] if idx < len(sub_faults) else inject_problem
            row_params.update(_extract_injection_params(sub_problem))
        return
    if failure_rows:
        failure_rows[0][2].update(_extract_injection_params(inject_problem))


def _verify_with_retry(inject_problem: Any, fault_params: Any | None) -> dict[str, Any]:
    """Retry ``verify_fault`` while container state settles."""
    max_attempts, retry_delay = _failure_verify_settings()
    last_result: dict[str, Any] = {"verified": False}
    for attempt in range(1, max_attempts + 1):
        if fault_params is not None:
            last_result = inject_problem.verify_fault(params=fault_params)
        else:
            last_result = inject_problem.verify_fault()
        if last_result.get("verified", False):
            return last_result
        if attempt < max_attempts:
            time.sleep(retry_delay)
    return last_result


@dataclass
class PreparedFailure:
    """The injecting instance and parameters retained for its lifecycle."""

    problem: Any
    params: Any

    def inject(self) -> None:
        if self.params is None:
            self.problem.inject_fault()
        else:
            self.problem.inject_fault(params=self.params)

    def verify(self) -> dict[str, Any]:
        return _verify_with_retry(self.problem, self.params)

    def recover(self, *, artifact_only: bool = False) -> dict[str, Any]:
        """Undo the injection and verify it.

        ``artifact_only`` restores this member's artifact and defers service
        health to the caller, which verifies it once for the whole group.
        """
        from contextlib import nullcontext

        from nika.problems.support.recovery import artifact_recovery

        self.problem.check_runtime_compatible(operation="recover_fault")
        with artifact_recovery() if artifact_only else nullcontext():
            if self.params is None:
                result = self.problem.recover_fault()
            else:
                result = self.problem.recover_fault(params=self.params)
        if not isinstance(result, dict) or result.get("verified") is not True:
            raise RuntimeError(f"Failure recovery verification failed: {result}")
        if artifact_only:
            result = {**result, "scope": "artifact"}
        self.problem.net_env.align_saved_configs()
        return result


def prepare_failure(
    session: Session, problem_names: list[str], overrides: dict[str, Any]
) -> PreparedFailure:
    """Resolve a failure against the explicit session without mutating it."""
    from nika.runtime.factory import resolve_backend

    scenario_params = dict(getattr(session, "scenario_params", {}) or {})
    session_meta = {k: v for k, v in session.__dict__.items() if k != "store"}
    scenario_params.setdefault("backend", resolve_backend(session_meta))
    problem = get_problem_instance(
        problem_names=problem_names,
        scenario_name=session.scenario_name,
        release=getattr(session, "benchmark_version", None),
        **scenario_params,
    )
    return PreparedFailure(problem, problem.resolve_params(overrides))


def inject_failure(
    problem_names: list[str],
    *,
    session_id: str | None = None,
    param_overrides: dict[str, Any] | None = None,
    expected_root_causes: list | None = None,
) -> None:
    """Inject faults for ``problem_names`` into the lab for the running session."""
    from nika.remote.config import is_remote_enabled

    if is_remote_enabled():
        from nika.remote.workflows import remote_inject_failure

        remote_inject_failure(
            problem_names,
            session_id=session_id,
            param_overrides=param_overrides,
            expected_root_causes=expected_root_causes,
        )
        return

    session = Session()
    session.load_running_session(session_id=session_id)

    release = getattr(session, "benchmark_version", None)
    resolved_names = [
        resolve_problem_name(name, session.scenario_name, release)
        for name in problem_names
    ]
    for original, resolved in zip(problem_names, resolved_names, strict=True):
        if get_problem_class(resolved, session.scenario_name, release) is None:
            raise ValueError(f"Unknown problem name: {original}")

    bind_session_dir(session.session_dir)
    overrides = dict(param_overrides or {})
    prepared = prepare_failure(session, resolved_names, overrides)
    inject_prepared_failure(
        session,
        resolved_names,
        prepared,
        param_overrides=overrides,
        expected_root_causes=expected_root_causes,
    )


def inject_prepared_failure(
    session: Session,
    problem_names: list[str],
    prepared: PreparedFailure,
    *,
    param_overrides: dict[str, Any] | None = None,
    expected_root_causes: list | None = None,
) -> dict[str, Any]:
    """Run the injection workflow and return its verification evidence."""
    from nika.service.pingmesh.baseline import freeze_session_latency_baseline

    freeze_session_latency_baseline(SessionStore().get_session(session.session_id))
    resolved_names = problem_names
    session.update_session("problem_names", resolved_names)
    bind_session_dir(session.session_dir)
    store = SessionStore()
    overrides = dict(param_overrides or {})
    inject_problem, fault_params = prepared.problem, prepared.params
    taxonomy = inject_problem.taxonomy_metadata()
    for key, value in taxonomy.items():
        session.update_session(key, value)

    failure_rows: list[tuple[int, str, dict[str, Any]]] = []
    now_ts = datetime.now().timestamp()
    ParamsClass = getattr(type(inject_problem), "Params", None)

    if len(resolved_names) > 1 and hasattr(inject_problem, "sub_faults"):
        sub_faults = list(getattr(inject_problem, "sub_faults"))
        for idx, problem_name in enumerate(resolved_names):
            sub_problem = sub_faults[idx] if idx < len(sub_faults) else inject_problem
            params_snapshot = _extract_injection_params(sub_problem)
            if isinstance(fault_params, object) and hasattr(fault_params, "sub_params"):
                # Repeated failures keep one record per placement.
                instance_key = inject_problem.problem_names[idx]
                params_snapshot["instance_key"] = instance_key
                parsed = getattr(fault_params, "sub_params", {}).get(instance_key)
                if parsed is not None:
                    params_snapshot["resolved_params"] = json_safe(
                        parsed.model_dump(exclude_none=True)
                    )
            failure_id = store.create_failure_injection(
                {
                    "session_id": session.session_id,
                    "problem_name": problem_name,
                    **sub_problem.taxonomy_metadata(),
                    "scenario_name": session.scenario_name,
                    "lab_name": session.lab_name,
                    "injection_params": params_snapshot,
                    "status": "pending",
                    "start_time": now_ts,
                }
            )
            failure_rows.append((failure_id, problem_name, params_snapshot))
    else:
        params_snapshot = _extract_injection_params(inject_problem)
        if fault_params is not None:
            params_snapshot["resolved_params"] = json_safe(
                fault_params.model_dump(exclude_none=True)
            )
        if overrides:
            params_snapshot["requested_overrides"] = json_safe(overrides)
        if ParamsClass is not None:
            params_snapshot["param_schema"] = ParamsClass.__name__
        failure_id = store.create_failure_injection(
            {
                "session_id": session.session_id,
                "problem_name": resolved_names[0],
                **taxonomy,
                "scenario_name": session.scenario_name,
                "lab_name": session.lab_name,
                "injection_params": params_snapshot,
                "status": "pending",
                "start_time": now_ts,
            }
        )
        failure_rows.append((failure_id, resolved_names[0], params_snapshot))

    inject_started = time.perf_counter()
    try:
        prepared.inject()
    except Exception as exc:
        for failure_id, problem_name, _params in failure_rows:
            store.update_failure_injection(
                session.session_id,
                failure_id,
                {"status": "inject_failed", "error": str(exc)},
            )
        log_error_event(
            "failure_inject_error",
            f"Failure injection failed: session={session.session_id}, problems={problem_names}: {exc}",
            session_id=session.session_id,
            problems=problem_names,
            error=str(exc),
            error_type=type(exc).__name__,
            duration_ms=elapsed_ms(inject_started),
        )
        raise
    inject_duration_ms = elapsed_ms(inject_started)

    _refresh_injection_params(inject_problem, resolved_names, failure_rows)

    if not hasattr(inject_problem, "verify_fault"):
        raise RuntimeError(f"Problem {problem_names} does not implement verify_fault")

    workflow_started = inject_started
    verify_started = time.perf_counter()
    verify_result = prepared.verify()
    verify_duration_ms = elapsed_ms(verify_started)
    verify_payload = json_safe(verify_result)
    verify_summary = summarize_fault_verify(verify_payload)
    if not verify_result.get("verified", False):
        for failure_id, _problem_name, row_params in failure_rows:
            store.update_failure_injection(
                session.session_id,
                failure_id,
                {
                    "status": "verify_failed",
                    "verify_result": verify_payload,
                    "injection_params": row_params,
                },
            )
        log_error_event(
            "failure_verify_failed",
            f"Failure verification failed: session={session.session_id}, "
            f"problems={problem_names}; {verify_summary}",
            session_id=session.session_id,
            problems=problem_names,
            verify_result=verify_payload,
            duration_ms=verify_duration_ms,
        )
        hint = ""
        if "[TIMEOUT]" in json.dumps(verify_payload):
            # Distinguish a verifier timeout from evidence that injection failed.
            hint = (
                " NOTE: the verification command itself timed out inside the "
                "container ('[TIMEOUT]' in details) — this is usually a "
                "transient readiness/load issue, not a bad case: retry the "
                "case, or raise nika.lab.failure_verify_max_attempts / "
                "nika.lab.failure_verify_retry_delay_sec in config/nika.yaml."
            )
        raise RuntimeError(
            f"Failure injection verification failed for {problem_names}: "
            f"{verify_result}.{hint}"
        )

    # A fault that saved its config must not be the one recently written file.
    inject_problem.net_env.align_saved_configs()

    for failure_id, problem_name, row_params in failure_rows:
        store.update_failure_injection(
            session.session_id,
            failure_id,
            {
                "status": "injected",
                "verify_result": verify_payload,
                "injection_params": row_params,
            },
        )
        inject_summary = summarize_injection(problem_name, row_params)
        resolved = row_params.get("resolved_params")
        log_event(
            "failure_injected",
            f"Failure injected: session={session.session_id}, {inject_summary}",
            session_id=session.session_id,
            problem=problem_name,
            injection_params=row_params,
            resolved_params=resolved if isinstance(resolved, dict) else None,
            duration_ms=inject_duration_ms,
        )
    log_event(
        "failure_verified",
        f"Failure verified: session={session.session_id}, problems={problem_names}; "
        f"{verify_summary}",
        session_id=session.session_id,
        problems=problem_names,
        verify_result=verify_payload,
        duration_ms=verify_duration_ms,
    )

    log_event(
        "failure_inject_complete",
        f"Session {session.session_id}: injected {problem_names} under {session.scenario_name}.",
        session_id=session.session_id,
        problems=problem_names,
        scenario=session.scenario_name,
        duration_ms=elapsed_ms(workflow_started),
    )
    from nika.validation.presence import bind_injected_problem, record_injection_verify

    if len(resolved_names) == 1:
        fault_name = resolved_names[0]
    else:
        fault_name = ",".join(resolved_names)
    bind_injected_problem(session.session_id, inject_problem, fault_params)
    record_injection_verify(fault=fault_name, verify_result=verify_payload)
    task_description = inject_problem.get_task_description()
    session.update_session("task_description", task_description)

    gt = inject_problem.get_ground_truth()
    if expected_root_causes:
        from nika.problems.rca.materialize import assert_root_causes_match

        assert_root_causes_match(gt, expected_root_causes)
    session.write_gt(gt.model_dump(mode="json", exclude_none=True))
    log_event(
        "ground_truth_saved",
        f"Ground truth saved for session {session.session_id}.",
        session_id=session.session_id,
    )

    validate_failure_effect(
        session, inject_problem, [row[0] for row in failure_rows], resolved_names
    )
    return verify_payload


def validate_failure_effect(
    session: Session,
    inject_problem: Any,
    failure_ids: list[int],
    resolved_names: list[str],
) -> None:
    """Run the configured failure-effect checks on retained injection instances."""
    store = session.store
    contract_path = Path(session.session_dir) / "validation-contract.json"
    if _failure_effect_enabled() and contract_path.is_file():
        from nika.net_env.contract import ValidationContract
        from nika.validation.effect import (
            FAILURE_EFFECT_FILENAME,
            FailureEffectReport,
            run_failure_effect_validation,
        )

        contract = ValidationContract.load(contract_path)
        try:
            effect_report = run_failure_effect_validation(
                problem=inject_problem,
                contract=contract,
                artifact_dir=session.session_dir,
            )
        except Exception as exc:  # noqa: BLE001 - preserve validation evidence
            effect_report = FailureEffectReport(
                failure=resolved_names[0],
                status="UNSUPPORTED",
                reason=f"failure-effect validation error: {exc}",
            )
            effect_report.write(
                str(Path(session.session_dir) / FAILURE_EFFECT_FILENAME)
            )
        session.update_session("validation_failure_effect", FAILURE_EFFECT_FILENAME)
        for failure_id in failure_ids:
            store.update_failure_injection(
                session.session_id,
                failure_id,
                {"effect_validation": effect_report.model_dump(mode="json")},
            )
        intent_evidence = effect_report.evidence.get("intents", {})
        for verifier, event_name in (
            ("batfish", "failure_effect_batfish_validation"),
            ("runtime", "failure_effect_runtime_validation"),
        ):
            verifier_evidence = {
                intent_id: {
                    "expected": evidence.get("expected"),
                    verifier: evidence.get(verifier),
                }
                for intent_id, evidence in intent_evidence.items()
            }
            log_event(
                event_name,
                f"Failure effect {verifier} validation: {resolved_names}",
                session_id=session.session_id,
                problems=resolved_names,
                status=effect_report.status,
                intents=verifier_evidence,
            )
        log_event(
            "failure_effect_validation",
            f"Failure effect validation {effect_report.status}: {resolved_names}",
            session_id=session.session_id,
            problems=resolved_names,
            status=effect_report.status,
            path=str(Path(session.session_dir) / FAILURE_EFFECT_FILENAME),
        )
