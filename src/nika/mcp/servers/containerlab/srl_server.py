from mcp.server.fastmcp import FastMCP

from nika.mcp.session_context import get_srl_api

mcp = FastMCP("containerlab_srl_mcp_server")


@mcp.tool()
def srl_exec_cli(device_name: str, command: str) -> str:
    """Execute an ``sr_cli`` command on an SR Linux router in the lab."""
    return get_srl_api().srl_exec_cli(device_name, command)


if __name__ == "__main__":
    mcp.run(transport="stdio")
