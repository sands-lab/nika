"""Unit tests for MCP tool-output bounds (mini-swe-agent head/tail)."""

from __future__ import annotations

import json

import pytest

from nika.mcp.gateway.tool_log import tool_result

from nika.mcp.tool_output import (
    annotate_tools_list_result,
    bound_call_tool_result,
    rewrite_http_body,
    truncate_tool_text,
)

pytestmark = pytest.mark.unit


def test_truncate_under_limit_unchanged() -> None:
    assert truncate_tool_text("a" * 100, max_chars=200) == "a" * 100


def test_truncate_keeps_head_and_tail_with_warning() -> None:
    text = "H" * 20 + "M" * 30 + "T" * 20
    out = truncate_tool_text(text, max_chars=40)
    assert "exceeded the output limit and was truncated" in out
    assert "30 characters elided" in out
    head = out.split("<output_head>")[1].split("</output_head>")[0].strip()
    tail = out.split("<output_tail>")[1].split("</output_tail>")[0].strip()
    assert head == "H" * 20
    assert tail == "T" * 20


def test_truncate_default_budget_matches_mini_swe() -> None:
    out = truncate_tool_text("x" * 12000, max_chars=10000)
    head = out.split("<output_head>")[1].split("</output_head>")[0].strip()
    tail = out.split("<output_tail>")[1].split("</output_tail>")[0].strip()
    assert len(head) == 5000
    assert len(tail) == 5000
    assert "2000 characters elided" in out


def test_truncate_disabled_when_limit_zero() -> None:
    text = "w" * 10000
    assert truncate_tool_text(text, max_chars=0) == text


def test_bound_call_joins_blocks_drops_structured_content() -> None:
    result = {
        "content": [{"type": "text", "text": "x" * 10} for _ in range(5)],
        "structuredContent": {"summary": "x" * 50},
    }
    out = bound_call_tool_result(result, max_chars=20)
    assert len(out["content"]) == 1
    assert out["content"][0]["text"].startswith("<warning>")
    assert "34 characters elided" in out["content"][0]["text"]
    assert "structuredContent" not in out


async def _list_tool_result(rows: list[dict]) -> dict:
    """Serialize *rows* the way a FastMCP ``list[dict]`` tool answers."""
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("rows")

    @server.tool()
    def query() -> list[dict]:
        return rows

    content, structured = await server.call_tool("query", {})
    return {
        "content": [block.model_dump() for block in content],
        "structuredContent": structured,
    }


@pytest.mark.asyncio
async def test_bound_call_list_result_keeps_whole_head_and_tail_items() -> None:
    rows = [{"id": index, "message": "m" * 80} for index in range(40)]
    out = bound_call_tool_result(await _list_tool_result(rows), max_chars=1000)
    warning, *texts = [block["text"] for block in out["content"]]
    assert warning.startswith("<warning>") and "truncated" in warning
    notice = next(text for text in texts if text.startswith("<elided_items>"))
    texts.remove(notice)
    ids = [json.loads(text)["id"] for text in texts]
    assert ids == sorted(ids) and ids[0] == 0 and ids[-1] == 39
    assert f"{40 - len(ids)} of 40 items elided" in notice
    assert sum(len(text) + 1 for text in texts) <= 1000
    assert "structuredContent" not in out


@pytest.mark.asyncio
async def test_bound_call_list_result_with_oversized_items_falls_back_to_text() -> None:
    rows = [{"values": list(range(500))}, {"values": list(range(500))}]
    out = bound_call_tool_result(await _list_tool_result(rows), max_chars=200)
    assert len(out["content"]) == 1
    assert "<output_head>" in out["content"][0]["text"]


def test_bound_call_within_budget_unchanged() -> None:
    result = {
        "content": [{"type": "text", "text": "ok"}, {"type": "text", "text": "ok"}],
        "structuredContent": {"result": ["ok", "ok"]},
    }
    expected = json.loads(json.dumps(result))
    assert bound_call_tool_result(result, max_chars=10) == expected


def test_tools_list_drops_output_schema_and_notes_truncation() -> None:
    result = {
        "tools": [
            {
                "name": "exec_shell",
                "description": "Run a command.",
                "inputSchema": {"type": "object", "properties": {}},
                "outputSchema": {"type": "object"},
            }
        ]
    }
    tool = annotate_tools_list_result(result)["tools"][0]
    assert "outputSchema" not in tool
    assert "elide the middle" in tool["description"]
    assert "Paginated rows retain a prefix" in tool["description"]


def test_rewrite_sse_tools_call() -> None:
    result = {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {"content": [{"type": "text", "text": "b" * 60}], "isError": False},
    }
    sse = f"event: message\ndata: {json.dumps(result)}\n\n".encode()
    out = rewrite_http_body(
        sse, content_type="text/event-stream", max_chars=20, bound_call=True
    )
    data_line = next(
        line for line in out.decode().splitlines() if line.startswith("data:")
    )
    payload = json.loads(data_line[5:].lstrip())
    assert payload["result"]["content"][0]["text"].startswith("<warning>")


@pytest.mark.asyncio
async def test_gateway_rewriting_send_applies_budget(monkeypatch) -> None:
    from nika.mcp.gateway import middleware as mw

    monkeypatch.setattr(mw, "MAX_CHARS", 40)
    messages: list[dict] = []

    async def capture(message):
        messages.append(message)

    send = mw._RewritingSend(capture, bound_call=True)
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": "c" * 80}], "isError": False},
    }
    body = json.dumps(payload).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body[:40], "more_body": True})
    await send({"type": "http.response.body", "body": body[40:]})

    text = json.loads(messages[1]["body"])["result"]["content"][0]["text"]
    assert text.startswith("<warning>")
    assert "40 characters elided" in text


@pytest.mark.asyncio
async def test_row_envelopes_keep_queries_and_whole_rows_when_bounded() -> None:
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("envelope")
    rows = [{"index": i, "value": "x" * 100} for i in range(20)]

    @server.tool()
    def query() -> dict:
        return {"command": "nfdump -R /var/lib/flows", "rows": rows}

    content = await server.call_tool("query", {})
    result = {"content": [block.model_dump() for block in content]}
    bounded = bound_call_tool_result(result, max_chars=700)
    envelope = json.loads(bounded["content"][1]["text"])
    assert envelope["command"] == "nfdump -R /var/lib/flows"
    assert envelope["rows"][0] == rows[0] and envelope["rows"][-1] == rows[-1]
    assert envelope["omitted_rows"] == len(rows) - len(envelope["rows"])
    assert envelope["truncated"]
    assert len(bounded["content"][1]["text"]) <= 700


@pytest.mark.parametrize(
    "next_offset,total_nodes,start", [(100, 182, 0), (200, 300, 100), (None, 200, 100)]
)
def test_bounded_paginated_rows_resume_at_first_omitted(
    next_offset, total_nodes, start
):
    rows = [{"node": f"node-{i:03d}", "data": "x" * 100} for i in range(100)]
    payload = {"rows": rows, "next_offset": next_offset, "total_nodes": total_nodes}
    result = {"content": [{"type": "text", "text": json.dumps(payload)}]}
    bounded = bound_call_tool_result(result, max_chars=700)
    page = json.loads(bounded["content"][1]["text"])
    assert 0 < len(page["rows"]) < len(rows)
    assert page["rows"] == rows[: len(page["rows"])]
    assert page["next_offset"] == start + len(page["rows"])
    assert page["omitted_rows"] == len(rows) - len(page["rows"])


@pytest.mark.parametrize(
    ("output", "expected_error"),
    [
        ("[TIMEOUT] Command 'show route' on 'r1' exceeded 10s.", True),
        (
            "[TIMEOUT] Command 'show route\nshow interfaces' on 'r1' exceeded 10.0s.",
            True,
        ),
        ("[TIMEOUT] Command timed out", True),
        ("partial output\nNIKA_DEVICE_READ_TIMEOUT", True),
        (
            json.dumps(
                {
                    "error": "tool_execution_error",
                    "details": "[TIMEOUT] Device command exceeded its ten-second timeout",
                }
            ),
            True,
        ),
        ("Help text mentions NIKA_DEVICE_READ_TIMEOUT.", False),
        ("show log\n[TIMEOUT] BGP hold timer expired\nshow route completed", False),
        ("[TIMEOUT]", False),
        ("show route completed", False),
    ],
)
@pytest.mark.parametrize("content_type", ["application/json", "text/event-stream"])
def test_gateway_counts_timeout_results_as_errors(
    output: str, expected_error: bool, content_type: str
) -> None:
    body = json.dumps(
        {"result": {"isError": False, "content": [{"type": "text", "text": output}]}}
    )
    if content_type == "text/event-stream":
        body = f"event: message\ndata: {body}\n\n"
    assert tool_result(body.encode(), content_type) == (expected_error, output)
