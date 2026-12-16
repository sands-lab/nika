from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from nika.mcp.gateway.app import create_gateway_app
from nika.mcp.gateway.phase import phase_advance_token
from nika.mcp.gateway.session_registry import (
    clear_sessions,
    get_session,
    register_session,
)
from nika.mcp.submission import fault_candidates
from nika.utils.session_store import SessionStore


def _phase_headers() -> dict[str, str]:
    return {
        "X-Session-Id": "opaque",
        "NIKA-Phase-Token": phase_advance_token("sess-1"),
    }


pytestmark = pytest.mark.unit


class GatewayPhaseRouteTest:
    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path: Path, monkeypatch) -> None:
        store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
        store.create_session(
            {
                "session_id": "sess-1",
                "scenario_name": "simple_bgp",
                "fault_ontology": ["link_down"],
            }
        )
        monkeypatch.setattr("nika.mcp.submission.SessionStore", lambda: store)
        clear_sessions()
        yield
        clear_sessions()

    @pytest.fixture
    def client(self, tmp_path: Path) -> TestClient:
        register_session(
            "sess-1",
            agent_session_id="opaque",
            scenario_name="simple_bgp",
            session_dir=str(tmp_path),
        )
        return TestClient(create_gateway_app())

    def test_advance_phase_freezes_diagnosis_report(
        self, tmp_path: Path, client
    ) -> None:
        path = tmp_path / "messages.jsonl"
        path.write_text('{"event":"agent_start"}', encoding="utf-8")
        report = "link down on pc1\u0085next\u2028line\u2029paragraph\n"
        response = client.post(
            "/gateway/sessions/opaque/phase",
            headers=_phase_headers(),
            json={"phase": "submission", "diagnosis_report": report},
        )
        assert response.status_code == 200
        assert response.json()["phase"] == "submission"
        context = response.json()["submission_context"]
        # Every launch mode offers the same fixed candidate set.
        assert [item["id"] for item in context["fault_ontology"]] == fault_candidates()
        assert "node/pc1" in {item["id"] for item in context["resources"]}

        with path.open(encoding="utf-8") as trace:
            first, event = map(json.loads, trace)
        assert first == {"event": "agent_start"}
        assert event["event"] == "diagnosis_frozen"
        assert event["report"] == report
        assert context["diagnosis_report"] == event["report"]

        response = client.post(
            "/gateway/sessions/opaque/phase",
            headers=_phase_headers(),
            json={"phase": "diagnosis"},
        )
        assert response.status_code == 409
        assert "submission_context" not in response.json()
        assert get_session("sess-1").phase == "submission"

    def test_advance_phase_rejects_submission_without_freeze(self, client) -> None:
        response = client.post(
            "/gateway/sessions/opaque/phase",
            headers=_phase_headers(),
            json={"phase": "submission"},
        )
        assert response.status_code == 400
        assert "diagnosis_report" in response.json()["error"]
        assert "submission_context" not in response.json()
        assert get_session("sess-1").phase == "diagnosis"

    def test_advance_phase_allows_idempotent_advance_after_freeze(
        self, tmp_path: Path, client
    ) -> None:
        report = "already\u2028frozen"
        path = tmp_path / "messages.jsonl"
        frozen = (
            json.dumps(
                {"phase": "diagnosis", "event": "diagnosis_frozen", "report": report},
                ensure_ascii=False,
            )
            + "\n"
        )
        path.write_text(frozen, encoding="utf-8")
        response = client.post(
            "/gateway/sessions/opaque/phase",
            headers=_phase_headers(),
            json={"phase": "submission"},
        )
        assert response.status_code == 200
        assert response.json()["phase"] == "submission"
        context = response.json()["submission_context"]
        repeated = client.post(
            "/gateway/sessions/opaque/phase",
            headers=_phase_headers(),
            json={"phase": "submission", "diagnosis_report": "replacement"},
        )
        assert repeated.status_code == 200
        assert repeated.json()["submission_context"] == context
        assert context["diagnosis_report"] == report
        assert path.read_text(encoding="utf-8") == frozen

    def test_health_endpoint(self) -> None:
        client = TestClient(create_gateway_app())
        response = client.get("/gateway/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"

    def test_advance_phase_requires_host_phase_token(
        self, tmp_path: Path, client
    ) -> None:
        """The agent knows its session id. That alone must not open submission."""
        body = {"phase": "submission", "diagnosis_report": "link down on pc1"}
        for headers in (
            {"X-Session-Id": "opaque"},
            {"X-Session-Id": "opaque", "NIKA-Phase-Token": "guess"},
        ):
            response = client.post(
                "/gateway/sessions/opaque/phase",
                headers=headers,
                json=body,
            )
            assert response.status_code == 403
            assert "submission_context" not in response.json()
        assert get_session("sess-1").phase == "diagnosis"
        assert not (tmp_path / "messages.jsonl").exists()
