"""Inject configured faults for the current session and write ground truth."""

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nika.failures.base import Failure
from nika.utils.logger import bind_session_dir, elapsed_ms, log_error_event, log_event
from nika.utils.session import Session
from nika.utils.session_artifacts import FAILURE_CLASS_KEY, FAILURE_NAME_KEY, json_safe
from nika.utils.session_log_summaries import summarize_fault_verify, summarize_injection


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


def _extract_injection_params(failure: Any) -> dict[str, Any]:
    params: dict[str, Any] = {FAILURE_CLASS_KEY: failure.__class__.__name__}
    for attr in failure.RECORDED_ATTRS:
        if hasattr(failure, attr):
            params[attr] = json_safe(getattr(failure, attr))
    return params


def verify_with_retry(inject_failure: Any, fault_params: Any | None) -> dict[str, Any]:
    """Retry ``verify_fault`` while container state settles.

    Test harnesses call this too, so they verify an injection the same way
    ``nika failure inject`` does.
    """
    max_attempts, retry_delay = _failure_verify_settings()
    last_result: dict[str, Any] = {"verified": False}
    for attempt in range(1, max_attempts + 1):
        try:
            if fault_params is not None:
                last_result = inject_failure.verify_fault(params=fault_params)
            else:
                last_result = inject_failure.verify_fault()
        except RuntimeError:
            # A device that could not be read is neither verified nor failed.
            if attempt == max_attempts:
                raise
            last_result = {"verified": False}
        if last_result.get("verified", False):
            return last_result
        if attempt < max_attempts:
            time.sleep(retry_delay)
    return last_result


@dataclass
class PreparedFailure:
    """The injecting instance and parameters retained for its lifecycle."""

    failure: Any
    params: Any
    recorded: dict[str, Any] = field(default_factory=dict, init=False)

    def parts(self) -> list["PreparedFailure"]:
        """Pair each child with its resolved parameters in injection order."""
        from nika.failures.multi import MultiFault

        if not isinstance(self.failure, MultiFault):
            return [self]
        return [
            PreparedFailure(child, parsed)
            for _, child, parsed in self.failure.parts(self.params)
        ]

    def resolved_params(self) -> dict[str, Any]:
        return (
            json_safe(self.params.model_dump(exclude_none=True))
            if self.params is not None
            else {}
        )

    def pending_record(
        self, session: Session, name: str, **timing: Any
    ) -> dict[str, Any]:
        self.recorded = _extract_injection_params(self.failure)
        if self.params is not None or "event_index" in timing:
            self.recorded["resolved_params"] = self.resolved_params()
        return {
            "session_id": session.session_id,
            FAILURE_NAME_KEY: name,
            **self.failure.taxonomy_metadata(),
            "scenario_name": session.scenario_name,
            "lab_name": session.lab_name,
            "injection_params": self.recorded,
            "status": "pending",
            **timing,
        }

    def refresh_record(self) -> None:
        """Keep the original inputs and add attributes discovered during injection."""
        self.recorded.update(_extract_injection_params(self.failure))

    def inject(self) -> None:
        if self.params is None:
            self.failure.inject_fault()
        else:
            self.failure.inject_fault(params=self.params)

    def verify(self) -> dict[str, Any]:
        return verify_with_retry(self.failure, self.params)

    def recover(self) -> dict[str, Any]:
        self.failure.check_runtime_compatible(operation="recover_fault")
        if self.params is None:
            result = self.failure.recover_fault()
        else:
            result = self.failure.recover_fault(params=self.params)
        if not isinstance(result, dict) or result.get("verified") is not True:
            raise RuntimeError(f"Failure recovery verification failed: {result}")
        return result


def session_failure(session: Session, failure_names: list[str]) -> Failure:
    """Resolve a failure against the explicit session without mutating it."""
    from nika.failures.registry import create_failure
    from nika.runtime.factory import resolve_backend

    scenario_params = dict(getattr(session, "scenario_params", {}) or {})
    session_meta = {k: v for k, v in session.__dict__.items() if k != "store"}
    scenario_params.setdefault("backend", resolve_backend(session_meta))
    return create_failure(
        failure_names=failure_names,
        scenario_name=session.scenario_name,
        **scenario_params,
    )


def prepare_failure(
    session: Session, failure_names: list[str], overrides: dict[str, Any]
) -> PreparedFailure:
    failure = session_failure(session, failure_names)
    return PreparedFailure(failure, failure.resolve_params(overrides))


def inject_failure(
    failure_names: list[str],
    *,
    session_id: str | None = None,
    param_overrides: dict[str, Any] | None = None,
    expected_root_causes: list | None = None,
) -> None:
    """Inject the requested failures into the running lab."""
    from nika.remote.config import is_remote_enabled

    if is_remote_enabled():
        from nika.remote.workflows import remote_inject_failure

        remote_inject_failure(
            failure_names,
            session_id=session_id,
            param_overrides=param_overrides,
            expected_root_causes=expected_root_causes,
        )
        return

    from nika.failures.registry import get_failure_class

    session = Session()
    session.load_running_session(session_id=session_id)

    for name in failure_names:
        if get_failure_class(name) is None:
            raise ValueError(f"Unknown failure name: {name}")

    bind_session_dir(session.session_dir)
    overrides = dict(param_overrides or {})
    prepared = prepare_failure(session, failure_names, overrides)
    inject_prepared_failure(
        session,
        failure_names,
        prepared,
        param_overrides=overrides,
        expected_root_causes=expected_root_causes,
    )


def inject_prepared_failure(
    session: Session,
    failure_names: list[str],
    prepared: PreparedFailure,
    *,
    param_overrides: dict[str, Any] | None = None,
    expected_root_causes: list | None = None,
) -> dict[str, Any]:
    """Run the injection workflow and return its verification evidence."""
    from nika.service.pingmesh.baseline import freeze_session_latency_baseline

    freeze_session_latency_baseline(vars(session))
    bind_session_dir(session.session_dir)
    inject_failure = prepared.failure
    session.update_session(
        failure_names=failure_names, **inject_failure.taxonomy_metadata()
    )
    store = session.store
    now = time.time()
    parts = prepared.parts()
    rows = []
    for name, part in zip(failure_names, parts, strict=True):
        record = part.pending_record(session, name, start_time=now)
        snapshot = record["injection_params"]
        if len(parts) == 1:
            if param_overrides:
                snapshot["requested_overrides"] = json_safe(param_overrides)
            schema = getattr(type(part.failure), "Params", None)
            if schema is not None:
                snapshot["param_schema"] = schema.__name__
        rows.append((store.create_failure_injection(record), name, snapshot))

    inject_started = time.perf_counter()
    try:
        prepared.inject()
    except Exception as exc:
        for failure_id, _, _ in rows:
            store.update_failure_injection(
                session.session_id,
                failure_id,
                {"status": "inject_failed", "error": str(exc)},
            )
        log_error_event(
            "failure_inject_error",
            f"Failure injection failed: session={session.session_id}, failures={failure_names}: {exc}",
            session_id=session.session_id,
            failures=failure_names,
            error=str(exc),
            error_type=type(exc).__name__,
            duration_ms=elapsed_ms(inject_started),
        )
        raise
    inject_duration_ms = elapsed_ms(inject_started)

    # Injection can discover additional runtime attributes such as the host interface.
    for part in parts:
        part.refresh_record()

    if not callable(getattr(inject_failure, "verify_fault", None)):
        raise RuntimeError(f"Failure {failure_names} does not implement verify_fault")

    verify_started = time.perf_counter()
    verify_result = prepared.verify()
    verify_duration_ms = elapsed_ms(verify_started)
    verify_payload = json_safe(verify_result)
    verify_summary = summarize_fault_verify(verify_payload)
    verified = verify_result.get("verified", False)
    if verified:
        # A fault that saved its config must not be the one recently written file.
        inject_failure.net_env.align_saved_configs()
    for failure_id, _, snapshot in rows:
        store.update_failure_injection(
            session.session_id,
            failure_id,
            {
                "status": "injected" if verified else "verify_failed",
                "verify_result": verify_payload,
                "injection_params": snapshot,
            },
        )
    if not verified:
        log_error_event(
            "failure_verify_failed",
            f"Failure verification failed: session={session.session_id}, "
            f"failures={failure_names}; {verify_summary}",
            session_id=session.session_id,
            failures=failure_names,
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
            f"Failure injection verification failed for {failure_names}: "
            f"{verify_result}.{hint}"
        )

    for _, failure_name, row_params in rows:
        inject_summary = summarize_injection(failure_name, row_params)
        resolved = row_params.get("resolved_params")
        log_event(
            "failure_injected",
            f"Failure injected: session={session.session_id}, {inject_summary}",
            session_id=session.session_id,
            failure=failure_name,
            injection_params=row_params,
            resolved_params=resolved if isinstance(resolved, dict) else None,
            duration_ms=inject_duration_ms,
        )
    log_event(
        "failure_verified",
        f"Failure verified: session={session.session_id}, failures={failure_names}; "
        f"{verify_summary}",
        session_id=session.session_id,
        failures=failure_names,
        verify_result=verify_payload,
        duration_ms=verify_duration_ms,
    )

    log_event(
        "failure_inject_complete",
        f"Session {session.session_id}: injected {failure_names} under {session.scenario_name}.",
        session_id=session.session_id,
        failures=failure_names,
        scenario=session.scenario_name,
        duration_ms=elapsed_ms(inject_started),
    )
    from nika.execution.presence import bind_injected_failure, record_injection_verify

    bind_injected_failure(session.session_id, inject_failure, prepared.params)
    record_injection_verify(fault=",".join(failure_names), verify_result=verify_payload)
    task_description = inject_failure.get_task_description()
    session.update_session(task_description=task_description)

    gt = inject_failure.get_ground_truth()
    if expected_root_causes:
        from nika.failures.rca.materialize import assert_root_causes_match

        assert_root_causes_match(gt, expected_root_causes)
    session.write_gt(gt.model_dump(mode="json", exclude_none=True))
    log_event(
        "ground_truth_saved",
        f"Ground truth saved for session {session.session_id}.",
        session_id=session.session_id,
    )

    validate_failure_effect(
        session, inject_failure, [row[0] for row in rows], failure_names
    )
    return verify_payload


def validate_failure_effect(
    session: Session,
    inject_failure: Any,
    failure_ids: list[int],
    failure_names: list[str],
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
                failure=inject_failure,
                contract=contract,
                artifact_dir=session.session_dir,
            )
        except Exception as exc:  # noqa: BLE001 - preserve validation evidence
            effect_report = FailureEffectReport(
                failure=failure_names[0],
                status="UNSUPPORTED",
                reason=f"failure-effect validation error: {exc}",
            )
            effect_report.write(
                str(Path(session.session_dir) / FAILURE_EFFECT_FILENAME)
            )
        session.update_session(validation_failure_effect=FAILURE_EFFECT_FILENAME)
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
                f"Failure effect {verifier} validation: {failure_names}",
                session_id=session.session_id,
                failures=failure_names,
                status=effect_report.status,
                intents=verifier_evidence,
            )
        log_event(
            "failure_effect_validation",
            f"Failure effect validation {effect_report.status}: {failure_names}",
            session_id=session.session_id,
            failures=failure_names,
            status=effect_report.status,
            path=str(Path(session.session_dir) / FAILURE_EFFECT_FILENAME),
        )
