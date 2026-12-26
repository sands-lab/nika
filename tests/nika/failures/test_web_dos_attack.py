from __future__ import annotations

import pytest

from nika.failures.registry import compatible, get_failure_class
from nika.failures.security.web import WebDoS, WebDoSParams
from nika.validation.symptom import evaluate_symptom
from nika.validation.symptom.custom import evaluate_custom_baseline
from nika.validation.symptom.probe import resolve_probe_path
from nika.workflows.benchmark.inject_resolve import resolve_inject_params
from tests.support.integration_base import IntegrationTestCase

WEB_DOS_SCENARIOS = (
    "dc_clos",
    "campus_lan",
    "sdn_l3_clos",
    "p4_dc_fabric",
)


class _Runtime:
    def __init__(self) -> None:
        self.commands: list[tuple[str, str]] = []

    def get_host_ip(self, host: str, *, with_prefix: bool = False) -> str:
        assert host == "web_2"
        assert not with_prefix
        return "10.0.2.11"

    def exec(self, host: str, command: str, timeout: float = 10) -> str:
        self.commands.append((host, command))
        return ""

    def write_file(self, host: str, path: str, content: str) -> None:
        self.commands.append((host, f"WRITE {path} {len(content)}"))


class _DeterministicWebDoS(WebDoS):
    def __init__(self) -> None:
        super().__init__(None)
        self.runtime = _Runtime()
        self._sample_calls = 0

    def _http_samples(self, params, target_ip):
        self._sample_calls += 1
        if self._sample_calls == 1:
            return {
                "successes": 5,
                "error_rate": 0.0,
                "p95_ms": 10.0,
                "median_ms": 8.0,
            }
        return {
            "successes": 2,
            "error_rate": 0.6,
            "p95_ms": 250.0,
            "median_ms": 220.0,
        }

    def _worker_state(self, params):
        return params.workers, params.workers, "ready"

    def _target_connections(self, host):
        return 500

    def _slow_client_running(self, params):
        return True


def _params(**overrides) -> WebDoSParams:
    values = {
        "host_name": "web_2",
        "attacker_device": "client_4_1",
        "observer_device": "client_1_1",
        "probe_url": "http://10.0.2.11/",
    }
    values.update(overrides)
    return WebDoSParams(**values)


@pytest.mark.unit
def test_web_dos_artifact_verify_only() -> None:
    failure = _DeterministicWebDoS()
    params = _params()

    failure.inject_fault(params)
    result = failure.verify_fault(params)

    assert result["verified"] is True
    assert result["details"]["attack_ready"] is True
    assert "degradation_ok" not in result["details"]
    attacker_commands = [
        cmd for host, cmd in failure.runtime.commands if host == "client_4_1"
    ]
    assert any(
        command.count("cache-warmer-") == params.workers
        for command in attacker_commands
    )
    assert any("http://10.0.2.11/" in command for command in attacker_commands)
    assert any(
        f"-c {params.concurrency_per_worker}" in command
        for command in attacker_commands
    )


@pytest.mark.unit
def test_web_dos_rejects_observer_on_attacker() -> None:
    failure = _DeterministicWebDoS()
    params = _params(observer_device="client_4_1")

    try:
        failure.inject_fault(params)
    except ValueError as exc:
        assert "independent" in str(exc)
    else:
        raise AssertionError("expected observer/attacker validation failure")


@pytest.mark.unit
def test_web_dos_requires_an_independent_http_observer_scenario() -> None:
    assert compatible("web_dos_attack", "sdn_l3_clos")
    assert not compatible("web_dos_attack", "p4_dc_gateway")
    assert not compatible("web_dos_attack", "enterprise_branch")
    assert not compatible("web_dos_attack", "llmd_lab")


@pytest.mark.unit
def test_web_dos_probe_path_uses_case_observer_and_url() -> None:
    params = WebDoSParams(
        host_name="webserver0_pod0",
        attacker_device="client_0",
        observer_device="dns_pod0",
        probe_url="http://10.0.1.2/small.bin",
    )

    path = resolve_probe_path("dc_clos", params)

    assert path is not None
    assert path.src_host == "dns_pod0"
    assert path.http_url == "http://10.0.1.2/small.bin"


@pytest.mark.usefixtures("docker_daemon")
@pytest.mark.e2e
class TestWebDoSAttackVerify(IntegrationTestCase):
    """Verify-only path: inject → verify_fault → recover."""

    FAILURE = "web_dos_attack"

    @pytest.mark.parametrize("scenario", WEB_DOS_SCENARIOS)
    def test_inject_verify_restore(self, scenario: str) -> None:
        session_id = None
        failure = None
        parsed = None
        try:
            session_id = self._start_env(scenario, ["-s", "s"])
            self._assert_session_ready(session_id, scenario)

            raw_params = resolve_inject_params(self.FAILURE, scenario, "s", seed=1)
            cls = get_failure_class(self.FAILURE)
            assert cls is not None
            failure = self._failure(cls, session_id=session_id)
            parsed = failure.parse_params(raw_params)

            try:
                failure.inject_fault(parsed)
                verify = failure.verify_fault(parsed)
                assert verify["verified"] is True, verify
                assert (verify.get("details") or {}).get("attack_ready") is True

                recovered = failure.recover_fault(parsed)
                assert recovered["verified"] is True, recovered
            finally:
                if failure is not None and parsed is not None:
                    try:
                        failure.recover_fault(parsed)
                    except Exception:
                        pass
        finally:
            if session_id is not None:
                self._close_session(session_id)


@pytest.mark.usefixtures("docker_daemon")
@pytest.mark.e2e
class TestWebDoSAttackSymptom(IntegrationTestCase):
    """Symptom path: inject → verify_fault → evaluate_symptom → recover."""

    FAILURE = "web_dos_attack"

    @pytest.mark.parametrize("scenario", WEB_DOS_SCENARIOS)
    def test_inject_symptom_restore(self, scenario: str) -> None:
        # The control probe needs a second web server (dc_clos has one at s).
        topo_size = "m" if scenario == "dc_clos" else "s"
        session_id = None
        failure = None
        parsed = None
        try:
            session_id = self._start_env(scenario, ["-s", topo_size])
            self._assert_session_ready(session_id, scenario)

            raw_params = resolve_inject_params(
                self.FAILURE, scenario, topo_size, seed=1
            )
            cls = get_failure_class(self.FAILURE)
            assert cls is not None
            failure = self._failure(cls, session_id=session_id)
            parsed = failure.parse_params(raw_params)

            try:
                baseline_ok, baseline = evaluate_custom_baseline(
                    self.FAILURE, failure, parsed
                )
                assert baseline_ok is True, baseline
                failure.inject_fault(parsed)
                verify = failure.verify_fault(parsed)
                assert verify["verified"] is True, verify

                ok, symptom = evaluate_symptom(
                    failure.runtime,
                    self.FAILURE,
                    parsed,
                    scenario=scenario,
                    instance=failure,
                )
                assert ok is True, symptom
                assert (symptom.get("details") or {}).get("degraded") is True

                recovered = failure.recover_fault(parsed)
                assert recovered["verified"] is True, recovered
            finally:
                if failure is not None and parsed is not None:
                    try:
                        failure.recover_fault(parsed)
                    except Exception:
                        pass
        finally:
            if session_id is not None:
                self._close_session(session_id)
