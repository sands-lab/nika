"""Dual-key MCP gateway registration for opaque agent session ids."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from nika.mcp.gateway.app import create_gateway_app
from nika.mcp.gateway.context import bind_session, reset_session
from nika.mcp.gateway.session_registry import (
    clear_sessions,
    get_session,
    register_session,
    resolve_canonical_session_id,
    unregister_session,
)
from nika.mcp.session_context import get_session_meta, require_session_id

pytestmark = pytest.mark.unit

CASE_KEY = "campus_lan__link_down__s__host_name-backend_web_0__intf_name-eth0__t01"
OPAQUE = "20260101-120000-a-abc123"


def setup_function() -> None:
    clear_sessions()


def teardown_function() -> None:
    clear_sessions()


def test_dual_key_register_resolves_canonical() -> None:
    register_session(
        "campus_lan__dhcp_missing_subnet__m__host_name-dhcp_server__t01",
        agent_session_id="20260101-120000-a-abc123",
        scenario_name="campus_lan",
        session_dir="/tmp/trial",
    )
    opaque = get_session("20260101-120000-a-abc123")
    readable = get_session(
        "campus_lan__dhcp_missing_subnet__m__host_name-dhcp_server__t01"
    )
    assert opaque is not None and readable is not None
    assert opaque is readable
    assert opaque.canonical_session_id == (
        "campus_lan__dhcp_missing_subnet__m__host_name-dhcp_server__t01"
    )
    assert opaque.agent_session_id == "20260101-120000-a-abc123"
    assert (
        resolve_canonical_session_id("20260101-120000-a-abc123")
        == "campus_lan__dhcp_missing_subnet__m__host_name-dhcp_server__t01"
    )


@pytest.mark.parametrize("opaque", [" ", CASE_KEY])
def test_gateway_requires_a_distinct_agent_id(opaque):
    with pytest.raises(ValueError, match="agent_session_id"):
        register_session(CASE_KEY, agent_session_id=opaque)
    assert get_session(CASE_KEY) is None


def test_unregister_clears_both_keys() -> None:
    register_session(
        "canonical-id",
        agent_session_id="opaque-id",
        scenario_name="dc_clos",
    )
    unregister_session("opaque-id")
    assert get_session("opaque-id") is None
    assert get_session("canonical-id") is None


def test_require_session_id_maps_opaque_header_to_canonical() -> None:
    register_session(
        "canonical-trial",
        agent_session_id="opaque-agent",
        scenario_name="dc_clos",
        session_dir="/tmp/x",
    )
    token = bind_session("opaque-agent")
    try:
        assert require_session_id() == "canonical-trial"
    finally:
        reset_session(token)


def test_mcp_errors_omit_canonical_case_key(tmp_path: Path, monkeypatch) -> None:
    """Agent-facing MCP/gateway errors must not echo the readable trial id."""
    register_session(
        CASE_KEY,
        agent_session_id=OPAQUE,
        scenario_name="campus_lan",
        session_dir=str(tmp_path / "trials" / CASE_KEY),
    )
    token = bind_session(OPAQUE)
    try:
        with patch(
            "nika.mcp.session_context.SessionStore.get_session",
            return_value={
                "session_id": CASE_KEY,
                "agent_session_id": OPAQUE,
                "status": "finished",
            },
        ):
            with pytest.raises(
                ValueError, match="Session is not running"
            ) as not_running:
                get_session_meta()
        assert CASE_KEY not in str(not_running.value)
    finally:
        reset_session(token)

    clear_sessions()
    client = TestClient(create_gateway_app())
    phase = client.post(
        f"/gateway/sessions/{CASE_KEY}/phase",
        headers={"X-Session-Id": CASE_KEY},
        json={"phase": "submission", "diagnosis_report": "x"},
    )
    assert phase.status_code == 404
    assert phase.json()["error"] == "session not registered"
    assert CASE_KEY not in phase.json()["error"]

    from nika.mcp.servers.common import task_server

    monkeypatch.setattr(
        task_server, "_submission_catalog", lambda: (set(), set(), "report")
    )
    monkeypatch.setattr(
        task_server,
        "get_session_dir",
        lambda: str(tmp_path / "trials" / CASE_KEY),
    )

    def _boom(*_args, **_kwargs):
        raise OSError(f"[Errno 13] Permission denied: '{tmp_path}/trials/{CASE_KEY}'")

    monkeypatch.setattr(task_server.os, "makedirs", _boom)
    submit_result = task_server.submit(is_anomaly=False, root_causes=[])
    assert submit_result == ["Submission failed."]
    assert CASE_KEY not in submit_result[0]


def test_resolve_canonical_falls_back_to_session_store(
    tmp_path: Path, monkeypatch
) -> None:
    """Opaque ids still resolve when the in-process gateway registry misses."""
    from nika.utils.session_store import SessionStore

    sessions_dir = tmp_path / "sessions"
    db_path = tmp_path / "sessions.db"
    store = SessionStore(sessions_dir, db_path)
    store.create_session(
        {
            "session_id": CASE_KEY,
            "agent_session_id": OPAQUE,
            "status": "running",
            "session_dir": str(tmp_path / "trial"),
            "lab_name": "lab-x",
            "scenario_name": "campus_lan",
        }
    )
    monkeypatch.setattr(
        "nika.utils.session_store.SessionStore",
        lambda *args, **kwargs: SessionStore(sessions_dir, db_path),
    )
    clear_sessions()
    assert resolve_canonical_session_id(OPAQUE) == CASE_KEY
    assert store.find_by_agent_session_id(OPAQUE)["session_id"] == CASE_KEY
    assert store.find_by_agent_session_id(CASE_KEY) is None


def test_k8s_implicit_target_resolves_non_controller_by_k3s_capability() -> None:
    from nika.mcp.gateway.access import resolve_implicit_targets

    targets = resolve_implicit_targets(
        "k8s_list_events",
        node_roles={"k3s_cp": "controller", "worker1": "host"},
        node_capabilities={
            "k3s_cp": ("linux", "k3s"),
            "worker1": ("linux", "k3s"),
        },
    )
    assert targets == ("k3s_cp",)
