"""Submission context stays out of reach until the host advances the phase."""

from __future__ import annotations

import io
import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from nika.agents import mcp_config as mcp_client
from nika.benchmark_engine import use_engine
from nika.benchmark_engine.protocol import AgentEndpoints, GatewayRequest
from nika.mcp.gateway.phase import phase_advance_token
from nika.mcp.gateway.session_registry import (
    clear_sessions,
    register_session,
)

pytestmark = pytest.mark.unit


def test_phase_token_is_reissued_after_reregistration(tmp_path: Path) -> None:
    clear_sessions()
    try:
        register_session(
            "sess-token",
            agent_session_id="opaque-token",
            scenario_name="simple_bgp",
            session_dir=str(tmp_path),
        )
        token = phase_advance_token("opaque-token")
        assert phase_advance_token("sess-token") == token
        register_session(
            "sess-token",
            agent_session_id="opaque-token",
            scenario_name="simple_bgp",
            session_dir=str(tmp_path),
        )
        assert phase_advance_token("sess-token") != token
    finally:
        clear_sessions()


@contextmanager
def _remote(*, phase_token="host-secret", gateway_url="http://gateway.test"):
    engine = Mock()
    engine.agent_endpoints.return_value = AgentEndpoints(
        gateway_url=gateway_url,
        agent_url="http://127.0.0.1:9099",
        phase_token=phase_token,
        session_token="session-secret",
        servers=["task_mcp_server"],
    )
    with (
        patch(
            "nika.utils.session_store.SessionStore.get_session",
            return_value={
                "session_id": "sess-remote",
                "agent_session_id": "remote-opaque",
            },
        ),
        use_engine(engine),
        mcp_client.engine_gateway("sess-remote", "/trial", GatewayRequest()),
    ):
        yield


def test_remote_advance_sends_phase_token(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_urlopen(request: Request, timeout: float = 10):
        captured["headers"] = {k.lower(): v for k, v in request.header_items()}
        captured["body"] = json.loads(request.data.decode("utf-8"))

        class _Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(
                    {
                        "submission_context": {
                            "diagnosis_report": "r",
                            "fault_ontology": [],
                            "resources": [],
                        }
                    }
                ).encode()

        return _Resp()

    monkeypatch.setattr(mcp_client.urllib.request, "urlopen", fake_urlopen)
    with _remote():
        mcp_client.begin_submission_mcp_phase("sess-remote", "r")
    assert captured["headers"]["nika-phase-token"] == "host-secret"
    assert captured["headers"]["x-session-id"] == "remote-opaque"
    assert captured["body"] == {"phase": "submission", "diagnosis_report": "r"}


def test_remote_advance_requires_token() -> None:
    with _remote(phase_token=""), pytest.raises(RuntimeError, match="phase token"):
        mcp_client.begin_submission_mcp_phase("sess-remote", "r")


def test_remote_advance_surfaces_gateway_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    def fake_urlopen(request: Request, timeout: float = 10):
        raise HTTPError(
            request.full_url,
            403,
            "Forbidden",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"error":"NIKA-Phase-Token is missing or invalid"}'),
        )

    monkeypatch.setattr(mcp_client.urllib.request, "urlopen", fake_urlopen)
    with _remote(), pytest.raises(RuntimeError, match="NIKA-Phase-Token"):
        mcp_client.begin_submission_mcp_phase("sess-remote", "report text")


@pytest.mark.parametrize(
    ("gateway_url", "expected"),
    [
        ("http://0.0.0.0:9100", "http://127.0.0.1:9100/mcp/task_mcp_server/mcp"),
        ("http://lab-host:9100", "http://lab-host:9100/mcp/task_mcp_server/mcp"),
    ],
)
def test_client_mcp_config_uses_host_facing_gateway(
    gateway_url: str, expected: str
) -> None:
    """Host-side submission must not dial the sandbox-only gateway address."""
    with _remote(gateway_url=gateway_url):
        config = mcp_client.load_session_mcp_config(
            "sess-remote", "", phase="submission"
        )
    server = config["task_mcp_server"]
    assert server["url"] == expected
    assert server["headers"] == {
        "X-Session-Id": "remote-opaque",
        "X-Session-Token": "session-secret",
    }
