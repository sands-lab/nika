"""E2E: multi-fault injection through the production inject workflow."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nika.utils.session_store import SessionStore
from nika.workflows.benchmark.inject_resolve import resolve_multi_inject_params
from tests.support.integration_base import IntegrationTestCase

pytestmark = pytest.mark.e2e

MULTI_CASES = [
    (
        "dc_clos",
        "s",
        ["mtu_mismatch", "icmp_frag_needed_filter_misconfiguration"],
        None,
    ),
    ("dc_clos", "s", ["link_down", "host_missing_ip"], None),
    (
        "isp_abilene",
        "",
        ["bgp_acl_block", "bgp_asn_misconfig"],
        {"igp": "ospf", "bgp_mode": "ebgp"},
    ),
    (
        "campus_lan",
        "s",
        ["dns_record_error", "host_incorrect_gateway"],
        None,
    ),
]


@pytest.mark.usefixtures("docker_daemon")
class TestMultiFaultInjectWorkflow(IntegrationTestCase):
    @pytest.mark.parametrize(
        ("scenario", "topo_size", "failures", "deploy_options"),
        MULTI_CASES,
    )
    def test_inject_verify_ground_truth(
        self,
        scenario: str,
        topo_size: str,
        failures: list[str],
        deploy_options: dict[str, str] | None,
    ) -> None:
        params = resolve_multi_inject_params(
            failures,
            scenario,
            topo_size,
            seed=42,
            deploy_options=deploy_options,
        )
        env_args = ["-s", topo_size] if topo_size else []
        if deploy_options:
            env_args.extend(
                [
                    "--igp",
                    deploy_options["igp"],
                    "--bgp-mode",
                    deploy_options["bgp_mode"],
                ]
            )
        session_id = None
        try:
            session_id = self._start_env(scenario, env_args)
            self._assert_session_ready(session_id, scenario)
            if scenario.startswith("isp_"):
                import time

                time.sleep(35)
            self._inject_multi_failure(failures, params, session_id=session_id)
            self._assert_failure_injected(failures, session_id=session_id)
            row = SessionStore().get_session(session_id)
            gt = json.loads(
                (Path(row["session_dir"]) / "ground_truth.json").read_text()
            )
            # A failure may label several resources.
            assert {rc["fault_type"] for rc in gt["root_causes"]} == set(failures)
        finally:
            if session_id is not None:
                self._close_session(session_id)
