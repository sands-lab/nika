"""MCP client config follows the backend recorded on the session."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from nika.agents.mcp_config import load_session_mcp_config, select_session_servers

pytestmark = pytest.mark.unit


GATEWAY_URL = "http://127.0.0.1:9"


def test_containerlab_sonic_session_selects_sonic_server() -> None:
    row = {
        "session_id": "sess-sonic",
        "agent_session_id": "opaque",
        "scenario_name": "isp_dfn-bwin",
        "backend": "containerlab",
        "scenario_params": {"device_profile": "sonic"},
    }
    with patch(
        "nika.utils.session_store.SessionStore.get_session",
        return_value=row,
    ):
        config = load_session_mcp_config(
            "sess-sonic", "isp_dfn-bwin", base_url=GATEWAY_URL
        )

    assert "containerlab_sonic_mcp_server" in config
    assert "containerlab_srl_mcp_server" not in config
    assert "kathara_frr_mcp_server" not in config


def test_containerlab_session_selects_srl_server() -> None:
    row = {
        "session_id": "sess-clab",
        "agent_session_id": "opaque",
        "scenario_name": "isp_pdh",
        "backend": "containerlab",
        "scenario_params": {},
    }
    with patch(
        "nika.utils.session_store.SessionStore.get_session",
        return_value=row,
    ):
        config = load_session_mcp_config("sess-clab", "isp_pdh", base_url=GATEWAY_URL)

    assert "containerlab_srl_mcp_server" in config
    assert "kathara_frr_mcp_server" not in config


def test_explicit_backend_overrides_session() -> None:
    row = {
        "session_id": "sess-clab",
        "agent_session_id": "opaque",
        "scenario_name": "isp_pdh",
        "backend": "containerlab",
        "scenario_params": {},
    }
    with patch(
        "nika.utils.session_store.SessionStore.get_session",
        return_value=row,
    ):
        config = load_session_mcp_config(
            "sess-clab",
            "isp_pdh",
            backend="kathara",
            base_url=GATEWAY_URL,
        )

    # Kathara routing uses base exec_shell; FRR MCP is RPKI-only.
    assert "kathara_base_mcp_server" in config
    assert "containerlab_srl_mcp_server" not in config
    assert "kathara_frr_mcp_server" not in config


def test_missing_session_keeps_scenario_default() -> None:
    with pytest.raises(ValueError, match="agent_session_id"):
        load_session_mcp_config("missing-session-id", "isp_pdh", base_url=GATEWAY_URL)
    config = select_session_servers("isp_pdh")

    assert "kathara_base_mcp_server" in config
    assert "containerlab_srl_mcp_server" not in config
    assert "kathara_frr_mcp_server" not in config


def test_rpki_scenario_selects_frr_server() -> None:
    config = select_session_servers("isp_abilene_ebgp_rpki")

    assert "kathara_frr_mcp_server" in config
