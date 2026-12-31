"""Run the documented SDK examples in separate phase processes."""

import json
import os
import subprocess
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agent import DiagnosisAgent
from tests.agent._assertions import read_messages

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "sdk/python/example"


def _run(workspace, phase="diagnosis", *, isolated=False):
    return subprocess.run(
        [
            sys.executable,
            "-B",
            *(["-S"] if isolated else []),
            "-m",
            "agent.runtime",
            phase,
        ],
        cwd=workspace,
        env={
            **os.environ,
            "AGENT_WORKSPACE": str(workspace),
            "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(EXAMPLE)]),
            "NO_PROXY": "127.0.0.1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_preview_and_blank_retry(tmp_path):
    task = json.loads((EXAMPLE / "task.json").read_text())
    path = tmp_path / "task.json"
    path.write_text(json.dumps(task))
    result = _run(tmp_path, isolated=True)
    assert result.returncode == 0, result.stderr
    report = tmp_path / "report.json"
    assert json.loads(report.read_text())["report"] == task["task_description"]
    assert [row["event"] for row in read_messages(tmp_path)] == [
        "agent_start",
        "agent_done",
    ]
    path.write_text(json.dumps(task | {"task_description": "   "}))
    result = _run(tmp_path, isolated=True)
    assert result.returncode and "empty report" in result.stderr
    assert not report.exists()
    assert read_messages(tmp_path)[-1]["event"] == "agent_error"


def test_logger_uses_phase_and_trace_dir(tmp_path, monkeypatch):
    workspace = tmp_path
    monkeypatch.setenv("AGENT_WORKSPACE", str(workspace))
    (workspace / "task.json").write_bytes((EXAMPLE / "task.json").read_bytes())
    agent = DiagnosisAgent("sess")
    agent.message_logger("submission").log("tool_error", {"error": "unavailable"})
    assert read_messages(workspace)[0]["phase"] == "submission"


def test_inherited_submitter_dependencies():
    from nika.agents.plugins import project_spec
    from nika.agents.sandbox.wheels import load_requirements
    from sdk.python.example.investigator import Investigator

    spec = project_spec(EXAMPLE)
    assert spec.class_path == "investigator:Investigator"
    assert Investigator.submit is DiagnosisAgent.submit
    sdk = tomllib.loads((EXAMPLE.parent / "pyproject.toml").read_text())
    dependencies = sdk["project"]["optional-dependencies"]["submission"]
    assert {"langchain", "langgraph", "mcp", "langchain-mcp-adapters"} <= {
        pin.split("==")[0] for pin in dependencies
    }
    assert set(dependencies) <= set(load_requirements(spec.requirements))


@pytest.mark.parametrize("failed", [False, True])
def test_investigator_tool_and_frozen_report(tmp_path, failed):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "id" not in request:
                self.send_response(202)
                self.end_headers()
                return
            if request["method"] == "initialize":
                result = {
                    "protocolVersion": request["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fixture", "version": "1"},
                }
            elif request["method"] == "tools/list":
                result = {
                    "tools": [{"name": "exec_shell", "inputSchema": {"type": "object"}}]
                }
            else:
                calls.append(
                    (self.headers["X-Test"], request["method"], request["params"])
                )
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": "budget exhausted" if failed else "eth1 DOWN ↓",
                        }
                    ],
                    "isError": failed,
                }
            body = json.dumps(
                {"jsonrpc": "2.0", "id": request["id"], "result": result}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        connection = {
            "transport": "http",
            "headers": {"X-Test": "session-marker"},
            "url": f"http://127.0.0.1:{server.server_port}/mcp",
        }
        task = json.loads((EXAMPLE / "task.json").read_text())
        task.update(
            agent_class="investigator:Investigator",
            mcp_servers={"kathara_base_mcp_server": connection},
        )
        (tmp_path / "task.json").write_text(json.dumps(task))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            result = _run(tmp_path)
        finally:
            server.shutdown()
            thread.join()
    assert len(calls) == 1, result.stderr
    header, method, params = calls[0]
    assert (header, method, params["name"]) == (
        "session-marker",
        "tools/call",
        "exec_shell",
    )
    assert params["arguments"] == {"host_name": "leaf_1", "command": "ip -brief link"}
    events = read_messages(tmp_path)
    assert [row["event"] for row in events] == [
        "agent_start",
        "tool_start",
        "tool_error" if failed else "tool_end",
        "agent_error" if failed else "agent_done",
    ]
    assert events[1]["tool_call_id"] == events[2]["tool_call_id"]
    assert "session-marker" not in str(events)
    path = tmp_path / "report.json"
    if failed:
        assert result.returncode and "budget exhausted" in events[2]["error"]
        assert not path.exists()
        return
    assert result.returncode == 0, result.stderr
    report = json.loads(path.read_text())["report"]
    assert events[2]["output"] == "eth1 DOWN ↓" and report.endswith(events[2]["output"])


def test_submission_requires_exact_report_and_model(tmp_path):
    task = json.loads((EXAMPLE / "task.json").read_text())
    task["agent_class"] = "investigator:Investigator"
    (tmp_path / "task.json").write_text(json.dumps(task))
    report = "leaf_1 ↓\n"
    (tmp_path / "report.json").write_text(json.dumps({"report": report}))
    context = tmp_path / "submission_context.json"
    for text, error in [
        (report + " ", "does not match"),
        (report, "needs a provider and a model"),
    ]:
        context.write_text(
            json.dumps(
                {"diagnosis_report": text, "fault_ontology": [], "resources": []}
            )
        )
        result = _run(tmp_path, "submission", isolated=True)
        assert result.returncode and error in result.stderr


def test_submission_passes_frozen_evidence_to_inherited_worker(agent_task, monkeypatch):
    from agent.byo.langgraph.phases import submission
    from agent.runtime.__main__ import main
    from agent.utils.mcp_client import session_mcp_config

    workspace = agent_task(
        agent_class="investigator:Investigator", model="test", llm_provider="openai"
    )
    monkeypatch.syspath_prepend(str(EXAMPLE))
    report = "  leaf_1 ↓\n"
    context = {"diagnosis_report": report, "fault_ontology": [], "resources": []}
    (workspace / "report.json").write_text(json.dumps({"report": report}))
    (workspace / "submission_context.json").write_text(json.dumps(context))

    async def submit(self, diagnosis_report, supplied, *, trace_dir):
        assert diagnosis_report == report and supplied == context
        assert Path(trace_dir) == workspace
        assert set(session_mcp_config("submission")) == {"task_mcp_server"}
        return "Submission success."

    monkeypatch.setattr(
        "agent.byo.langgraph.phases.base.load_model", lambda **kwargs: None
    )
    monkeypatch.setattr(submission.SubmissionPhase, "run", submit)
    main("submission")
    assert [(event["phase"], event["event"]) for event in read_messages(workspace)] == [
        ("submission", "agent_start"),
        ("submission", "agent_done"),
    ]
