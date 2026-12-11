"""Host-side MCP config serialization for sandbox manifests."""

from __future__ import annotations

from collections.abc import Iterable

from nika.agents.mcp_config import agent_http_headers, select_session_servers


def build_sandbox_mcp_servers(
    *,
    agent_session_id: str,
    scenario_name: str,
    backend: str | None,
    gateway_agent_url: str,
    telemetry: Iterable[str] = (),
    device_profile: str | None = None,
    benchmark_version: str | None = None,
) -> dict:
    """Build HTTP MCP client entries reachable from inside an sbx microVM."""
    base = gateway_agent_url.rstrip("/")
    server_names = select_session_servers(
        scenario_name,
        backend=backend,
        telemetry=telemetry,
        device_profile=device_profile,
        benchmark_version=benchmark_version,
    )
    headers = agent_http_headers(agent_session_id)
    return {
        name: {
            "transport": "http",
            "url": f"{base}/mcp/{name}/mcp",
            "headers": headers,
        }
        for name in server_names
    }
