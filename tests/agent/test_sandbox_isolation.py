"""Tests for isolation between concurrent agent sandboxes / MCP gateways."""

from __future__ import annotations

import urllib.error
import urllib.request

import pytest

from nika.agents.sandbox.sbx.policy import sanitize_sandbox_name
from nika.mcp.gateway.lifecycle import McpGatewayManager
from nika.utils.net import pick_free_port
from tests.agent.sandbox_support import run_cross_sandbox_isolation_probe

_LONG_ID = (
    "isp_nobel-eu__bgp_acl_block__m__isis__ibgp_rr__kathara__frr__"
    "host_name-amsterdam__t01"
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(
            "20260724-120000-test-aaaaaa", "20260724-120000-test-bbbbbb", id="sessions"
        ),
        pytest.param(
            _LONG_ID, _LONG_ID.replace("amsterdam", "brussels"), id="long-prefix"
        ),
    ],
)
def test_sandbox_names_are_distinct_linux_hostnames(first, second):
    names = {sanitize_sandbox_name(first), sanitize_sandbox_name(second)}
    assert len(names) == 2
    for name in names:
        assert name.startswith("agent-")
        assert len(name) <= 63


@pytest.mark.integration
def test_concurrent_gateways_bind_distinct_ephemeral_ports() -> None:
    """Host gateways for parallel agent runs must not share a listen port."""
    port_a = pick_free_port("127.0.0.1")
    port_b = pick_free_port("127.0.0.1")
    assert port_a != port_b

    managers = [
        McpGatewayManager(host="127.0.0.1", port=port_a),
        McpGatewayManager(host="127.0.0.1", port=port_b),
    ]
    try:
        for manager in managers:
            manager.start()
        assert managers[0].port != managers[1].port
        for manager in managers:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{manager.port}/gateway/health",
                timeout=2,
            ) as resp:
                assert resp.status == 200
    finally:
        for manager in managers:
            manager.stop()

    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(
            f"http://127.0.0.1:{port_a}/gateway/health",
            timeout=1,
        )


@pytest.mark.integration
@pytest.mark.sandbox
@pytest.mark.usefixtures("require_sbx")
class SandboxCrossIsolationTest:
    def test_unallowed_mcp_gateway_port_is_blocked(self) -> None:
        """Sandbox reaches only its allowed gateway port, until access is revoked."""
        run_cross_sandbox_isolation_probe()
