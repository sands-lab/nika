"""Gateway startup failures clean up owned services and preserve live peers."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from nika.mcp.gateway import lifecycle as life
from nika.mcp.gateway.session_registry import (
    get_session,
    register_session,
    unregister_session,
)
from nika.utils.net import pick_free_port

pytestmark = pytest.mark.contract


def test_session_setup_failure_releases_gateway() -> None:
    before = set(life._live_managers)
    port = pick_free_port("127.0.0.1")
    try:
        with pytest.raises(FileNotFoundError):
            with life.mcp_gateway_for_session(
                "missing-gateway-startup-session", host="127.0.0.1", port=port
            ):
                pytest.fail("A missing session must not open a gateway lease")
        assert set(life._live_managers) == before
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", port)) != 0
    finally:
        for manager in set(life._live_managers) - before:
            life._shutdown_manager(manager)


def test_failed_sibling_preserves_an_initialized_mcp_connection() -> None:
    before = set(life._live_managers)
    manager = life.start_gateway(host="127.0.0.1", port=0)
    thread = manager._thread
    sid = "gateway-lifecycle-sibling"
    register_session(
        sid,
        agent_session_id="opaque",
        access_policy={"tools": ["*"], "node_roles": ["*"]},
    )
    try:

        async def exercise() -> None:
            headers = {
                "X-Session-Id": "opaque",
                "X-Session-Token": get_session(sid).access_token,
            }
            async with httpx.AsyncClient(
                headers=headers, timeout=httpx.Timeout(30, read=300)
            ) as client:
                async with streamable_http_client(
                    manager.base_url + "/mcp/kathara_prometheus_mcp_server/mcp",
                    http_client=client,
                ) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        with pytest.raises(FileNotFoundError):
                            with life.mcp_gateway_for_session(
                                "missing-gateway-startup-sibling",
                                host="127.0.0.1",
                                port=0,
                            ):
                                pytest.fail("Missing session accepted")
                        assert (await session.list_tools()).tools == tools.tools
                        assert manager in life._live_managers
                        assert life._active_manager is manager
                        assert manager.base_url not in os.environ.values()
                        health = await client.get(manager.base_url + "/gateway/health")
                        assert health.json() == {"status": "ok"}

        asyncio.run(exercise())
    finally:
        unregister_session(sid)
        for owned in set(life._live_managers) - before:
            life._shutdown_manager(owned)
    assert thread is not None and not thread.is_alive()
    assert set(life._live_managers) == before


def test_occupied_listener_is_not_gateway_readiness() -> None:
    # Isolate uvicorn's bind-error SystemExit in its real server thread from
    # pytest's thread-exception hook. The owning listener remains untouched.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import socket
from nika.mcp.gateway import lifecycle as life
with socket.create_server(('127.0.0.1', 0)) as listener:
    port = listener.getsockname()[1]
    try:
        manager = life.start_gateway(host='127.0.0.1', port=port)
    except RuntimeError as exc:
        assert 'exited before startup' in str(exc), str(exc)
    else:
        life._shutdown_manager(manager)
        raise AssertionError('Occupied listener accepted as gateway readiness')
    assert not life._live_managers
    with socket.create_connection(listener.getsockname(), timeout=1):
        pass
""",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("terminate", ["gateway", "client"])
def test_shutdown_closes_an_open_mcp_event_stream(terminate, caplog) -> None:
    manager = life.start_gateway(host="127.0.0.1", port=0)
    thread = manager._thread
    sid = "gateway-lifecycle-open-stream"
    register_session(
        sid,
        agent_session_id="opaque",
        access_policy={"tools": ["*"], "node_roles": ["*"]},
    )
    try:
        headers = {
            "X-Session-Id": "opaque",
            "X-Session-Token": get_session(sid).access_token,
            "Accept": "application/json, text/event-stream",
        }
        with httpx.Client(headers=headers) as client:
            url = manager.base_url + "/mcp/kathara_prometheus_mcp_server/mcp"
            initialized = client.post(
                url,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "lifecycle-test", "version": "1"},
                    },
                },
            )
            initialized.raise_for_status()
            client.headers["Mcp-Session-Id"] = initialized.headers["mcp-session-id"]
            client.post(
                url, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
            ).raise_for_status()
            with client.stream("GET", url) as stream:
                assert stream.status_code == 200
                if terminate == "client":
                    denied = client.delete(url, headers={"X-Session-Token": "wrong"})
                    assert denied.status_code == 401
                    for versions in [("invalid",), ("invalid", "2025-06-18")]:
                        invalid = client.delete(
                            url, headers=[("MCP-Protocol-Version", v) for v in versions]
                        )
                        assert invalid.status_code == 400
                    # The first stream must still occupy this transport.
                    with client.stream("GET", url) as duplicate:
                        assert duplicate.status_code == 409
                    assert client.delete(url).status_code == 200
                    assert stream.read() == b""
                    assert "Error in standalone SSE" not in caplog.text
                life._shutdown_manager(manager)
                assert thread is not None and not thread.is_alive()
                assert manager not in life._live_managers
            with socket.socket() as probe:
                assert probe.connect_ex((manager.host, manager.port)) != 0
    finally:
        unregister_session(sid)
        if manager in life._live_managers:
            life._shutdown_manager(manager)


def test_gateway_mounts_the_servers_of_the_deployed_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A dual-backend scenario on Containerlab gets the Containerlab servers."""
    from nika.utils.session_store import SessionStore

    sid = "gateway-lifecycle-containerlab"
    opaque = "opaque-containerlab"
    row = {
        "session_id": sid,
        "agent_session_id": opaque,
        "scenario_name": "dc_clos",
        "backend": "containerlab",
        "session_dir": str(tmp_path),
    }
    monkeypatch.setattr(SessionStore, "get_session", lambda _self, _sid: row)
    with life.mcp_gateway_for_session(
        sid, scenario_name="dc_clos", host="127.0.0.1", port=0
    ) as manager:
        assert manager.backend == "containerlab"
        response = httpx.post(
            manager.base_url + "/mcp/containerlab_srl_mcp_server/mcp",
            headers={
                "X-Session-Id": opaque,
                "X-Session-Token": get_session(sid).access_token,
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "lifecycle-test", "version": "1"},
                },
            },
        )
        assert response.status_code == 200


def test_unregister_failure_still_shuts_down_gateway_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """P1.15e: _shutdown_manager always runs even if unregister_session raises."""
    from unittest.mock import Mock

    from nika.utils.session_store import SessionStore

    sid = "gateway-unregister-raises"
    row = {
        "session_id": sid,
        "agent_session_id": "opaque-unreg",
        "scenario_name": "dc_clos",
        "backend": "kathara",
        "session_dir": str(tmp_path),
    }
    fake_manager = life.McpGatewayManager(host="127.0.0.1", port=9999)
    shutdown_calls: list[life.McpGatewayManager] = []
    monkeypatch.setattr(SessionStore, "get_session", lambda _self, _sid: row)
    monkeypatch.setattr(life, "start_gateway", lambda **_kw: fake_manager)
    monkeypatch.setattr(life, "register_session", Mock())
    monkeypatch.setattr(
        life, "unregister_session", Mock(side_effect=RuntimeError("unregister boom"))
    )
    monkeypatch.setattr(
        life, "_shutdown_manager", lambda mgr, **_kw: shutdown_calls.append(mgr)
    )
    with pytest.raises(RuntimeError, match="unregister boom"):
        with life.mcp_gateway_for_session(sid, scenario_name="dc_clos"):
            pass
    assert shutdown_calls == [fake_manager]


def test_gateway_leases_serialize_same_session_and_parallelize_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.15e: per-session serialization without leaking stacks; distinct IDs run concurrently."""
    import threading
    from contextlib import contextmanager

    leases = life.GatewayLeases()
    active: dict[str, int] = {}
    max_concurrent_same: dict[str, int] = {}
    opened_tokens: list[str] = []
    closed_tokens: list[str] = []
    barrier = threading.Barrier(2, timeout=5.0)
    guard = threading.Lock()
    counter = [0]

    @contextmanager
    def fake_gateway(session_id: str, **kwargs):
        with guard:
            counter[0] += 1
            token = f"{session_id}#{counter[0]}"
            active[session_id] = active.get(session_id, 0) + 1
            max_concurrent_same[session_id] = max(
                max_concurrent_same.get(session_id, 0), active[session_id]
            )
            opened_tokens.append(token)
        if kwargs.get("sync_distinct"):
            barrier.wait()
        if kwargs.get("fail_register"):
            with guard:
                active[session_id] -= 1
                closed_tokens.append(token)
            raise RuntimeError("register failed")
        try:
            yield life.McpGatewayManager(host="127.0.0.1", port=counter[0])
        finally:
            with guard:
                active[session_id] -= 1
                closed_tokens.append(token)

    monkeypatch.setattr(life, "mcp_gateway_for_session", fake_gateway)

    # Distinct session IDs can open concurrently (barrier requires both inside at once).
    errors: list[BaseException] = []

    def run_open(sid: str, **kw) -> None:
        try:
            leases.open(sid, **kw)
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(
        target=run_open, args=("s-a",), kwargs={"sync_distinct": True}
    )
    t2 = threading.Thread(
        target=run_open, args=("s-b",), kwargs={"sync_distinct": True}
    )
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not errors
    assert "s-a" in leases and "s-b" in leases

    # Repeated concurrent opens on the SAME session ID never overlap or leak a stack.
    same_threads = [
        threading.Thread(target=run_open, args=("s-same",)) for _ in range(4)
    ]
    for t in same_threads:
        t.start()
    for t in same_threads:
        t.join(timeout=5.0)
    assert not errors
    assert max_concurrent_same["s-same"] == 1
    assert leases.close("s-same") is True
    assert leases.close("s-same") is False
    assert leases.close("s-a") is True
    assert leases.close("s-b") is True

    # Failed registration leaves no open lease and cleans up cleanly.
    with pytest.raises(RuntimeError, match="register failed"):
        leases.open("s-fail", fail_register=True)
    assert "s-fail" not in leases
    assert set(opened_tokens) == set(closed_tokens)


@pytest.mark.parametrize(
    ("scenario", "backend", "telemetry", "device_profile"),
    [
        ("dc_clos", "kathara", [], None),
        ("dc_clos", "containerlab", ["netflow", "syslog"], "nokia_srlinux"),
        ("dc_clos", "containerlab", ["prometheus"], "sonic"),
        ("", "kathara", ["syslog"], None),
    ],
)
def test_shared_session_mcp_server_selection_matches_diagnosis_servers(
    scenario: str,
    backend: str,
    telemetry: list[str],
    device_profile: str | None,
) -> None:
    """P1.17b: gateway diagnosis selection and engine advertised servers share one source."""
    from nika.mcp.registry import SUBMISSION_SERVER

    row = {
        "scenario_name": scenario,
        "backend": backend,
        "telemetry": telemetry,
        "scenario_params": (
            {"device_profile": device_profile} if device_profile else {}
        ),
    }
    diag = life.session_diagnosis_servers(row, scenario_name=scenario, backend=backend)
    advertised = life.session_mcp_servers(row, scenario_name=scenario, backend=backend)
    assert SUBMISSION_SERVER in advertised
    if not scenario:
        # Empty scenario permits all mounted servers in gateway registration.
        assert diag is None
        assert "kathara_base_mcp_server" in advertised
        assert "kathara_syslog_mcp_server" in advertised
    else:
        assert diag is not None
        assert [s for s in advertised if s != SUBMISSION_SERVER] == diag
