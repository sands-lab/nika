"""Docker E2E for p4runtime_partial_write on p4_dc_fabric and p4_dc_gateway."""

from __future__ import annotations

import time

import pytest

from nika.failures.registry import failure_names, get_failure_class
from nika.net_env.net_env_pool import get_probe_path
from nika.net_env.p4_dc_fabric.fabric_manager.apply import reconcile_fabric
from nika.net_env.p4_dc_fabric.topology_model import build_clos_fabric_model
from nika.net_env.p4_dc_gateway.apply import reconcile_gateway
from nika.net_env.p4_dc_gateway.topology_model import build_gateway_fabric_model
from nika.probes.network import http_ok
from nika.validation.symptom import evaluate_symptom, get_symptom_contract
from nika.workflows.benchmark.inject_resolve import resolve_inject_params
from tests.support.integration_base import IntegrationTestCase

TOPO_SIZES = ("s", "m")
SCENARIOS = ("p4_dc_fabric", "p4_dc_gateway")


@pytest.mark.contract
def test_failure_registers_with_custom_contract() -> None:
    assert "p4runtime_partial_write" in failure_names()
    contract = get_symptom_contract("p4runtime_partial_write")
    assert contract.symptom_class == "unreachable"
    assert contract.probe == "custom"


@pytest.mark.e2e
@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("topo_size", TOPO_SIZES)
@pytest.mark.usefixtures("docker_daemon")
class P4RuntimePartialWriteE2ETest(IntegrationTestCase):
    def test_inject_verify_symptom_unreachable(
        self, scenario: str, topo_size: str
    ) -> None:
        path = get_probe_path(scenario, topo_size=topo_size)
        assert path is not None and path.http_url

        params = resolve_inject_params(
            "p4runtime_partial_write", scenario, topo_size, seed=0
        )
        assert params["host_name"].startswith("leaf_")
        if scenario == "p4_dc_gateway":
            model = build_gateway_fabric_model(topo_size)  # type: ignore[arg-type]
            assert params["host_name"] in model.leaves
        else:
            assert params["host_name"] in build_clos_fabric_model(topo_size).leaves

        session_id = None
        try:
            session_id = self._start_env(scenario, ["-s", topo_size])
            self._assert_session_ready(session_id, scenario)

            cls = get_failure_class("p4runtime_partial_write")
            assert cls is not None
            instance = self._failure(cls, session_id=session_id)
            parsed = instance.parse_params(params)
            runtime = instance.runtime

            assert http_ok(runtime, path.src_host, path.http_url)

            instance.inject_fault(parsed)
            time.sleep(1)

            verify = instance.verify_fault(parsed)
            assert verify["verified"] is True, verify
            assert verify["details"]["groups_rewritten"] is True, verify
            assert verify["details"]["routes_unchanged"] is True, verify

            ok, symptom = evaluate_symptom(
                runtime,
                "p4runtime_partial_write",
                parsed,
                scenario=scenario,
                topo_size=topo_size,
                instance=instance,
            )
            assert ok is True, symptom
            details = symptom["details"]
            assert details["misdelivered"] and details["host_lost"], symptom
            assert details["control_ok"] is True, symptom

            if scenario == "p4_dc_fabric":
                reconcile_fabric(runtime, build_clos_fabric_model(topo_size))  # type: ignore[arg-type]
            else:
                reconcile_gateway(
                    runtime,
                    build_gateway_fabric_model(topo_size),  # type: ignore[arg-type]
                )
            assert http_ok(runtime, path.src_host, path.http_url)
        finally:
            if session_id is not None:
                self._close_session(session_id)
