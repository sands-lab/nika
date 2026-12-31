"""Host-side MCP config serialization for sandbox manifests."""

from __future__ import annotations

from nika.agents.mcp_config import (
    agent_http_headers,
    http_server_entries,
    select_session_servers,
)


def build_sandbox_mcp_servers(
    *,
    agent_session_id: str,
    deployment: dict,
    gateway_agent_url: str,
) -> dict:
    """Build HTTP MCP client entries reachable from inside an sbx microVM."""
    server_names = select_session_servers(
        deployment.get("scenario_name") or "",
        session_id=agent_session_id,
        deployment=deployment,
    )
    return http_server_entries(
        server_names, gateway_agent_url, agent_http_headers(agent_session_id)
    )
