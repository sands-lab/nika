"""Parametrized failure inject → verify → symptom → recover E2E tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.support.ci_depth import artifact_verify_only
from tests.support.failure_catalog import (
    FAILURE_CASES,
    FailureE2ECase,
)
from tests.support.failure_e2e import require_failure_prerequisites, run_failure_case
from tests.support.integration_base import IntegrationTestCase

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.nightly,
    pytest.mark.usefixtures("docker_daemon"),
]


def _case_id(case: FailureE2ECase) -> str:
    parts = [case.failure, case.scenario]
    if profile := case.licensed_profile:
        parts.append(profile)
    if "--backend" in case.env_run_args:
        parts.append(case.env_run_args[case.env_run_args.index("--backend") + 1])
        if "--bgp-mode" in case.env_run_args:
            parts.append(case.env_run_args[case.env_run_args.index("--bgp-mode") + 1])
    if case.inject_seed != 1:
        parts.append(f"seed{case.inject_seed}")
    if case.topo_size not in ("", "s"):
        parts.append(f"topo-{case.topo_size}")
    return "-".join(parts)


@pytest.mark.parametrize("case", FAILURE_CASES, ids=_case_id)
class TestFailureE2E:
    def test_inject_verify_symptom_recover(
        self, case: FailureE2ECase, record_property: Callable[[str, object], None]
    ) -> None:
        attempts: list[str] = []
        cleanup_errors: list[str] = []
        timings: dict[str, float] = {}
        try:
            run_failure_case(
                case,
                stage_seconds=timings,
                startup_attempts=attempts,
                cleanup_errors=cleanup_errors,
            )
        finally:
            # JUnit properties let Nightly reports show slow stages and hidden redeploys.
            record_property("stage_seconds", json.dumps(timings, sort_keys=True))
            record_property("startup_attempts", json.dumps(attempts))
            record_property("cleanup_errors", json.dumps(cleanup_errors))


class TestLatentBackupE2E(IntegrationTestCase):
    @pytest.mark.parametrize(
        "profile",
        ["frr", "routeros"],
        ids=lambda p: f"latent-backup-enterprise_branch-{p}",
    )
    def test_primary_failure_exposes_standby(self, profile):
        from tests.support.latent_backup_e2e import run_latent_backup_e2e

        case = FailureE2ECase(
            failure="wireguard_peer_key_misconfiguration",
            scenario="enterprise_branch",
            env_run_args=("--device-profile", profile) if profile != "frr" else (),
        )
        require_failure_prerequisites(case)
        run_latent_backup_e2e(self, profile)


@pytest.mark.parametrize("profile", ("frr", "routeros"))
@pytest.mark.parametrize(
    "failure,params",
    (
        (
            "wireguard_peer_key_misconfiguration",
            {"host_name": "br1_edge", "intf_name": "wg_hq"},
        ),
        (
            "wireguard_allowed_ips_misconfiguration",
            {
                "host_name": "br1_edge",
                "intf_name": "wg_hq",
                "target_prefix": "10.0.20.0/24",
            },
        ),
        (
            "vrf_dscp_remarking",
            {
                "host_name": "hq_edge",
                "intf_name": "wg_br1",
                "src_host": "hq_corp_pc",
                "dst_host": "br1_corp_pc",
            },
        ),
    ),
    ids=("wireguard_peer_key", "wireguard_allowed_ips", "vrf_dscp_remarking"),
)
class TestEnterpriseOracleE2E(IntegrationTestCase):
    def test_oracle_confirms_site_edge_fault(self, profile, failure, params):
        if profile == "frr" and artifact_verify_only():
            pytest.skip("Covered by benchmark-failures under artifact Nightly")
        from nika.workflows.eval.session import run_eval_metrics

        args = ("-s", "s") + (("--device-profile", profile) if profile != "frr" else ())
        case = FailureE2ECase(failure, "enterprise_branch", env_run_args=args)
        require_failure_prerequisites(case)
        session_id = None
        try:
            session_id = self._start_env(case.scenario, list(args))
            self._assert_session_ready(session_id, case.scenario)
            self._inject_failure(failure, params, session_id=session_id)
            self._run_agent(agent_type="oracle", session_id=session_id)
            result_dir = Path(self._session_row(session_id)["session_dir"])
            oracle = json.loads((result_dir / "oracle.json").read_text())
            assert oracle["solved"] is True, oracle
        finally:
            if session_id is not None:
                self._close_session(session_id)
        run_eval_metrics(session_id=session_id)
        metrics = json.loads((result_dir / "eval_metrics.json").read_text())
        assert metrics["detection_score"] == 1.0, metrics
        assert metrics["rca_accuracy"] == 1.0, metrics
        assert metrics["rca_f1"] == 1.0, metrics
