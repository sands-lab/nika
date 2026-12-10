"""Docker live smoke: invoke MCP tools through the real session gateway."""

from __future__ import annotations

import asyncio
import json
import re
import time

import pytest
from langchain_mcp_adapters.client import MultiServerMCPClient

from nika.agents.mcp_config import MCPServerConfig, load_session_mcp_config
from nika.mcp.gateway.lifecycle import mcp_gateway_for_session
from nika.runtime.factory import runtime_for_session
from tests.support.integration_base import IntegrationTestCase
from tests.support.integration_pipeline import tool_text_list
from tests.support.prerequisites import docker_available, docker_image_available
from nika.net_env.utils.kathara.docker_files.docker_images import KATHARA_P4_IMAGE

pytestmark = pytest.mark.integration


def _text(raw: object) -> str:
    return "\n".join(tool_text_list(raw)).strip()


def _assert_ok(name: str, text: str) -> None:
    assert text, f"{name} returned empty output"
    lowered = text.lower()
    for bad in ("traceback", "tool_execution_error", "nika_session_id is not set"):
        assert bad not in lowered, f"{name} looks like an error:\n{text[:800]}"


@pytest.mark.skipif(not docker_available(), reason="Docker not available")
class TestHostPingmeshCaptureMcpLive(IntegrationTestCase):
    """simple_bgp: generic execution, pingmesh, and capture via MCP gateway."""

    def test_core_diagnosis_tools_return_live_evidence(self) -> None:
        session_id = self._start_env("simple_bgp", ["--telemetry", "pingmesh"])
        try:
            self._assert_session_ready(session_id, "simple_bgp")
            servers = [
                "kathara_base_mcp_server",
                "kathara_prometheus_mcp_server",
                "packet_capture_mcp_server",
            ]
            with mcp_gateway_for_session(session_id, scenario_name="simple_bgp"):
                config = MCPServerConfig(session_id=session_id).load_http_config(
                    servers
                )

                async def _run() -> dict[str, str]:
                    client = MultiServerMCPClient(connections=config)
                    tools = {t.name: t for t in await client.get_tools()}
                    assert set(tools) == {
                        "exec_shell",
                        "curl_web_test",
                        "iperf_test",
                        "active_tcp_probe",
                        "prometheus_query",
                        "packet_capture_start",
                        "packet_capture_stop",
                        "packet_capture_inspect",
                    }

                    out: dict[str, str] = {}
                    out["hostname"] = _text(
                        await tools["exec_shell"].ainvoke(
                            {"host_name": "router1", "command": "hostname"}
                        )
                    )
                    out["route"] = _text(
                        await tools["exec_shell"].ainvoke(
                            {
                                "host_name": "router1",
                                "command": "vtysh -c 'show ip route'",
                            }
                        )
                    )
                    out["config"] = _text(
                        await tools["exec_shell"].ainvoke(
                            {
                                "host_name": "router1",
                                "command": "vtysh -c 'show running-config'",
                            }
                        )
                    )
                    out["mesh"] = json.dumps(
                        _tool_rows(
                            "prometheus_query",
                            await tools["prometheus_query"].ainvoke(
                                {"query": "probe_success", "limit": 1}
                            ),
                        )
                    )
                    start = _text(
                        await tools["packet_capture_start"].ainvoke(
                            {
                                "device": "pc1",
                                "interface": "eth0",
                                "capture_filter": "icmp",
                                "max_duration_sec": 10,
                                "max_packets": 20,
                            }
                        )
                    )
                    capture_id = json.loads(start)["capture_id"]
                    try:
                        await asyncio.sleep(0.3)
                        out["ping"] = _text(
                            await tools["exec_shell"].ainvoke(
                                {"host_name": "pc1", "command": "ping -c 2 195.11.14.1"}
                            )
                        )
                    finally:
                        out["capture_stop"] = _text(
                            await tools["packet_capture_stop"].ainvoke(
                                {"capture_id": capture_id}
                            )
                        )
                    out["capture_inspect"] = _text(
                        await tools["packet_capture_inspect"].ainvoke(
                            {"capture_id": capture_id, "view": "summary", "limit": 5}
                        )
                    )
                    server_pid = _text(
                        await tools["exec_shell"].ainvoke(
                            {
                                "host_name": "pc1",
                                "command": "python3 -m http.server 18080 --bind 127.0.0.1 >/tmp/nika-mcp-http.log 2>&1 </dev/null & echo $!",
                            }
                        )
                    ).strip()
                    assert server_pid.isdigit(), server_pid
                    try:
                        await asyncio.sleep(0.2)
                        out["curl"] = _text(
                            await tools["curl_web_test"].ainvoke(
                                {
                                    "host_name": "pc1",
                                    "url": "http://127.0.0.1:18080/",
                                    "times": 2,
                                }
                            )
                        )
                        out["http_status"] = _text(
                            await tools["exec_shell"].ainvoke(
                                {
                                    "host_name": "pc1",
                                    "command": "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18080/",
                                }
                            )
                        )
                        occupied = json.loads(
                            _text(
                                await tools["active_tcp_probe"].ainvoke(
                                    {
                                        "source": "pc2",
                                        "destination": "pc1",
                                        "source_port": 55001,
                                        "destination_port": 18080,
                                        "payload_seed": 42,
                                        "packets": 2,
                                    }
                                )
                            )
                        )
                        assert occupied["status"] == "unavailable", occupied
                        assert "Address already in use" in occupied["listener"]["error"]
                    finally:
                        await tools["exec_shell"].ainvoke(
                            {
                                "host_name": "pc1",
                                "command": f"kill {server_pid} 2>/dev/null || true",
                            }
                        )
                    out["iperf"] = _text(
                        await tools["iperf_test"].ainvoke(
                            {
                                "client_host_name": "pc1",
                                "server_host_name": "pc2",
                                "duration": 1,
                            }
                        )
                    )
                    out["active_probe"] = _text(
                        await tools["active_tcp_probe"].ainvoke(
                            {
                                "source": "pc1",
                                "destination": "pc2",
                                "source_port": 42600,
                                "destination_port": 42601,
                                "payload_seed": 1,
                                "payload_size": 64,
                                "packets": 2,
                            }
                        )
                    )
                    return out

                results = asyncio.run(_run())

            for name, output in results.items():
                _assert_ok(name, output)
            assert "router1" in results["hostname"]
            assert "0% packet loss" in results["ping"]
            assert "Routing entry" in results["route"] or "Codes:" in results["route"]
            assert "router bgp" in results["config"]
            mesh = json.loads(results["mesh"])
            assert isinstance(mesh, list) and mesh
            assert json.loads(results["capture_stop"])["capture_id"]
            assert json.loads(results["capture_inspect"])["total_available"] >= 1
            assert results["curl"].count("namelookup:") == 2
            assert results["http_status"] == "200"
            assert "receiver" in results["iperf"].lower()
            assert re.search(r"acked['\"]?\s*:\s*2", results["active_probe"])
        finally:
            self._close_session(session_id)


@pytest.mark.skipif(not docker_available(), reason="Docker not available")
@pytest.mark.skipif(
    not docker_image_available(KATHARA_P4_IMAGE),
    reason="kathara/p4 image not available",
)
class TestP4McpLive(IntegrationTestCase):
    """p4_dc_fabric: p4rt_exec via MCP gateway."""

    def test_p4rt_exec_returns_live_state(self) -> None:
        session_id = self._start_env("p4_dc_fabric", ["-s", "s"])
        try:
            self._assert_session_ready(session_id, "p4_dc_fabric")
            with mcp_gateway_for_session(session_id, scenario_name="p4_dc_fabric"):
                config = MCPServerConfig(session_id=session_id).load_http_config(
                    ["kathara_bmv2_mcp_server"]
                )

                async def _run() -> str:
                    client = MultiServerMCPClient(connections=config)
                    tools = {t.name: t for t in await client.get_tools()}
                    assert set(tools) == {"p4rt_exec"}
                    read = await tools["p4rt_exec"].ainvoke(
                        {"args": "read --switch leaf_1"}
                    )
                    write = await tools["p4rt_exec"].ainvoke({"args": "apply"})
                    return _text(read), _text(write)

                raw, rejected = asyncio.run(_run())

            _assert_ok("p4rt_exec", raw)
            payload = json.loads(raw)
            assert "switches" in payload or payload.get("ok") is True
            assert rejected.startswith("error:")
        finally:
            self._close_session(session_id)


@pytest.mark.skipif(not docker_available(), reason="Docker not available")
@pytest.mark.skipif(
    not docker_image_available(KATHARA_P4_IMAGE),
    reason="kathara/p4 image not available",
)
class TestTelemetryMcpLive(IntegrationTestCase):
    """p4_dc_gateway: query packet traces produced by live fabric traffic."""

    def test_int_query_telemetry_returns_observed_hops(self) -> None:
        from nika.net_env.p4_dc_gateway.topology_model import build_gateway_fabric_model

        model = build_gateway_fabric_model("s")
        session_id = self._start_env("p4_dc_gateway", ["-s", "s"])
        try:
            self._assert_session_ready(session_id, "p4_dc_gateway")
            with mcp_gateway_for_session(session_id, scenario_name="p4_dc_gateway"):
                config = MCPServerConfig(session_id=session_id).load_http_config(
                    ["kathara_telemetry_mcp_server", "kathara_base_mcp_server"]
                )

                async def _run() -> list[dict]:
                    client = MultiServerMCPClient(connections=config)
                    tools = {t.name: t for t in await client.get_tools()}
                    assert "int_query_telemetry" in tools and "exec_shell" in tools
                    probe = await tools["exec_shell"].ainvoke(
                        {
                            "host_name": model.clients[0].name,
                            "command": f"nc -z -w 1 {model.services[0].ip} 80 || true",
                        }
                    )
                    assert "tool_execution_error" not in _text(probe).lower()
                    for _ in range(5):
                        end_time = str(time.time())
                        offset = 0
                        rows = []
                        for _page in range(10):
                            result = await tools["int_query_telemetry"].ainvoke(
                                {
                                    "start_time": "0",
                                    "end_time": end_time,
                                    "limit": 100,
                                    "offset": offset,
                                }
                            )
                            page = json.loads(_text(result))
                            assert page["offset"] == offset
                            rows.extend(page["records"])
                            if any(
                                row.get("trace_complete") and row.get("hop_sequence")
                                for row in rows
                            ):
                                return rows
                            next_offset = page["next_offset"]
                            if next_offset is None:
                                break
                            assert next_offset > offset
                            offset = next_offset
                        await asyncio.sleep(1)
                    return []

                traces = asyncio.run(_run())

            assert traces
            assert any(
                row.get("trace_complete") and row.get("hop_sequence") for row in traces
            )
        finally:
            self._close_session(session_id)


def _tool_rows(name: str, raw: object) -> list[dict]:
    rows: list[dict] = []
    for text in tool_text_list(raw):
        _assert_ok(name, text)
        item = json.loads(text)
        rows.extend(
            item["rows"]
            if isinstance(item, dict) and "rows" in item
            else item
            if isinstance(item, list)
            else [item]
        )
    return rows


@pytest.mark.skipif(not docker_available(), reason="Docker not available")
class TestNetflowMcpLive(IntegrationTestCase):
    """isp_abilene + telemetry netflow: IPFIX records show the path and a reroute."""

    SCENARIO = "isp_abilene"
    # pc_chinng -> pc_iplsng crosses the direct chinng-iplsng link (chinng eth0).
    SRC, DST_IP = "pc_chinng", "10.254.0.22"
    FLOW_FILTER = "src ip 10.254.0.10 and dst ip 10.254.0.22"

    def test_flow_top_talkers_shows_reroute_after_link_down(self) -> None:
        session_id = self._start_env(self.SCENARIO, ["--telemetry", "netflow"])
        try:
            row = self._assert_session_ready(session_id, self.SCENARIO)
            runtime = runtime_for_session(row)
            # A ping loop survives the unreachable window while IS-IS reconverges.
            runtime.exec(
                self.SRC,
                "nohup sh -c 'while true; do ping -q -c 5 -i 0.2 -W 1 "
                f"{self.DST_IP}; done' >/dev/null 2>&1 &",
            )
            with mcp_gateway_for_session(session_id, scenario_name=self.SCENARIO):
                # Selected from the session's telemetry, not from scenario tags.
                config = load_session_mcp_config(session_id, self.SCENARIO)
                assert "kathara_netflow_mcp_server" in config

                async def _query(
                    tool_name: str = "flow_top_talkers", **args
                ) -> list[dict]:
                    client = MultiServerMCPClient(connections=config)
                    tools = {t.name: t for t in await client.get_tools()}
                    return _tool_rows(
                        tool_name,
                        await tools[tool_name].ainvoke(args),
                    )

                def _exporters(start_time: str) -> set[str]:
                    rows = asyncio.run(
                        _query(
                            start_time=start_time,
                            filter=self.FLOW_FILTER,
                            aggregate_by=["router"],
                        )
                    )
                    return {row["exporter"] for row in rows}

                before: set[str] = set()
                deadline = time.monotonic() + 120
                while before != {"chinng", "iplsng"} and time.monotonic() < deadline:
                    time.sleep(10)
                    before = _exporters("-60")
                assert before == {"chinng", "iplsng"}

                # NetFlow alone starts Prometheus and serves the flow range tools.
                assert "kathara_prometheus_mcp_server" in config
                timeline = []
                deadline = time.monotonic() + 60
                while not timeline and time.monotonic() < deadline:
                    timeline = asyncio.run(
                        _query(tool_name="flow_timeline", start_time="-120", limit=5)
                    )
                    if not timeline:
                        time.sleep(5)
                assert timeline and all(row["values"] for row in timeline)
                load = asyncio.run(_query(tool_name="flow_current_load", limit=5))
                assert load and all(row["node"] and row["current"] >= 0 for row in load)

                # Records carry the healthy interface table: iplsng receives the
                # flow on the interface that faces chinng's eth0.
                records = asyncio.run(
                    _query(
                        tool_name="flow_records",
                        start_time="-120",
                        exporter="iplsng",
                        filter=self.FLOW_FILTER,
                        limit=5,
                    )
                )
                assert records
                assert all(row["in_if_name"] for row in records)
                assert all("chinng:eth0" in row["link_peers"] for row in records)
                assert all(isinstance(row["dscp"], int) for row in records)
                conversations = asyncio.run(
                    _query(
                        tool_name="flow_conversations",
                        start_time="-120",
                        exporter="iplsng",
                        limit=5,
                    )
                )
                assert conversations and "reverse_packets" in conversations[0]
                coverage = {
                    row["node"]: row
                    for row in asyncio.run(_query(tool_name="flow_coverage", limit=50))
                }
                assert coverage["iplsng"]["supported"]
                assert coverage["iplsng"]["newest_record"]
                (raw,) = asyncio.run(
                    _query(tool_name="nfdump", args=["-c", "5", self.FLOW_FILTER])
                )
                assert raw["text"].strip() and "iplsng" in raw["exporters"]

                self._inject_failure(
                    "link_down",
                    {"host_name": "chinng", "intf_name": "eth0"},
                    session_id=session_id,
                )
                window_start = str(time.time() + 20)
                # Exporters' records land a few seconds apart, so wait for them all.
                rerouted = {"chinng", "nycmng", "iplsng"}
                after: set[str] = set()
                deadline = time.monotonic() + 180
                while not rerouted <= after and time.monotonic() < deadline:
                    time.sleep(10)
                    after = _exporters(window_start)
                # The link went down, but the interface map stays the healthy one.
                stale = asyncio.run(
                    _query(
                        tool_name="flow_records",
                        start_time="-300",
                        exporter="iplsng",
                        filter=self.FLOW_FILTER,
                        limit=50,
                    )
                )
                assert any("chinng:eth0" in row["link_peers"] for row in stale)
            assert rerouted <= after
        finally:
            self._close_session(session_id)


@pytest.mark.skipif(not docker_available(), reason="Docker not available")
class TestPrometheusMcpLive(IntegrationTestCase):
    """isp_abilene + telemetry prometheus: metrics show a link going down."""

    SCENARIO = "isp_abilene"
    LINK_UP = 'node_network_up{node="chinng",device="eth0"}'

    def test_prometheus_query_shows_link_down(self) -> None:
        session_id = self._start_env(self.SCENARIO, ["--telemetry", "prometheus"])
        try:
            self._assert_session_ready(session_id, self.SCENARIO)
            with mcp_gateway_for_session(session_id, scenario_name=self.SCENARIO):
                # Selected from the session's telemetry, not from scenario tags.
                config = load_session_mcp_config(session_id, self.SCENARIO)
                assert "kathara_prometheus_mcp_server" in config
                assert "kathara_netflow_mcp_server" not in config

                async def _query(**args) -> list[dict]:
                    client = MultiServerMCPClient(connections=config)
                    tools = {t.name: t for t in await client.get_tools()}
                    raw = await tools["prometheus_query"].ainvoke(args)
                    return _tool_rows("prometheus_query", raw)

                # A counter is there from the first scrape; rate() needs two.
                routers = asyncio.run(
                    _query(
                        query='node_network_receive_bytes_total{device="eth0"}',
                        limit=100,
                    )
                )
                assert {"chinng", "iplsng", "nycmng"} <= {r["node"] for r in routers}
                assert [
                    r["value"] for r in asyncio.run(_query(query=self.LINK_UP))
                ] == [1.0]

                self._inject_failure(
                    "link_down",
                    {"host_name": "chinng", "intf_name": "eth0"},
                    session_id=session_id,
                )
                state: list[float] = []
                deadline = time.monotonic() + 60
                while state != [0.0] and time.monotonic() < deadline:
                    time.sleep(5)
                    state = [
                        r["value"] for r in asyncio.run(_query(query=self.LINK_UP))
                    ]
            assert state == [0.0]
        finally:
            self._close_session(session_id)
