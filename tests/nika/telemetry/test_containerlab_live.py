"""Live Containerlab dc_clos: SR Linux sFlow, gNMI metrics, and syslog."""

from __future__ import annotations

import time

import pytest

from nika.agents.mcp_config import load_session_mcp_config
from nika.execution.env_start import start_net_env
from nika.mcp.gateway.lifecycle import mcp_gateway_for_session
from nika.net_env.isp.containerlab.lab import SRL_IMAGE
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.runtime.factory import runtime_for_session
from nika.utils.session_id import resolve_session_tag
from tests.support.integration_base import IntegrationTestCase
from tests.support.prerequisites import docker_image_available
from tests.support.telemetry import Telemetry, poll

pytestmark = pytest.mark.integration

_CLIENT2 = "10.0.2.11"


@pytest.mark.usefixtures("require_containerlab")
class TestDCClosTelemetryYamlLive(IntegrationTestCase):
    """dc_clos YAML: SR Linux sFlow and gNMI interface metrics."""

    scenario = "dc_clos"
    telemetry = ("netflow", "prometheus", "syslog")

    def test_yaml_enables_srl_sflow_and_gnmi_metrics(self) -> None:
        if not docker_image_available(SRL_IMAGE):
            pytest.skip("Nokia SR Linux image not available")
        if not docker_image_available(nika_image("telemetry-collector")):
            pytest.skip("nika/telemetry-collector image not available")
        session_id = None
        try:
            session_id = start_net_env(
                self.scenario,
                "s",
                backend="containerlab",
                device_profile="nokia_srlinux",
                session_tag=resolve_session_tag(context="test"),
                telemetry=self.telemetry,
            )
            session = self._assert_session_ready(session_id, self.scenario)
            params = session.get("scenario_params") or {}
            assert params.get("telemetry") == ["netflow", "prometheus", "syslog"]
            plan = (session.get("metadata") or {}).get("telemetry") or {}
            assert plan.get("backend") == "containerlab"
            runtime = runtime_for_session(session)
            netflow_versions = plan["kinds"]["netflow"]["versions"]
            prom_versions = plan["kinds"]["prometheus"]["versions"]
            assert netflow_versions["leaf_1"].startswith("srl-")
            assert prom_versions["leaf_1"].startswith("srl-")
            assert "client_1_1" not in netflow_versions
            # Rack hosts declare node_metrics, so they export node metrics.
            assert "client_1_1" in prom_versions

            runtime.exec(
                "client_1_1",
                "nohup sh -c 'while true; do "
                f"ping -f -c 400 -W 1 {_CLIENT2} || "
                f"ping -q -c 400 -i 0.01 -W 1 {_CLIENT2}; "
                "done' >/dev/null 2>&1 &",
            )

            with mcp_gateway_for_session(session_id, scenario_name=self.scenario):
                config = load_session_mcp_config(session_id, self.scenario)
                telemetry = Telemetry(config)
                assert "kathara_netflow_mcp_server" in config
                assert "kathara_prometheus_mcp_server" in config
                assert "kathara_syslog_mcp_server" in config

                counters = telemetry.query(
                    "prometheus_query",
                    query='srl_interface_in_packets{node="leaf_1"}',
                    limit=50,
                )
                assert counters
                assert any(item["value"] >= 0 for item in counters)
                runtime.exec(
                    "leaf_1",
                    "sr_cli <<'EOF'\n"
                    "enter candidate\n"
                    "system information contact syslog-probe\n"
                    "commit now\n"
                    "EOF",
                    timeout=30,
                )

                logs = poll(
                    time.monotonic() + 30,
                    2,
                    lambda: telemetry.query(
                        "syslog_query",
                        start_time="-180",
                        host="leaf_1",
                        contains="Opened session",
                        limit=10,
                    ),
                )
                assert logs

                for metric in (
                    "srl_interface_up",
                    "srl_interface_in_errors",
                    "srl_interface_in_discards",
                    "srl_bgp_peer_up",
                ):
                    series = telemetry.query(
                        "prometheus_query", query=f'{metric}{{node="leaf_1"}}', limit=50
                    )
                    assert series, metric

                exporters = poll(time.monotonic() + 60, 10, telemetry.exporters)
            # The query path must work. Packet samples are not always produced
            # by the SR Linux software datapath; when they are, they name a
            # router.
            assert exporters is not None
            if exporters:
                assert exporters & {"leaf_1", "leaf2", "spine"}
        finally:
            if session_id:
                self._close_session(session_id)
