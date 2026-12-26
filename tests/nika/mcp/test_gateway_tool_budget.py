"""The gateway answers a slow tool call before the client gives up."""

from __future__ import annotations

import threading

import anyio
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from nika.mcp.gateway import app
from nika.utils.trace_events import is_timeout_output

pytestmark = pytest.mark.unit


def _offloaded(release: threading.Event) -> FastMCP:
    mcp = FastMCP("budget")

    @mcp.tool()
    def exec_shell(host_name: str) -> str:
        release.wait(5)
        return f"ran on {host_name}"

    app._offload_sync_tools(mcp)
    return mcp


def test_a_call_past_its_budget_returns_a_timeout_result(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(app, "_tool_budget_sec", lambda: 0.2)
    tool = _offloaded(release)._tool_manager.get_tool("exec_shell")
    assert tool is not None
    try:
        with pytest.raises(ToolError) as raised:
            anyio.run(lambda: tool.fn(host_name="router_1"))
    finally:
        release.set()
    message = f"Error executing tool exec_shell: {raised.value}"
    assert is_timeout_output(message)
    assert "'exec_shell' on 'router_1' exceeded 0.2s." in message


def test_a_call_within_its_budget_returns_its_result(monkeypatch):
    release = threading.Event()
    release.set()
    monkeypatch.setattr(app, "_tool_budget_sec", lambda: None)
    tool = _offloaded(release)._tool_manager.get_tool("exec_shell")
    assert tool is not None
    assert anyio.run(lambda: tool.fn(host_name="router_1")) == "ran on router_1"


@pytest.mark.parametrize(
    "read_timeout, budget", [(120.0, 115.0), (3.0, 1.0), (0.0, None)]
)
def test_budget_stays_under_the_client_read_timeout(monkeypatch, read_timeout, budget):
    from types import SimpleNamespace

    import nika.run_config.loader as loader

    config = SimpleNamespace(
        nika=SimpleNamespace(mcp=SimpleNamespace(read_timeout_sec=read_timeout))
    )
    monkeypatch.setattr(loader, "get_run_config", lambda: config)
    assert app._tool_budget_sec() == budget
