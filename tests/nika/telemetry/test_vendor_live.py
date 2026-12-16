"""Live Kathara vendor routers: case YAML drives IOS XR and RouterOS telemetry."""

from __future__ import annotations

import time

import pytest

from nika.agents.mcp_config import load_session_mcp_config
from nika.execution.env_start import start_net_env
from nika.mcp.gateway.lifecycle import mcp_gateway_for_session
from nika.net_env.utils.iosxr.common import IMAGE as XRD_IMAGE
from nika.net_env.utils.routeros.common import IMAGE as ROS_IMAGE
from nika.runtime.factory import runtime_for_session
from nika.service.lab.routeros_api import CLI_COMMAND
from nika.utils.session_id import resolve_session_tag
from tests.support.integration_base import IntegrationTestCase
from tests.support.prerequisites import docker_image_available
from tests.support.telemetry import Telemetry, poll

pytestmark = pytest.mark.integration

_PC2 = "10.0.2.11"


class _VendorTelemetryLive(IntegrationTestCase):
    scenario: str
    profile: str
    required_image: str
    image_label: str
    telemetry: tuple[str, ...]
    metric: str
    extra_metrics: tuple[str, ...] = ()
    log_command: str = ""
    version_prefix: str
    routers: tuple[str, ...] = ("spine_1", "spine_2")

    def test_yaml_enables_vendor_telemetry(self) -> None:
        if not docker_image_available(self.required_image):
            pytest.skip(f"{self.image_label} image not available")
        session_id = None
        try:
            session_id = start_net_env(
                self.scenario,
                "s",
                device_profile=self.profile,
                session_tag=resolve_session_tag(context="test"),
                telemetry=self.telemetry,
            )
            session = self._assert_session_ready(session_id, self.scenario)
            params = session.get("scenario_params") or {}
            assert params.get("telemetry") == list(self.telemetry)
            plan = (session.get("metadata") or {}).get("telemetry") or {}
            runtime = runtime_for_session(session)
            prom_versions = plan["kinds"]["prometheus"]["versions"]
            for router in self.routers:
                assert prom_versions[router].startswith(self.version_prefix)
            if "netflow" in self.telemetry:
                netflow_versions = plan["kinds"]["netflow"]["versions"]
                for router in self.routers:
                    if self.version_prefix == "xr-":
                        assert router not in netflow_versions
                    else:
                        assert netflow_versions[router].startswith(self.version_prefix)

            runtime.exec(
                "client_1_1",
                "nohup sh -c 'while true; do "
                f"ping -f -c 400 -W 1 {_PC2} || "
                f"ping -q -c 400 -i 0.01 -W 1 {_PC2}; "
                "done' >/dev/null 2>&1 &",
            )

            with mcp_gateway_for_session(session_id, scenario_name=self.scenario):
                config = load_session_mcp_config(session_id, self.scenario)
                telemetry = Telemetry(config)
                assert "kathara_prometheus_mcp_server" in config

                counters = telemetry.query(
                    "prometheus_query",
                    query=f'{self.metric}{{node="spine_1"}}',
                    limit=50,
                )
                assert counters
                assert any(item["value"] >= 0 for item in counters)
                assert "kathara_syslog_mcp_server" in config
                if self.log_command:
                    runtime.exec("spine_1", self.log_command)

                    logs = poll(
                        time.monotonic() + 30,
                        2,
                        lambda: telemetry.query(
                            "syslog_query", start_time="-180", host="spine_1", limit=50
                        ),
                    )
                    assert logs
                for metric in self.extra_metrics:
                    series = telemetry.query(
                        "prometheus_query",
                        query=f'{metric}{{node="spine_1"}}',
                        limit=50,
                    )
                    assert series, metric

                if "netflow" not in self.telemetry:
                    return
                assert "kathara_netflow_mcp_server" in config

                exporters = poll(time.monotonic() + 60, 10, telemetry.exporters)
            assert exporters is not None
            if exporters:
                assert exporters & set(self.routers)
        finally:
            if session_id:
                self._close_session(session_id)


@pytest.mark.usefixtures("docker_daemon")
class TestRouterOsTelemetryYamlLive(_VendorTelemetryLive):
    """RouterOS Clos YAML: traffic-flow and SSH interface counters."""

    scenario = "dc_clos"
    profile = "routeros"
    required_image = ROS_IMAGE
    image_label = "RouterOS vrnetlab"
    telemetry = ("netflow", "prometheus", "syslog")
    log_command = CLI_COMMAND.format(
        command="/log info message=neighbor-193.10.11.2-Up"
    )
    metric = "routeros_interface_rx_packets"
    extra_metrics = (
        "routeros_interface_up",
        "routeros_interface_rx_errors",
        "routeros_bgp_peer_up",
    )
    version_prefix = "ros-"


@pytest.mark.usefixtures("docker_daemon")
class TestIosXrTelemetryYamlLive(_VendorTelemetryLive):
    """IOS XR Clos YAML: xr_cli interface counters. No IPFIX on XRd CP."""

    scenario = "dc_clos"
    profile = "iosxr"
    required_image = XRD_IMAGE
    image_label = "XRd Control Plane"
    telemetry = ("prometheus", "syslog")
    log_command = "logger -p local7.info -t bgpd neighbor-193.10.11.2-Up || true"
    metric = "xr_interface_in_packets"
    extra_metrics = (
        "xr_interface_up",
        "xr_interface_in_errors",
        "xr_bgp_peer_up",
    )
    version_prefix = "xr-"
