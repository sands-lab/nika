"""In-process MCP gateway behavior: worker threads, session binding, mounts."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator

import pytest
from starlette.testclient import TestClient

from nika.mcp.gateway.app import create_gateway_app
from nika.mcp.gateway.context import get_bound_session_id
from nika.mcp.gateway.session_registry import (
    advance_phase,
    clear_sessions,
    get_session,
    register_session,
)
from nika.mcp.servers.kathara.prometheus_server import mcp as prometheus_mcp

pytestmark = pytest.mark.contract

_ACCEPT = {"Accept": "application/json, text/event-stream"}
_URL = "/mcp/kathara_prometheus_mcp_server/mcp"
_OPEN = {"tools": ["*"], "node_roles": ["*"], "node_ids": []}


def _probe_binding() -> str:
    """Report the bound session and whether an event loop runs this thread."""
    try:
        asyncio.get_running_loop()
        on_loop = True
    except RuntimeError:
        on_loop = False
    return json.dumps({"session": get_bound_session_id(), "on_loop": on_loop})


@pytest.fixture
def gateway() -> Iterator[TestClient]:
    clear_sessions()
    prometheus_mcp.add_tool(_probe_binding, name="nika_test_probe_binding")
    try:
        with TestClient(
            create_gateway_app(), base_url="http://127.0.0.1:8000"
        ) as client:
            yield client
    finally:
        prometheus_mcp.remove_tool("nika_test_probe_binding")
        clear_sessions()


def _headers(session_id: str, **extra: str) -> dict:
    token = get_session(session_id).access_token
    return {
        **_ACCEPT,
        "X-Session-Id": session_id,
        "X-Session-Token": token,
        **extra,
    }


def _rpc(payload: dict) -> dict:
    return {"jsonrpc": "2.0", **payload}


_INITIALIZE = _rpc(
    {
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }
)


def _result(response) -> dict:
    text = response.text
    if "text/event-stream" in response.headers.get("content-type", ""):
        data = [
            line[5:].strip() for line in text.splitlines() if line.startswith("data:")
        ]
        return json.loads(data[-1])
    return response.json()


def _initialize(client: TestClient, session_id: str) -> str:
    response = client.post(_URL, headers=_headers(session_id), json=_INITIALIZE)
    assert response.status_code == 200, response.text
    transport_id = response.headers["mcp-session-id"]
    client.post(
        _URL,
        headers=_headers(session_id, **{"mcp-session-id": transport_id}),
        json=_rpc({"method": "notifications/initialized"}),
    )
    return transport_id


def _call(client: TestClient, session_id: str, transport_id: str, name: str):
    return client.post(
        _URL,
        headers=_headers(session_id, **{"mcp-session-id": transport_id}),
        json=_rpc(
            {"id": 2, "method": "tools/call", "params": {"name": name, "arguments": {}}}
        ),
    )


def test_sync_tool_runs_off_loop_with_session_binding(gateway: TestClient) -> None:
    register_session(
        "host-a",
        agent_session_id="sess-a",
        scenario_name="simple_bgp",
        access_policy=_OPEN,
    )
    transport_id = _initialize(gateway, "sess-a")
    response = _call(gateway, "sess-a", transport_id, "nika_test_probe_binding")
    payload = json.loads(_result(response)["result"]["content"][0]["text"])
    assert payload == {"session": "sess-a", "on_loop": False}


def test_requests_need_their_session_token(gateway: TestClient) -> None:
    register_session(
        "host-a",
        agent_session_id="sess-a",
        scenario_name="simple_bgp",
        access_policy=_OPEN,
    )
    register_session(
        "host-b",
        agent_session_id="sess-b",
        scenario_name="simple_bgp",
        access_policy=_OPEN,
    )
    denied = gateway.post(_URL, headers=_headers("host-a"), json=_INITIALIZE)
    assert denied.status_code == 403
    assert "host-a" not in denied.text
    other = get_session("sess-b").access_token
    for token in ("", "guess", other):
        response = gateway.post(
            _URL,
            headers={
                **_ACCEPT,
                "X-Session-Id": "sess-a",
                "X-Session-Token": token,
            },
            json=_INITIALIZE,
        )
        assert response.status_code == 401, token
        assert "X-Session-Token" in response.text


def test_transport_rejects_a_different_session_header(gateway: TestClient) -> None:
    register_session(
        "host-a",
        agent_session_id="sess-a",
        scenario_name="simple_bgp",
        access_policy=_OPEN,
    )
    register_session(
        "host-b",
        agent_session_id="sess-b",
        scenario_name="simple_bgp",
        access_policy=_OPEN,
    )
    transport_id = _initialize(gateway, "sess-a")
    response = _call(gateway, "sess-b", transport_id, "nika_test_probe_binding")
    assert response.status_code == 403
    assert "initialized this MCP connection" in response.text


def test_unselected_diagnosis_server_is_denied(gateway: TestClient) -> None:
    register_session(
        "host-a",
        agent_session_id="sess-a",
        scenario_name="simple_bgp",
        access_policy=_OPEN,
        diagnosis_servers=["kathara_base_mcp_server"],
    )
    transport_id = _initialize(gateway, "sess-a")
    response = _call(gateway, "sess-a", transport_id, "nika_test_probe_binding")
    body = _result(response)
    assert body["error"]["message"] == ("Access denied: diagnosis_server_not_allowed")


def test_lab_tools_are_denied_after_the_diagnosis_is_frozen(gateway) -> None:
    register_session(
        "host-a",
        agent_session_id="sess-a",
        scenario_name="simple_bgp",
        access_policy=_OPEN,
    )
    transport_id = _initialize(gateway, "sess-a")
    name = "nika_test_probe_binding"
    allowed = _result(_call(gateway, "sess-a", transport_id, name))
    assert "sess-a" in json.dumps(allowed)
    advance_phase("sess-a", "submission")
    denied = _result(_call(gateway, "sess-a", transport_id, name))
    assert "submission_network_access_denied" in json.dumps(denied)
    assert "on_loop" not in json.dumps(denied)


def test_native_router_shell_denial_names_its_cli(gateway, tmp_path) -> None:
    register_session(
        "host-a",
        agent_session_id="sess-a",
        scenario_name="routeros_simple_bgp",
        session_dir=str(tmp_path),
        access_policy=_OPEN,
        node_roles={"r1": "router"},
        native_cli_nodes={"r1": "routeros_exec"},
    )
    transport_id = _initialize(gateway, "sess-a")
    response = gateway.post(
        "/mcp/kathara_base_mcp_server/mcp",
        headers=_headers("sess-a", **{"mcp-session-id": transport_id}),
        json=_rpc(
            {
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "exec_shell",
                    "arguments": {"host_name": "r1", "command": "ip route"},
                },
            }
        ),
    )
    message = _result(response)["error"]["message"]
    assert message.startswith("Access denied: native_cli_required. r1 ")
    assert "Use routeros_exec with router_name='r1'." in message
    calls = [
        json.loads(line)
        for line in (tmp_path / "tool_calls.jsonl").read_text().splitlines()
    ]
    assert calls[-1]["denied"] == "native_cli_required"


def test_unknown_session_is_an_error_not_an_empty_tool_list(
    gateway: TestClient,
) -> None:
    register_session(
        "host-a",
        agent_session_id="sess-a",
        scenario_name="simple_bgp",
        access_policy=_OPEN,
    )
    headers = {**_ACCEPT, "X-Session-Id": "sess-typo"}
    init = gateway.post(
        _URL,
        headers=headers,
        json=_rpc(
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            }
        ),
    )
    listed = gateway.post(
        _URL, headers=headers, json=_rpc({"id": 2, "method": "tools/list"})
    )
    stream = gateway.get(_URL, headers=headers)
    for response in (init, listed, stream):
        assert response.status_code == 403
        assert "Unknown X-Session-Id" in response.json()["error"]["message"]


def test_metered_primitive_keeps_raw_protocol_and_denies_next_call(gateway, tmp_path):
    register_session(
        "host-metered",
        agent_session_id="metered",
        scenario_name="simple_bgp",
        session_dir=str(tmp_path),
        access_policy=_OPEN,
        tool_call_limits={"diagnosis": 1},
    )
    transport = _initialize(gateway, "metered")
    response = _call(gateway, "metered", transport, "nika_test_probe_binding")
    assert response.status_code == 200
    denied = _result(_call(gateway, "metered", transport, "nika_test_probe_binding"))
    assert denied["error"]["code"] == -32003
    rows = [
        json.loads(line)
        for line in (tmp_path / "tool_calls.jsonl").read_text().splitlines()
    ]
    assert rows[0]["call_id"] and rows[0]["duration_ms"] >= 0
    assert '"result"' in rows[0]["raw_output"]
    assert rows[1]["denied"] == "primitive_tool_budget_exhausted"
