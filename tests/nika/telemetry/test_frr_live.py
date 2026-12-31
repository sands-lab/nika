"""Live Kathara FRR dc_clos: node_exporter plus BGP summary in Prometheus."""

from __future__ import annotations

import time

import pytest

from nika.agents.mcp_config import load_session_mcp_config
from nika.execution.env_start import start_net_env
from nika.mcp.gateway.lifecycle import mcp_gateway_for_session
from nika.runtime.factory import runtime_for_session
from nika.utils.session_id import resolve_session_tag
from tests.support.integration_base import IntegrationTestCase
from tests.support.telemetry import Telemetry

pytestmark = pytest.mark.integration

_LEAF = "leaf_1"


@pytest.mark.usefixtures("docker_daemon")
class TestDcClosFrrTelemetryYamlLive(IntegrationTestCase):
    """dc_clos s YAML: kernel interface series and FRR BGP peer gauges."""

    scenario = "dc_clos"
    telemetry = ("netflow", "prometheus", "syslog", "pingmesh")

    def test_yaml_enables_frr_interface_and_bgp_metrics(self) -> None:
        session_id = None
        try:
            session_id = start_net_env(
                self.scenario,
                "s",
                session_tag=resolve_session_tag(context="test"),
                telemetry=self.telemetry,
            )
            session = self._assert_session_ready(session_id, self.scenario)
            plan = (session.get("metadata") or {}).get("telemetry") or {}
            runtime = runtime_for_session(session)
            assert _LEAF in plan["kinds"]["prometheus"]["versions"]
            assert _LEAF in plan["kinds"]["netflow"]["versions"]

            with mcp_gateway_for_session(session_id, scenario_name=self.scenario):
                config = load_session_mcp_config(session_id, self.scenario)
                telemetry = Telemetry(config)
                assert "kathara_prometheus_mcp_server" in config
                assert "kathara_netflow_mcp_server" in config
                assert "kathara_syslog_mcp_server" in config

                ifaces = telemetry.query(
                    "prometheus_query",
                    query=f'node_network_receive_packets_total{{node="{_LEAF}"}}',
                    limit=50,
                )
                assert ifaces
                bgp = telemetry.query(
                    "prometheus_query",
                    query=f'frr_bgp_peer_up{{node="{_LEAF}"}}',
                    limit=50,
                )
                assert bgp
                assert any(item["value"] in {0, 1} for item in bgp)
                mesh = telemetry.query("prometheus_query", query="count(probe_success)")
                assert mesh and mesh[0]["value"] > 0

                runtime.exec(
                    _LEAF,
                    "logger -p local7.info -t bgpd 'neighbor 10.0.0.2 Up'",
                )

                deadline = time.monotonic() + 30
                logs: list[dict] = []
                while time.monotonic() < deadline:
                    logs = telemetry.query(
                        "syslog_query",
                        start_time="-180",
                        host=_LEAF,
                        contains="neighbor",
                        limit=50,
                    )
                    if logs:
                        break
                    time.sleep(2)
                assert logs
        finally:
            if session_id:
                self._close_session(session_id)
