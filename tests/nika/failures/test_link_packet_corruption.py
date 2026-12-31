"""Docker E2E for link_packet_corruption (host-veth corrupt + partial degradation)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from nika.failures.link_interface.link import _link_peer
from nika.failures.rca.inventory import resolve_default_intf
from nika.failures.registry import failure_names, get_failure_class
from nika.runtime.shared.host_tc import HostTcController
from nika.validation.symptom import evaluate_symptom, get_symptom_contract
from nika.validation.symptom.custom import (
    evaluate_custom_baseline,
    evaluate_custom_symptom,
)
from nika.workflows.benchmark.inject_resolve import resolve_inject_params
from tests.support.integration_base import IntegrationTestCase
from tests.support.prerequisites import (
    commands_available,
    privileged_lab_supported,
)

FAILURE = "link_packet_corruption"
SEEDS = (1,)


@dataclass(frozen=True)
class CorruptionScenarioCase:
    id: str
    scenario: str
    env_args: tuple[str, ...]
    topo_size: str = "s"
    deploy_options: dict[str, str] | None = None
    require_clab: bool = False
    require_privileged: bool = False


CORRUPTION_CASES = (
    CorruptionScenarioCase("simple_bgp", "simple_bgp", (), ""),
    CorruptionScenarioCase("dc_clos", "dc_clos", ("-s", "s")),
    CorruptionScenarioCase("campus_lan", "campus_lan", ("-s", "s")),
    CorruptionScenarioCase("enterprise_branch", "enterprise_branch", ("-s", "s")),
    CorruptionScenarioCase("p4_dc_gateway", "p4_dc_gateway", ("-s", "s")),
    CorruptionScenarioCase("k8s_lab", "k8s_lab", (), "", require_privileged=True),
    CorruptionScenarioCase(
        "k8s_lab-s", "k8s_lab", ("-s", "s"), "s", require_privileged=True
    ),
    CorruptionScenarioCase(
        "isp-abilene-ebgp",
        "isp_abilene",
        ("--igp", "ospf", "--bgp-mode", "ebgp"),
        "s",
        deploy_options={
            "igp": "ospf",
            "bgp_mode": "ebgp",
            "rpki": False,
        },
    ),
    CorruptionScenarioCase(
        "isp-abilene-ebgp-rpki",
        "isp_abilene_ebgp_rpki",
        (),
        "s",
        deploy_options=None,
    ),
)


@pytest.mark.contract
def test_failure_registers_and_contracts() -> None:
    assert FAILURE in failure_names()
    cls = get_failure_class(FAILURE)
    assert cls is not None
    contract = get_symptom_contract(FAILURE)
    assert contract.symptom_class == "degradation"
    assert contract.probe == "custom"
    assert "evaluate_symptom" not in cls.__dict__


def _skip_reason(case: CorruptionScenarioCase) -> str | None:
    if case.require_clab and not commands_available("clab", "gnmic"):
        return "containerlab/gnmic not available"
    if case.require_privileged and not privileged_lab_supported():
        return "privileged k8s lab not supported"
    return None


def _qdisc(runtime, node: str, intf: str) -> str:
    return runtime.exec(node, f"tc qdisc show dev {intf} 2>/dev/null || true").lower()


@pytest.mark.e2e
@pytest.mark.usefixtures("docker_daemon")
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("case", CORRUPTION_CASES, ids=[c.id for c in CORRUPTION_CASES])
class TestLinkPacketCorruptionE2E(IntegrationTestCase):
    """Inject → verify_fault → partial degradation symptom → recover."""

    def test_inject_verify_symptom_recover(
        self, case: CorruptionScenarioCase, seed: int
    ) -> None:
        skip = _skip_reason(case)
        if skip:
            pytest.skip(skip)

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
                deploy_options=case.deploy_options,
            )
            cls = get_failure_class(FAILURE)
            assert cls is not None
            failure = self._failure(cls, session_id=session_id)
            parsed = failure.parse_params(raw)
            runtime = failure.runtime

            baseline_ok, baseline = evaluate_custom_baseline(FAILURE, failure, parsed)
            assert baseline_ok is True, baseline

            resolved_intf = resolve_default_intf(
                parsed.intf_name, failure.net_env, parsed.host_name
            )
            host_qdisc = _qdisc(runtime, parsed.host_name, resolved_intf)
            peer = _link_peer(failure.net_env, parsed.host_name, resolved_intf)
            assert peer is not None
            peer_qdisc = _qdisc(runtime, *peer)

            try:
                failure.inject_fault(parsed)
                verify = failure.verify_fault(parsed)
                assert verify["verified"] is True, verify
                assert verify["details"]["artifact"]["verified"] is True
                assert verify["details"]["symptom"]["verified"] is True
                assert _qdisc(runtime, parsed.host_name, resolved_intf) == host_qdisc

                controller = HostTcController(runtime)
                dev = controller.egress_dev(parsed.host_name, resolved_intf)
                assert dev == controller.peer_name(*peer)
                assert controller.corrupt_configured(dev)
                assert _qdisc(runtime, *peer) == peer_qdisc

                ok, symptom = evaluate_symptom(
                    runtime,
                    FAILURE,
                    parsed,
                    scenario=case.scenario,
                    topo_size=case.topo_size or "s",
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
