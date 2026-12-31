"""Docker E2E for device_forwarding_packet_corruption (TC BPF gray TCP degradation)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from nika.failures.registry import failure_names, get_failure_class
from nika.validation.symptom import evaluate_symptom, get_symptom_contract
from nika.validation.symptom.custom import (
    evaluate_custom_baseline,
    evaluate_custom_symptom,
)
from nika.workflows.benchmark.inject_resolve import resolve_inject_params
from tests.support.integration_base import IntegrationTestCase

FAILURE = "device_forwarding_packet_corruption"
SEEDS = (1,)


@dataclass(frozen=True)
class ForwardingCorruptionCase:
    id: str
    scenario: str
    env_args: tuple[str, ...] = ("-s", "s")
    topo_size: str = "s"


CORRUPTION_CASES = (
    ForwardingCorruptionCase("dc_clos", "dc_clos"),
    ForwardingCorruptionCase("campus_lan", "campus_lan"),
    ForwardingCorruptionCase("enterprise_branch", "enterprise_branch"),
    ForwardingCorruptionCase("sdn_l3_clos", "sdn_l3_clos"),
)


@pytest.mark.contract
def test_failure_registers_and_contracts() -> None:
    assert FAILURE in failure_names()
    cls = get_failure_class(FAILURE)
    assert cls is not None
    contract = get_symptom_contract(FAILURE)
    assert contract.symptom_class == "gray"
    assert contract.probe == "custom"
    assert "evaluate_symptom" not in cls.__dict__


@pytest.mark.e2e
@pytest.mark.usefixtures("docker_daemon")
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("case", CORRUPTION_CASES, ids=[c.id for c in CORRUPTION_CASES])
class TestDeviceForwardingPacketCorruptionE2E(IntegrationTestCase):
    """Inject → verify_fault → gray TCP symptom → recover."""

    def test_inject_verify_symptom_recover(
        self, case: ForwardingCorruptionCase, seed: int
    ) -> None:
        session_id = None
        failure = None
        parsed = None
        try:
            session_id = self._start_env(case.scenario, list(case.env_args))
            self._assert_session_ready(session_id, case.scenario)

            raw = resolve_inject_params(
                FAILURE,
                case.scenario,
                case.topo_size,
                seed=seed,
            )
            cls = get_failure_class(FAILURE)
            assert cls is not None
            failure = self._failure(cls, session_id=session_id)
            parsed = failure.parse_params(raw)
            runtime = failure.runtime

            baseline_ok, baseline = evaluate_custom_baseline(FAILURE, failure, parsed)
            assert baseline_ok is True, baseline

            try:
                failure.inject_fault(parsed)
                verify = failure.verify_fault(parsed)
                assert verify["verified"] is True, verify
                for node in failure.net_env.lab.machines:
                    filters = runtime.exec(
                        node,
                        'for d in /sys/class/net/*; do tc filter show dev "${d##*/}" egress; done',
                    )
                    assert "bpf" not in filters, (node, filters)

                ok, symptom = evaluate_symptom(
                    runtime,
                    FAILURE,
                    parsed,
                    scenario=case.scenario,
                    topo_size=case.topo_size,
                    instance=failure,
                )
                assert ok is True, symptom

                recovered = failure.recover_fault(parsed)
                assert recovered["verified"] is True, recovered
                still, after = evaluate_custom_symptom(FAILURE, failure, parsed)
                assert still is False, after
            finally:
                if failure is not None and parsed is not None:
                    try:
                        failure.recover_fault(parsed)
                    except Exception:
                        pass
        finally:
            if session_id is not None:
                self._close_session(session_id)
