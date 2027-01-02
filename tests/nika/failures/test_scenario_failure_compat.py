"""Parametrized scenario failure compatibility sweeps (inject + verify)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from nika.execution.fault_inject import inject_failure as inject_failure_workflow
from nika.execution.presence import bound_injected_failure
from nika.failures.registry import (
    compatible,
    create_failure,
    failure_names,
)
from nika.net_env.p4_dc_fabric.fabric_manager.apply import reconcile_fabric
from nika.net_env.p4_dc_fabric.topology_model import build_clos_fabric_model
from nika.net_env.p4_dc_fabric.verify import verify_p4_dc_fabric_lab
from nika.net_env.p4_dc_gateway.apply import reconcile_gateway
from nika.net_env.p4_dc_gateway.topology_model import build_gateway_fabric_model
from nika.net_env.sdn_l3_clos.topology_model import (
    build_clos_fabric_model as build_sdn_model,
)
from nika.net_env.sdn_l3_clos.verify import verify_sdn_l3_clos_lab
from nika.probes.network import http_ok, ping_ok
from nika.runtime.factory import runtime_for_session
from nika.validation.symptom import evaluate_symptom
from nika.validation.symptom.custom import evaluate_custom_baseline
from nika.workflows.benchmark.inject_resolve import resolve_inject_params
from tests.support.integration_base import IntegrationTestCase
from tests.support.scenario_failure_compat import write_probe_report

pytestmark = pytest.mark.integration

TOPO_SIZE = "s"


def _compat_row(failure: str) -> dict[str, Any]:
    return {
        "failure": failure,
        "injection_success": False,
        "verify_fault": False,
        "regression_status": "fail",
        "error": None,
    }


def _append_compat_report(sweep: CompatSweep, results: list[dict[str, Any]]) -> None:
    write_probe_report(
        sweep.report_path,
        {"scenario": sweep.scenario, "results": results},
    )


def _resolve_compat_params(failure: str, scenario: str) -> dict[str, str]:
    return resolve_inject_params(failure, scenario, topo_size=TOPO_SIZE, seed=0)


def _verify_injected(session_id: str) -> tuple[Any, Any, bool]:
    bound = bound_injected_failure(session_id)
    assert bound is not None, session_id
    failure_obj, params = bound
    verify = failure_obj.verify_fault(params=params)
    return failure_obj, params, bool(verify.get("verified"))


@dataclass(frozen=True)
class CompatSweep:
    scenario: str
    failures: tuple[str, ...]
    report_path: Path
    mode: str  # sampled | p4runtime_loop | sdn_all | gateway_p4runtime


P4_FABRIC_SAMPLED = CompatSweep(
    scenario="p4_dc_fabric",
    failures=(
        "bmv2_switch_down",
        "link_down",
        "link_flap",
        "link_packet_corruption",
        "link_capacity_bottleneck",
        "host_incorrect_ip",
        "host_missing_ip",
        "p4_table_entry_missing",
        "p4_table_entry_misconfig",
        "p4_action_selector_member_misconfig",
        "p4_ecmp_group_member_missing",
        "p4runtime_pipeline_mismatch",
        "p4runtime_partial_write",
        "p4_table_resource_exhaustion",
    ),
    report_path=Path("results/test/p4_dc_fabric_failure_compat.json"),
    mode="sampled",
)

P4_FABRIC_P4RUNTIME = CompatSweep(
    scenario="p4_dc_fabric",
    failures=(
        "p4runtime_pipeline_mismatch",
        "p4runtime_partial_write",
        "p4_table_entry_missing",
        "p4_table_entry_misconfig",
        "p4_action_selector_member_misconfig",
        "p4_ecmp_group_member_missing",
        "p4_table_resource_exhaustion",
    ),
    report_path=Path("results/test/p4_dc_fabric_p4runtime_failures.json"),
    mode="p4runtime_loop",
)

SDN_L3_CLOS = CompatSweep(
    scenario="sdn_l3_clos",
    failures=tuple(),  # filled at runtime from registry
    report_path=Path("results/test/sdn_l3_clos_failure_compat.json"),
    mode="sdn_all",
)

P4_GATEWAY_P4RUNTIME = CompatSweep(
    scenario="p4_dc_gateway",
    failures=(
        "p4_table_entry_missing",
        "p4_table_entry_misconfig",
        "p4_action_selector_member_misconfig",
        "p4_ecmp_group_member_missing",
        "p4runtime_pipeline_mismatch",
        "p4runtime_partial_write",
        "p4_table_resource_exhaustion",
    ),
    report_path=Path("results/test/p4_dc_gateway_p4runtime_failures.json"),
    mode="gateway_p4runtime",
)

COMPAT_SWEEPS = (
    P4_FABRIC_SAMPLED,
    P4_FABRIC_P4RUNTIME,
    SDN_L3_CLOS,
    P4_GATEWAY_P4RUNTIME,
)


def _p4_fabric_smoke(runtime, model, observer=None) -> dict[str, bool]:
    src, _, _ = model.probe_endpoints(observer)
    dst = next(w for w in model.web_endpoints() if w.leaf_id != src.leaf_id)
    same = model.web_endpoints()[0]
    return {
        "cross_rack_ping": ping_ok(runtime, src.name, dst.ip),
        "cross_rack_http": http_ok(runtime, src.name, f"http://{dst.ip}/"),
        "same_rack_ping": ping_ok(runtime, src.name, same.ip)
        if src.leaf_id == same.leaf_id
        else ping_ok(runtime, src.name, model.web_endpoints()[src.leaf_id - 1].ip),
    }


def _sdn_smoke(runtime, model) -> dict[str, bool]:
    src = model.client_endpoints()[0]
    dst = next(w for w in model.web_endpoints() if w.leaf_id != src.leaf_id)
    same = next(w for w in model.web_endpoints() if w.leaf_id == src.leaf_id)
    return {
        "cross_rack_ping": ping_ok(runtime, src.name, dst.ip),
        "cross_rack_http": http_ok(runtime, src.name, f"http://{dst.ip}/"),
        "same_rack_ping": ping_ok(runtime, src.name, same.ip),
    }


def _failure_observable(
    scenario: str,
    failure: str,
    *,
    smoke_before: dict[str, bool],
    smoke_after: dict[str, bool],
    runtime,
    instance: Any,
    parsed: Any,
) -> bool:
    for probe in ("cross_rack_ping", "cross_rack_http"):
        if smoke_before[probe] and not smoke_after[probe]:
            return True
    ok, _ = evaluate_symptom(
        runtime,
        failure,
        parsed,
        scenario=scenario,
        topo_size=TOPO_SIZE,
        before=None,
        instance=instance,
    )
    return ok


def _failures_for_sweep(sweep: CompatSweep) -> tuple[str, ...]:
    if sweep.mode == "sdn_all":
        return tuple(
            sorted(name for name in failure_names() if compatible(name, sweep.scenario))
        )
    return sweep.failures


@pytest.mark.integration
@pytest.mark.usefixtures("docker_daemon")
@pytest.mark.parametrize("sweep", COMPAT_SWEEPS, ids=lambda s: s.mode)
class TestScenarioFailureCompat(IntegrationTestCase):
    def test_inject_and_verify(self, sweep: CompatSweep) -> None:
        failures = _failures_for_sweep(sweep)
        assert failures, f"expected failures for {sweep.scenario}"

        if sweep.mode == "gateway_p4runtime":
            self._run_gateway_p4runtime(sweep, failures)
            return
        if sweep.mode == "p4runtime_loop":
            self._run_p4_fabric_p4runtime_loop(sweep, failures)
            return

        results: list[dict[str, Any]] = []
        for failure in failures:
            row = _compat_row(failure)
            session_id: str | None = None
            try:
                params = _resolve_compat_params(failure, sweep.scenario)
                row["params"] = params
                session_id = self._start_env(sweep.scenario, ["-s", TOPO_SIZE])
                meta = self._assert_session_ready(session_id, sweep.scenario)
                runtime = runtime_for_session(meta)
                scenario_kwargs = self._scenario_kwargs(session_id)

                if sweep.scenario == "p4_dc_fabric":
                    model = build_clos_fabric_model(TOPO_SIZE)
                    verify_lab = verify_p4_dc_fabric_lab
                    smoke = _p4_fabric_smoke
                else:
                    model = build_sdn_model(TOPO_SIZE)
                    verify_lab = verify_sdn_l3_clos_lab
                    smoke = _sdn_smoke
                healthy = verify_lab(runtime, scenario_name=sweep.scenario, model=model)
                row["healthy_before"] = bool(healthy.get("verified"))
                if not row["healthy_before"]:
                    row["error"] = f"healthy verify failed: {healthy.get('checks')}"
                    continue
                row["smoke_before"] = smoke(runtime, model)

                instance = create_failure(
                    [failure], scenario_name=sweep.scenario, **scenario_kwargs
                )
                parsed = instance.Params(**params)
                baseline = evaluate_custom_baseline(failure, instance, parsed)
                if baseline is not None and not baseline[0]:
                    row["error"] = f"symptom baseline failed: {baseline[1]}"
                    continue

                inject_failure_workflow(
                    [failure], session_id=session_id, param_overrides=params
                )
                row["injection_success"] = True
                time.sleep(2)

                instance, parsed, row["verify_fault"] = _verify_injected(session_id)
                row["smoke_after"] = smoke(runtime, model)
                row["failure_observable"] = row["verify_fault"] and _failure_observable(
                    sweep.scenario,
                    failure,
                    smoke_before=row["smoke_before"],
                    smoke_after=row["smoke_after"],
                    runtime=runtime,
                    instance=instance,
                    parsed=parsed,
                )
                if row["failure_observable"]:
                    row["regression_status"] = "pass"
            except Exception as exc:
                row["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                if session_id is not None:
                    try:
                        self._close_session(session_id)
                    except Exception as close_exc:
                        row["regression_status"] = "fail"
                        row["error"] = (
                            f"{row.get('error') or ''}; close: {close_exc}"
                        ).strip("; ")
                results.append(row)
                _append_compat_report(sweep, results)

        failed = [r for r in results if r["regression_status"] != "pass"]
        assert not failed, failed

    def _run_p4_fabric_p4runtime_loop(
        self, sweep: CompatSweep, failures: tuple[str, ...]
    ) -> None:
        session_id = self._start_env(sweep.scenario, ["-s", TOPO_SIZE])
        results: list[dict[str, Any]] = []
        try:
            meta = self._assert_session_ready(session_id, sweep.scenario)
            runtime = runtime_for_session(meta)
            model = build_clos_fabric_model(TOPO_SIZE)
            healthy = verify_p4_dc_fabric_lab(
                runtime, scenario_name=sweep.scenario, model=model
            )
            assert healthy.get("verified"), healthy

            for failure in failures:
                row = _compat_row(failure)
                try:
                    params = _resolve_compat_params(failure, sweep.scenario)
                    params["host_name"] = "leaf_1"
                    row["params"] = params
                    inject_failure_workflow(
                        [failure], session_id=session_id, param_overrides=params
                    )
                    row["injection_success"] = True
                    _, _, row["verify_fault"] = _verify_injected(session_id)
                    row["smoke_after"] = _p4_fabric_smoke(runtime, model)
                    reconcile_fabric(runtime, model)
                    restored = _p4_fabric_smoke(runtime, model)
                    row["restored"] = restored
                    row["regression_status"] = (
                        "pass"
                        if row["injection_success"]
                        and row["verify_fault"]
                        and restored.get("cross_rack_ping")
                        else "fail"
                    )
                except Exception as exc:
                    row["error"] = f"{type(exc).__name__}: {exc}"
                    try:
                        reconcile_fabric(runtime, model)
                    except Exception as restore_exc:
                        row["error"] += f"; restore: {restore_exc}"
                results.append(row)
                _append_compat_report(sweep, results)
        finally:
            self._close_session(session_id)

        failed = [r for r in results if r["regression_status"] != "pass"]
        assert not failed, failed

    def _run_gateway_p4runtime(
        self, sweep: CompatSweep, failures: tuple[str, ...]
    ) -> None:
        session_id = self._start_env(sweep.scenario, ["-s", TOPO_SIZE])
        try:
            meta = self._assert_session_ready(session_id, sweep.scenario)
            runtime = runtime_for_session(meta)
            model = build_gateway_fabric_model(TOPO_SIZE)
            source = model.clients[0]
            url = model.vip_url
            assert http_ok(runtime, source.name, url)

            for failure in failures:
                params = _resolve_compat_params(failure, sweep.scenario)
                inject_failure_workflow(
                    [failure], session_id=session_id, param_overrides=params
                )
                instance = create_failure(
                    [failure],
                    scenario_name=sweep.scenario,
                    **self._scenario_kwargs(session_id),
                )
                verified = instance.verify_fault(params=instance.Params(**params))
                assert verified.get("verified"), (failure, verified)
                reconcile_gateway(runtime, model)
                assert http_ok(runtime, source.name, url), failure
        finally:
            self._close_session(session_id)


@pytest.mark.integration
@pytest.mark.usefixtures("docker_daemon")
class TestP4RuntimePipelineMismatchStability(IntegrationTestCase):
    """Three consecutive inject→verify→symptom→reconcile cycles in one session."""

    def test_p4_dc_fabric_stable_reproduction(self) -> None:
        failure = "p4runtime_pipeline_mismatch"
        session_id = self._start_env("p4_dc_fabric", ["-s", TOPO_SIZE])
        try:
            meta = self._assert_session_ready(session_id, "p4_dc_fabric")
            runtime = runtime_for_session(meta)
            model = build_clos_fabric_model(TOPO_SIZE)
            healthy = verify_p4_dc_fabric_lab(
                runtime, scenario_name="p4_dc_fabric", model=model
            )
            assert healthy.get("verified"), healthy

            for cycle in range(3):
                params = _resolve_compat_params(failure, "p4_dc_fabric")
                assert params["host_name"] in model.leaves, params
                smoke_before = _p4_fabric_smoke(
                    runtime, model, params["observer_device"]
                )
                assert smoke_before["cross_rack_ping"], smoke_before

                inject_failure_workflow(
                    [failure], session_id=session_id, param_overrides=params
                )
                time.sleep(2)

                _, _, verify_ok = _verify_injected(session_id)
                assert verify_ok, f"cycle {cycle}: verify failed"

                from pydantic import create_model

                param_model = create_model(
                    "CompatParams", **{k: (str, v) for k, v in params.items()}
                )()
                symptom_ok, symptom = evaluate_symptom(
                    runtime,
                    failure,
                    param_model,
                    scenario="p4_dc_fabric",
                    topo_size=TOPO_SIZE,
                    before=None,
                )
                assert symptom_ok, f"cycle {cycle}: {symptom}"

                smoke_after = _p4_fabric_smoke(
                    runtime, model, params["observer_device"]
                )
                assert not smoke_after["cross_rack_ping"], (
                    f"cycle {cycle}: ping still ok"
                )

                reconcile_fabric(runtime, model)
                restored = _p4_fabric_smoke(runtime, model, params["observer_device"])
                assert restored["cross_rack_ping"], f"cycle {cycle}: restore failed"
        finally:
            self._close_session(session_id)
