"""Docker e2e: Optus-inspired BGP maximum-prefix exceeded (Kathara + FRR)."""

from __future__ import annotations

import json
import time

import pytest

from nika.failures.registry import get_failure_class
from nika.net_env.isp.bgp import compile_bgp_plan
from nika.net_env.isp.igp import IspConfig, compile_isp_plan
from nika.net_env.isp.inject_targets import isp_inject_params
from nika.service.kathara import KatharaFRRAPI
from tests.nika.failures.bgp_agent import BgpAgentCase
from tests.nika.workflows.integration import pipeline_case
from tests.support.integration_base import IntegrationTestCase
from tests.support.integration_pipeline import (
    deepseek_api_key_available,
    load_test_env,
)

pytestmark = pytest.mark.e2e

load_test_env()

FAILURE = "bgp_max_prefix_exceeded"
ENV_ARGS = ["--igp", "ospf", "--bgp-mode", "ebgp"]


def _inject_params(topology: str = "abilene") -> dict[str, str]:
    isp_plan = compile_isp_plan(IspConfig(topology=topology, igp="ospf"))
    bgp = compile_bgp_plan(isp_plan, "ebgp")
    assert bgp is not None
    return isp_inject_params(FAILURE, isp_plan.inventory, bgp.inventory)


def _abilene_nodes() -> frozenset[str]:
    isp_plan = compile_isp_plan(IspConfig(topology="abilene", igp="ospf"))
    routers = sorted(str(n["device"]) for n in isp_plan.inventory["nodes"])
    # Edge stubs are always attached for ISP Kathara labs.
    stubs = [f"pc_{r}" for r in routers]
    # Plain eBGP plans also declare the customer site that max-prefix strands.
    bgp = compile_bgp_plan(isp_plan, "ebgp")
    assert bgp is not None and bgp.customer_site is not None
    return frozenset([*routers, *stubs, bgp.customer_site.host_name])


@pytest.mark.usefixtures("docker_daemon")
class TestBGPMaxPrefixExceededE2E(IntegrationTestCase):
    """Healthy → inject → verify → recover on isp_geant (isp_abilene is in failure_catalog)."""

    def test_healthy_inject_recover_cycle(self) -> None:
        scenario, topology = "isp_geant", "geant"
        params = _inject_params(topology)
        assert params["receiver_name"]
        assert params["peer_name"]
        assert params["neighbor_ip"]

        session_id = self._start_env(scenario, ENV_ARGS)
        try:
            self._assert_session_ready(session_id, scenario)
            row = self._session_row(session_id)
            lab_name = row["lab_name"]
            time.sleep(35)

            frr = KatharaFRRAPI(lab_name=lab_name)
            receiver = params["receiver_name"]
            neighbor_ip = params["neighbor_ip"]

            healthy = frr.frr_get_routing_state(receiver, neighbor=neighbor_ip)
            assert "bgp state = established" in healthy.lower()
            assert f"neighbor {neighbor_ip} maximum-prefix" not in healthy.lower()

            self._inject_failure(FAILURE, params, session_id=session_id)
            self._assert_failure_injected(FAILURE, session_id=session_id)

            time.sleep(5)
            broken = frr.frr_get_routing_state(receiver, neighbor=neighbor_ip)
            assert "bgp state = established" not in broken.lower()
            evidence_blob = broken.lower()
            assert any(
                token in evidence_blob
                for token in (
                    "maximum-prefix",
                    "maximum prefix",
                    "prefix limit",
                    "prefix count",
                    "maxpfx",
                    "idle",
                    "active",
                    "connect",
                )
            ), broken[:1200]

            cls = get_failure_class(FAILURE)
            assert cls is not None
            failure = self._failure(cls, session_id=session_id)
            parsed = failure.parse_params(params)
            recovered = failure.recover_fault(parsed)
            assert recovered["verified"], recovered

            time.sleep(10)
            restored = frr.frr_get_routing_state(receiver, neighbor=neighbor_ip)
            assert "bgp state = established" in restored.lower()
            # Flood prefixes should be gone after recover.
            rib = frr.frr_get_routing_state(receiver, prefix="198.19.0.0/24")
            assert "198.19.0.0" not in rib or "Network not in table" in rib
        finally:
            self._close_session(session_id)


@pytest.mark.live
@pytest.mark.usefixtures("docker_daemon")
@pytest.mark.skipif(
    not deepseek_api_key_available(),
    reason="DEEPSEEK_API_KEY required for max-prefix agent e2e",
)
class TestBGPMaxPrefixExceededAgentDeepseek(BgpAgentCase):
    def test_agent_identifies_affected_peer(self):
        def check_tools(messages, tools):
            assert any("exec_shell" in name for name in tools), tools
            assert any(
                entry["phase"] == "diagnosis"
                and "exec_shell" in (text := json.dumps(entry))
                and "vtysh" in text
                for entry in messages
            ), f"diagnosis must inspect FRR through exec_shell, saw {sorted(tools)}"

        params = _inject_params()
        self.diagnose(
            "isp_abilene",
            ENV_ARGS,
            settle=35,
            failure=FAILURE,
            params=params,
            nodes={params["receiver_name"], params["peer_name"]},
            check_tools=check_tools,
        )


@pytest.mark.usefixtures("docker_daemon")
class KatharaBGPMaxPrefixPipelineIntegrationTest(pipeline_case.PipelineCaseBase):
    """env → inject → MCP → mock agent → close → metrics for max-prefix."""

    SCENARIO = "isp_abilene"
    BACKEND = "kathara"
    ENV_RUN_ARGS = ENV_ARGS
    FAILURE = FAILURE
    INJECT_PARAMS = _inject_params()
    EXPECTED_NODES = _abilene_nodes()
    EXEC_PROBE_HOST = INJECT_PARAMS["receiver_name"]
    SUBMIT_FAULTY_DEVICES = [
        INJECT_PARAMS["receiver_name"],
        INJECT_PARAMS["peer_name"],
    ]
    ROOT_CAUSE_CATEGORY = "routing_control_plane"
    IMAGE_SUBSTRING = None
    DIAGNOSIS_MCP_SERVERS = [
        "kathara_base_mcp_server",
    ]

    async def _extra_diagnosis_mcp_checks(self, tools: dict) -> dict[str, str]:
        assert "exec_shell" in tools
        out = await tools["exec_shell"].ainvoke(
            {
                "host_name": self.INJECT_PARAMS["receiver_name"],
                "command": f"vtysh -c 'show bgp neighbors {self.INJECT_PARAMS['neighbor_ip']}'",
            }
        )
        return {"exec_shell": str(out)}
