"""Host-side MCP HTTP gateway for NIKA troubleshooting agents."""

from typing import TYPE_CHECKING

from nika.mcp.gateway.phase import advance_mcp_phase

if TYPE_CHECKING:
    from nika.mcp.gateway.lifecycle import (
        McpGatewayManager,
        mcp_gateway_for_session,
        start_gateway,
        stop_gateway,
    )

__all__ = [
    "McpGatewayManager",
    "advance_mcp_phase",
    "mcp_gateway_for_session",
    "start_gateway",
    "stop_gateway",
]


def __getattr__(name: str):
    # A scheduler can resolve a session ID without loading the HTTP server.
    if name in __all__:
        from nika.mcp.gateway import lifecycle

        return getattr(lifecycle, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
