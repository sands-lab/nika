"""Docker e2e: Abilene eBGP RPKI-invalid route leak (Kathara + FRR + Routinator)."""

from __future__ import annotations

import json
import time

import pytest

from nika.net_env.isp.bgp import compile_bgp_plan
from nika.net_env.routing.igp import IgpConfig, compile_routing_plan
from nika.service.kathara import KatharaFRRAPI
from nika.service.kathara.base_api import KatharaBaseAPI
from tests.nika.failures.bgp_agent import BgpAgentCase
from tests.support.integration_base import IntegrationTestCase
from tests.support.integration_pipeline import (
    deepseek_api_key_available,
    load_test_env,
)

pytestmark = pytest.mark.e2e

load_test_env()

FAILURE = "bgp_rpki_invalid_route_leak"
ENV_ARGS: list[str] = []


def _rpki_roles() -> dict[str, str]:
    isp_plan = compile_routing_plan(IgpConfig(topology="abilene", igp="ospf"))
    bgp = compile_bgp_plan(isp_plan, "ebgp", rpki=True)
    assert bgp is not None and bgp.inventory.get("rpki")
    return {
        "leaker": str(bgp.inventory["leaker_device"]),
        "rov": str(bgp.inventory["rov_observer"]),
        "non_rov": str(bgp.inventory["non_rov_observer"]),
        "leaker_asn": str(bgp.inventory["leaker_asn"]),
    }


@pytest.mark.usefixtures("docker_daemon")
class TestBGPRPKIInvalidRouteLeakE2E(IntegrationTestCase):
    """Deploy Abilene eBGP, inject leak, verify observer divergence."""

    def test_rpki_invalid_route_leak_cycle(self) -> None:
        roles = _rpki_roles()
        params = {"host_name": roles["leaker"]}

        session_id = self._start_env("isp_abilene_ebgp_rpki", ENV_ARGS)
        try:
            self._assert_session_ready(session_id, "isp_abilene_ebgp_rpki")
            row = self._session_row(session_id)
            lab_name = row["lab_name"]

            time.sleep(30)
            self._inject_failure(FAILURE, params, session_id=session_id)
            self._assert_failure_injected(FAILURE, session_id=session_id)

            time.sleep(15)
            frr = KatharaFRRAPI(lab_name=lab_name)
            base = KatharaBaseAPI(lab_name=lab_name)

            summary = frr.frr_get_routing_state(roles["leaker"])
            assert summary.strip()

            routes_non_rov = frr.frr_get_routing_state(
                roles["non_rov"], prefix="203.0.113.0/24"
            )
            assert "203.0.113" in routes_non_rov
            assert roles["leaker_asn"] in routes_non_rov

            # ROV may keep the legitimate origin's route, validated as such;
            # it must never prefer the leak.
            rib_rov = json.loads(
                frr.exec_cmd(
                    roles["rov"],
                    "vtysh -c 'show bgp ipv4 unicast 203.0.113.0/24 json'",
                )
            )
            best_rov = [
                path
                for path in rib_rov.get("paths", [])
                if path.get("bestpath", {}).get("overall")
            ]
            for path in best_rov:
                assert roles["leaker_asn"] not in path["aspath"]["string"].split()
                assert path.get("rpkiValidationState") == "valid", path

            rpki = frr.frr_get_rpki_status(roles["rov"], prefix="203.0.113.0/24")
            assert rpki.strip()
            assert "Unknown command" not in rpki, rpki
            tr = base.traceroute(roles["non_rov"], "203.0.113.1")
            assert tr is not None
        finally:
            self._close_session(session_id)


@pytest.mark.live
@pytest.mark.usefixtures("docker_daemon")
@pytest.mark.skipif(
    not deepseek_api_key_available(),
    reason="DEEPSEEK_API_KEY required for RPKI agent e2e",
)
class TestBGPRPKIInvalidRouteLeakAgentDeepseek(BgpAgentCase):
    def test_agent_identifies_the_leaker(self):
        def check_tools(messages, tools):
            assert any(
                "frr_get_rpki_status" in name or "exec_shell" in name for name in tools
            ), tools
            errors = [entry for entry in messages if entry.get("event") == "tool_error"]
            assert not errors, (
                f"MCP tool errors during diagnosis/submission: {errors[:5]}"
            )

        leaker = _rpki_roles()["leaker"]
        metrics = self.diagnose(
            "isp_abilene_ebgp_rpki",
            ENV_ARGS,
            settle=30,
            failure=FAILURE,
            params={"host_name": leaker},
            nodes={leaker},
            check_tools=check_tools,
        )
        assert metrics.get("localization_accuracy", 0) >= 1.0
        assert metrics.get("rca_accuracy", 0) >= 1.0
