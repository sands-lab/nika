"""Real gateway calls through vendor-specific CLI access paths."""

from __future__ import annotations

import asyncio

import pytest
from langchain_mcp_adapters.client import MultiServerMCPClient
from mcp.shared.exceptions import McpError

from nika.agents.mcp_config import MCPServerConfig
from nika.mcp.gateway.lifecycle import mcp_gateway_for_session
from tests.support.integration_base import IntegrationTestCase
from tests.support.integration_pipeline import tool_text_list
from tests.support.prerequisites import commands_available, docker_image_available

pytestmark = [pytest.mark.integration, pytest.mark.nightly]

_VENDOR_IMAGES: dict[str, tuple[str, str]] = {
    "iosxr_simple_bgp": ("ios-xr/xrd-control-plane:26.2.1", "IOS-XR"),
    "routeros_simple_bgp": ("vrnetlab/mikrotik_routeros:7.21.5", "RouterOS"),
}


@pytest.mark.usefixtures("docker_daemon")
class TestVendorMcpLive(IntegrationTestCase):
    @pytest.mark.parametrize(
        ("scenario", "server", "tool", "node", "command", "extra_args"),
        [
            pytest.param(
                "iosxr_simple_bgp",
                "kathara_iosxr_mcp_server",
                "iosxr_exec",
                "router1",
                "show version",
                None,
                id="iosxr",
            ),
            pytest.param(
                "routeros_simple_bgp",
                "kathara_routeros_mcp_server",
                "routeros_exec",
                "router1",
                "/system resource print",
                None,
                id="routeros",
            ),
            pytest.param(
                "min3clos",
                "containerlab_srl_mcp_server",
                "srl_exec_cli",
                "leaf1",
                "show version",
                None,
                id="srlinux",
            ),
        ],
    )
    def test_vendor_cli_returns_live_state(
        self,
        scenario: str,
        server: str,
        tool: str,
        node: str,
        command: str,
        extra_args: list[str] | None,
    ) -> None:
        if scenario == "min3clos" and not commands_available("clab", "gnmic"):
            pytest.skip("Containerlab and gnmic required")
        required = _VENDOR_IMAGES.get(scenario)
        if required is not None:
            image, label = required
            if not docker_image_available(image):
                pytest.skip(f"{label} image not available")
        session_id = self._start_env(scenario, extra_args)
        try:
            self._assert_session_ready(session_id, scenario)
            with mcp_gateway_for_session(session_id, scenario_name=scenario):
                cfg = MCPServerConfig(session_id).load_http_config(
                    ["kathara_base_mcp_server", server]
                )

                async def _run() -> str:
                    client = MultiServerMCPClient(
                        connections=cfg, handle_tool_errors=False
                    )
                    tools = {t.name: t for t in await client.get_tools()}
                    assert tool in tools and "exec_shell" in tools
                    cli_output = await tools[tool].ainvoke(
                        {
                            "router_name" if node == "router1" else "device_name": node,
                            "command": command,
                        }
                    )
                    shell_args = {"host_name": node, "command": "hostname"}
                    if tool == "srl_exec_cli":
                        host = await tools["exec_shell"].ainvoke(shell_args)
                        assert node in "\n".join(tool_text_list(host))
                    else:
                        with pytest.raises(
                            McpError, match=f"native_cli_required.*{tool}"
                        ):
                            await tools["exec_shell"].ainvoke(shell_args)
                    return "\n".join(tool_text_list(cli_output))

                cli = asyncio.run(_run())
            assert cli and "version" in cli.lower()
            assert "tool_execution_error" not in cli.lower()
        finally:
            self._close_session(session_id)
