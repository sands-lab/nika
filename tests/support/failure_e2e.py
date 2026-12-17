"""Shared harness for parametrized failure inject → verify → symptom → recover E2E."""

from __future__ import annotations

import time
from typing import Any

import pytest

from nika.failures.registry import get_failure_class
from nika.validation.symptom import evaluate_symptom
from nika.validation.symptom.contracts import get_symptom_contract
from nika.validation.symptom.custom import evaluate_custom_baseline
from nika.validation.symptom.probe import resolve_probe_path, run_probe_snapshot
from nika.workflows.benchmark.inject_resolve import resolve_inject_params
from tests.support.ci_depth import artifact_verify_only
from tests.support.failure_catalog import (
    VENDOR_IMAGES,
    FailureE2ECase,
)
from tests.support.failure_e2e_hooks import HOOKS, FailureE2EContext
from tests.support.integration_base import IntegrationTestCase
from tests.support.prerequisites import (
    commands_available,
    docker_image_available,
    linux_vrf_available,
)


def require_failure_prerequisites(case: FailureE2ECase) -> None:
    if case.scenario == "enterprise_branch" and not linux_vrf_available():
        pytest.skip("host kernel lacks Linux VRF")
    profile = case.licensed_profile
    if profile and not docker_image_available(VENDOR_IMAGES[profile]):
        pytest.skip(f"{VENDOR_IMAGES[profile]} image not installed")
    if case.needs_clab and not commands_available("clab", "gnmic"):
        pytest.skip("containerlab/gnmic not available")
    # Shared GHA runners: netns move for link_detach is unreliable.
    if case.failure == "link_detach" and artifact_verify_only():
        pytest.skip("link_detach netns move unreliable under artifact CI")


def run_failure_case(case: FailureE2ECase) -> dict[str, float]:
    """Retry k3s startup once. Never retry an incident or a failed cleanup."""
    require_failure_prerequisites(case)
    lab = IntegrationTestCase()
    retry = case.scenario in {"k8s_lab", "llmd_lab"}
    while True:
        session_id = None
        try:
            try:
                session_id = lab._start_env(case.scenario, list(case.env_run_args))
                lab._assert_session_ready(session_id, case.scenario)
            except Exception as exc:
                # Startup attaches secondary errors, including incomplete
                # rollback, to the original exception before returning an ID.
                if not retry or getattr(exc, "__notes__", None):
                    raise
                retry = False
                continue
            return run_failure_e2e(
                case, scenario_kwargs=lab._scenario_kwargs(session_id)
            )
        finally:
            if session_id is not None:
                lab._close_session(session_id)


def _resolve_params(case: FailureE2ECase) -> dict[str, str]:
    if case.inject_params is not None:
        params = dict(case.inject_params)
    else:
        params = resolve_inject_params(
            case.failure,
            case.scenario,
            case.topo_size,
            seed=case.inject_seed,
            deploy_options=case.deploy_options,
        )
    if case.param_overrides:
        params.update(case.param_overrides)
    return params


def _assert_artifact_verify(verify: dict[str, Any]) -> None:
    """Prefer nested artifact.verified when present; else top-level verified."""
    details = verify.get("details") or {}
    artifact = details.get("artifact")
    if isinstance(artifact, dict) and "verified" in artifact:
        assert artifact["verified"] is True, verify
        return
    assert verify.get("verified") is True, verify


def _record_baseline(case: FailureE2ECase, ctx: FailureE2EContext) -> None:
    """Take the healthy reading that comparison-based symptom checks need."""
    own = evaluate_custom_baseline(case.failure, ctx.failure, ctx.parsed)
    if own is not None:
        assert own[0] is True, own[1]
        return
    if ctx.before is not None:
        return
    probe = get_symptom_contract(case.failure).probe
    if probe == "custom":
        return
    path = resolve_probe_path(
        case.scenario, ctx.parsed, topo_size=case.topo_size, net_env=ctx.failure.net_env
    )
    if path is not None:
        ctx.before = run_probe_snapshot(ctx.runtime, probe, path, params=ctx.parsed)


def run_failure_e2e(
    case: FailureE2ECase,
    *,
    scenario_kwargs: dict[str, Any],
    stage_seconds: dict[str, float] | None = None,
    stage_statuses: dict[str, str] | None = None,
) -> dict[str, float]:
    """Run inject/verify/symptom/recover for one failure case inside an active session."""
    timings = stage_seconds if stage_seconds is not None else {}

    def record(stage: str, started: float) -> None:
        timings[stage] = round(timings.get(stage, 0.0) + time.monotonic() - started, 3)

    params = _resolve_params(case)
    cls = get_failure_class(case.failure)
    assert cls is not None
    failure = cls(scenario_name=case.scenario, **scenario_kwargs)
    parsed = failure.parse_params(params)
    runtime = failure.runtime
    hooks = HOOKS.get(case.failure, {})
    # Nightly / CI artifact mode: inject + verify_fault only (no symptom/recover).
    checks = frozenset({"verify"}) if artifact_verify_only() else case.checks

    ctx = FailureE2EContext(
        failure_name=case.failure,
        scenario=case.scenario,
        topo_size=case.topo_size,
        failure=failure,
        parsed=parsed,
        runtime=runtime,
    )

    if "pre_inject" in hooks and not artifact_verify_only():
        started = time.monotonic()
        try:
            hooks["pre_inject"](ctx)
        finally:
            record("pre_inject", started)

    if "symptom" in checks:
        started = time.monotonic()
        try:
            _record_baseline(case, ctx)
        finally:
            record("baseline", started)

    recovered_ok = False
    try:
        started = time.monotonic()
        try:
            failure.inject_fault(parsed)
        finally:
            record("inject", started)
        if case.sleep_after_inject_sec:
            time.sleep(case.sleep_after_inject_sec)

        if "verify" in checks:
            started = time.monotonic()
            try:
                verify = failure.verify_fault(parsed)
            finally:
                record("verify", started)
            _assert_artifact_verify(verify)
            ctx.verify = verify
        if stage_statuses is not None:
            stage_statuses["inject"] = "pass"

        if "symptom" in checks:
            eval_kwargs: dict[str, Any] = {
                "scenario": case.scenario,
                "topo_size": case.topo_size,
                "instance": failure,
            }
            if ctx.before is not None and hasattr(ctx.before, "ping_ok"):
                eval_kwargs["before"] = ctx.before
            started = time.monotonic()
            try:
                ok, symptom = evaluate_symptom(
                    runtime,
                    case.failure,
                    parsed,
                    **eval_kwargs,
                )
            finally:
                record("symptom", started)
            assert ok is True, symptom
            ctx.symptom = symptom

        if "post_inject" in hooks and not artifact_verify_only():
            started = time.monotonic()
            try:
                hooks["post_inject"](ctx)
            finally:
                record("post_inject", started)

        if "recover" in checks:
            if not hasattr(failure, "recover_fault"):
                raise AssertionError(
                    f"{case.failure} does not implement recover_fault; "
                    "omit 'recover' from checks"
                )
            started = time.monotonic()
            try:
                recovered = failure.recover_fault(parsed)
            finally:
                record("recover", started)
            recovered_ok = recovered["verified"] is True
            assert recovered["verified"] is True, recovered
            ctx.recovered = recovered
            if case.failure == "load_balancer_overload":
                assert recovered["details"]["load_gone"] is True
            if "post_recover" in hooks:
                started = time.monotonic()
                try:
                    hooks["post_recover"](ctx)
                finally:
                    record("post_recover", started)
        if stage_statuses is not None:
            stage_statuses["symptom"] = "pass"
    finally:
        recover = getattr(failure, "recover_fault", None)
        if recover is not None and not recovered_ok:
            started = time.monotonic()
            try:
                recover(parsed)
            except Exception:
                pass
            finally:
                record("cleanup_recover", started)
    return timings
