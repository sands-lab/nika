"""Docker E2E for p4_table_entry_missing/misconfig on p4_dc_fabric."""

from __future__ import annotations

import time

import pytest

from nika.failures.registry import failure_names, get_failure_class
from nika.net_env.net_env_pool import get_probe_path
from nika.probes.network import http_ok
from nika.validation.symptom import evaluate_symptom, get_symptom_contract
from nika.workflows.benchmark.inject_resolve import resolve_inject_params
from tests.support.integration_base import IntegrationTestCase

SCENARIO = "p4_dc_fabric"
TOPO_SIZES = ("s", "m")


@pytest.mark.contract
def test_failures_register_with_path_http_contract() -> None:
    for failure in ("p4_table_entry_missing", "p4_table_entry_misconfig"):
        assert failure in failure_names()
        contract = get_symptom_contract(failure)
        assert contract.symptom_class == "unreachable"
        assert contract.probe == "path_http"


@pytest.mark.e2e
@pytest.mark.parametrize(
    "failure", ("p4_table_entry_missing", "p4_table_entry_misconfig")
)
@pytest.mark.parametrize("topo_size", TOPO_SIZES)
@pytest.mark.usefixtures("docker_daemon")
class P4TableEntryFabricE2ETest(IntegrationTestCase):
    def test_inject_verify_symptom_unreachable(
        self, failure: str, topo_size: str
    ) -> None:
        params = resolve_inject_params(failure, SCENARIO, topo_size, seed=0)
        path = get_probe_path(
            SCENARIO,
            topo_size=topo_size,
            deploy_overrides={"probe_source": params["observer_device"]},
        )
        assert path and path.src_host == params["observer_device"]
        assert path.http_url == f"http://{params['probe_dst_ip']}/"

        session_id = None
        try:
            session_id = self._start_env(SCENARIO, ["-s", topo_size])
            self._assert_session_ready(session_id, SCENARIO)

            cls = get_failure_class(failure)
            assert cls is not None
            instance = self._failure(cls, session_id=session_id)
            parsed = instance.parse_params(params)
            runtime = instance.runtime

            assert http_ok(runtime, path.src_host, path.http_url)

            from nika.validation.symptom.probe import (
                resolve_probe_path,
                run_probe_snapshot,
            )

            symptom_path = resolve_probe_path(
                SCENARIO, parsed, topo_size=topo_size, net_env=instance.net_env
            )
            before = run_probe_snapshot(
                runtime, "path_http", symptom_path, params=parsed
            )
            assert before.http_ok is True
            instance.inject_fault(parsed)
            time.sleep(1)

            verify = instance.verify_fault(parsed)
            assert verify["verified"] is True, verify

            ok, symptom = evaluate_symptom(
                runtime,
                failure,
                parsed,
                scenario=SCENARIO,
                topo_size=topo_size,
                before=before,
                instance=instance,
            )
            assert ok is True, symptom
            assert symptom.get("after", {}).get("http_ok") is False, symptom
            assert instance.recover_fault(parsed)["verified"]
            assert http_ok(runtime, path.src_host, path.http_url)
        finally:
            if session_id is not None:
                self._close_session(session_id)
