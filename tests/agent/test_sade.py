from __future__ import annotations

import sys

import pytest

from agent.sdk.mcp import to_sdk_mcp_servers

pytestmark = pytest.mark.unit


class SadeMcpAdapterTest:
    """MCP config adaptation for claude-agent-sdk."""

    def test_explicit_and_default_stdio_servers_keep_their_own_settings(self) -> None:
        servers = to_sdk_mcp_servers(
            {
                "kathara_base_mcp_server": {
                    "transport": "stdio",
                    "command": "python3",
                    "args": ["/path/base.py"],
                    "env": {"SESSION": "sess-abc"},
                },
                "task_mcp_server": {"command": "python3", "args": ["/path/task.py"]},
            }
        )
        assert set(servers) == {"kathara_base_mcp_server", "task_mcp_server"}
        srv = servers["kathara_base_mcp_server"]
        assert srv["type"] == "stdio"
        assert srv["command"] == sys.executable
        assert srv["args"] == ["/path/base.py"]
        assert srv["env"]["SESSION"] == "sess-abc"

        task = servers["task_mcp_server"]
        assert task["type"] == "stdio"
        assert task["command"] == sys.executable
        assert task["args"] == ["/path/task.py"]
        assert not task["env"]
