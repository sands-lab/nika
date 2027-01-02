"""Unit tests for messages.jsonl tool event logging."""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from agent.llm.callbacks import AgentCallbackLogger
from agent.protocols import DIAGNOSIS
from agent.utils.loggers import (
    MessageLogger,
    PendingToolCallTracker,
    tool_event_payload,
)
from tests.agent._assertions import read_messages

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("name", "call_id", "arguments", "explicit"),
    [
        pytest.param("get_reachability", "call-1", "{}", True, id="kwargs"),
        pytest.param(
            "ping_pair",
            "call-2",
            '{"host_a": "pc1", "host_b": "pc2"}',
            False,
            id="tool-message",
        ),
    ],
)
def test_tool_end_preserves_call_identity(tmp_path, name, call_id, arguments, explicit):
    logger = AgentCallbackLogger(phase=DIAGNOSIS, session_dir=str(tmp_path))
    logger.on_tool_start(
        {"name": name},
        arguments,
        tool_call_id=call_id,
        run_id="00000000-0000-0000-0000-000000000001",
    )
    kwargs = {"name": name, "tool_call_id": call_id} if explicit else {}
    logger.on_tool_end(
        ToolMessage(content="ok", tool_call_id=call_id, name=name),
        run_id="00000000-0000-0000-0000-000000000002",
        **kwargs,
    )
    start, end = read_messages(tmp_path)
    assert (start["event"], end["event"]) == ("tool_start", "tool_end")
    assert start["tool"] == end["tool"] == {"name": name}
    assert start["tool_call_id"] == end["tool_call_id"] == call_id
    assert start["input"] == end["input"] == arguments


def test_pending_tool_call_tracker_pairs_same_name_calls() -> None:
    tracker = PendingToolCallTracker()
    tracker.register(
        name="frr_get_bgp_conf",
        input={"router_name": "router1"},
        tool_call_id="a",
    )
    tracker.register(
        name="frr_get_bgp_conf",
        input={"router_name": "router2"},
        tool_call_id="b",
    )
    first = tracker.resolve(name="frr_get_bgp_conf", tool_call_id="a")
    second = tracker.resolve(name="frr_get_bgp_conf", tool_call_id="b")
    assert first["input"] == '{"router_name": "router1"}'
    assert second["input"] == '{"router_name": "router2"}'


def test_tool_event_payload_normalizes_input() -> None:
    payload = tool_event_payload(
        name="exec_shell",
        input={"host_name": "pc1", "command": "hostname"},
        tool_call_id="call-3",
    )
    assert payload["tool"] == {"name": "exec_shell"}
    assert payload["tool_call_id"] == "call-3"
    assert '"command": "hostname"' in payload["input"]


def test_mcp_agent_post_tool_call_includes_correlation_fields(
    tmp_path: Path, agent_task
) -> None:
    agent_task()
    from unittest.mock import AsyncMock, patch

    from mcp.types import (
        CallToolRequest,
        CallToolRequestParams,
        CallToolResult,
        TextContent,
    )

    from agent.byo.mcp_agent.llm import LoggedOpenAIAugmentedLLM

    trace_logger = MessageLogger(phase=DIAGNOSIS, session_dir=str(tmp_path))
    llm = LoggedOpenAIAugmentedLLM.__new__(LoggedOpenAIAugmentedLLM)
    llm._trace_logger = trace_logger
    llm._pending_tool_calls = PendingToolCallTracker()

    request = CallToolRequest(
        method="tools/call",
        params=CallToolRequestParams(
            name="frr_get_bgp_conf", arguments={"router_name": "router1"}
        ),
    )
    result = CallToolResult(content=[TextContent(type="text", text="ok")])

    with patch(
        "mcp_agent.workflows.llm.augmented_llm_openai.OpenAIAugmentedLLM.post_tool_call",
        new_callable=AsyncMock,
        return_value=result,
    ):
        import asyncio

        asyncio.run(llm.pre_tool_call("call-3", request))
        asyncio.run(llm.post_tool_call("call-3", request, result))

    start, end = read_messages(tmp_path)
    assert start["event"] == "tool_start"
    assert end["event"] == "tool_end"
    assert start["tool_call_id"] == "call-3"
    assert end["tool_call_id"] == "call-3"
    assert start["input"] == '{"router_name": "router1"}'
    assert end["input"] == '{"router_name": "router1"}'


def test_tool_end_logs_readable_output_and_structured_input(tmp_path: Path) -> None:
    logger = AgentCallbackLogger(phase=DIAGNOSIS, session_dir=str(tmp_path))
    logger.on_tool_start(
        {"name": "get_host_net_config"},
        "{'host_name': 'pc1'}",
        inputs={"host_name": "pc1"},
        tool_call_id="call-3",
    )
    logger.on_tool_end(
        ToolMessage(
            content=[{"type": "text", "text": '{"host_name": "pc1"}'}],
            tool_call_id="call-3",
            name="get_host_net_config",
        ),
        tool_call_id="call-3",
    )

    start, end = read_messages(tmp_path)
    assert start["input"] == '{"host_name": "pc1"}'
    assert end["output"] == '{"host_name": "pc1"}'
    assert end["input"] == '{"host_name": "pc1"}'


def test_chat_model_logs_phase_prompt_once(tmp_path: Path) -> None:
    logger = AgentCallbackLogger(phase=DIAGNOSIS, session_dir=str(tmp_path))
    first = [SystemMessage(content="You diagnose networks."), HumanMessage("Task: x")]
    logger.on_chat_model_start({"id": ["ChatOpenAI"]}, [first], run_id="r1")
    later = [*first, AIMessage("checking"), ToolMessage("ok", tool_call_id="c1")]
    logger.on_chat_model_start({"id": ["ChatOpenAI"]}, [later], run_id="r2")

    rows = read_messages(tmp_path)
    assert [r["event"] for r in rows] == ["prompt", "llm_start", "llm_start"]
    assert rows[0]["text"] == "[system]\nYou diagnose networks.\n\n[human]\nTask: x"
