"""DiagnosisAgent contract: bookends, ERROR policy, submission modes, phase runner."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent.base import DiagnosisAgent, max_steps_report
from agent.runtime.__main__ import main as run_phase
from agent.utils.loggers import MessageLogger
from agent.utils.submission_context import submission_user_prompt
from agent.utils.template import OVERALL_DIAGNOSIS_PROMPT, SUBMIT_PROMPT_TEMPLATE
from nika.agents.pipeline import AgentTimeoutError
from nika.agents.registry import get_agent_spec, run_agent
from nika.evaluation.report_mapper import MapperModel, ReportMapper
from tests.agent._assertions import read_messages

pytestmark = pytest.mark.unit


class _Agent(DiagnosisAgent):
    def __init__(self, trace_dir: Path, report: str) -> None:
        self.session_id = "sess"
        self.scenario_name = "scenario"
        self.trace_dir = str(trace_dir)
        self.stream_output = False
        self.report = report
        self.submitted: str | None = None

    async def diagnose(self, task_description: str) -> str:
        return self.report

    async def submit(self, diagnosis_report: str, context: dict) -> str:
        self.submitted = diagnosis_report
        return "ok"


def _events(trace_dir: Path) -> list[tuple[str, str]]:
    return [(row["phase"], row["event"]) for row in read_messages(trace_dir)]


@pytest.mark.parametrize(
    ("report", "match"),
    [
        ("ERROR: diagnosis phase exited with code 1", "exited with code 1"),
        ("  \n", "empty report"),
    ],
)
def test_error_report_fails_before_submission(
    tmp_path: Path, monkeypatch, report: str, match: str
) -> None:
    advanced: list[str] = []
    monkeypatch.setattr(
        "nika.agents.mcp_config.begin_submission_mcp_phase",
        lambda sid, report: advanced.append(report) or {},
    )
    agent = _Agent(tmp_path, report)
    with pytest.raises(RuntimeError, match=match):
        run_agent(agent, "task", timeout_sec=0)
    assert not advanced and agent.submitted is None
    assert _events(tmp_path) == [
        ("diagnosis", "agent_start"),
        ("diagnosis", "agent_error"),
    ]


def test_run_freezes_report_then_submits(tmp_path: Path, monkeypatch) -> None:
    advanced: list[str] = []
    monkeypatch.setattr(
        "nika.agents.mcp_config.begin_submission_mcp_phase",
        lambda sid, report: advanced.append(report) or {"resources": []},
    )
    report = "  pc1 eth0 down\n  loss → 100%\n"
    agent = _Agent(tmp_path, report)
    run_agent(agent, "task", timeout_sec=0)
    assert advanced == [report]
    assert agent.submitted == report
    assert _events(tmp_path) == [
        ("diagnosis", "agent_start"),
        ("diagnosis", "agent_done"),
        ("submission", "agent_start"),
        ("submission", "agent_done"),
    ]


class _Mapper(ReportMapper):
    async def submit(self, report: str, context: dict, **_: object) -> str:
        return f"Submitted: {report}"


def test_report_mapper_replaces_agent_submit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "nika.agents.mcp_config.begin_submission_mcp_phase",
        lambda sid, report: {"resources": []},
    )
    agent = _Agent(tmp_path, "pc1 eth0 down")
    mapper = _Mapper(models=[MapperModel(llm=None, provider="custom", model="m")])
    run_agent(agent, "task", timeout_sec=0, report_mapper=mapper)
    assert agent.submitted is None
    rows = read_messages(tmp_path)
    start = next(r for r in rows if r["phase"] == "submission")
    assert (
        start["event"] == "agent_start" and start["submission_mode"] == "unstructured"
    )


@pytest.mark.parametrize("provider", ["custom", "deepseek"])
async def test_default_submission_uses_anthropic_proxy(
    agent_task, monkeypatch, provider
):
    from agent.byo.langgraph.phases.submission import SubmissionPhase

    agent_task(llm={"temperature": 0.3})
    for name in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://proxy.invalid")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "proxy-token")

    async def run(self, report, context, *, trace_dir):
        assert self.llm.anthropic_api_url == "http://proxy.invalid"
        assert self.llm.anthropic_api_key.get_secret_value() == "proxy-token"
        assert self.llm.model == "served-model"
        assert self.llm.temperature == 0.3
        assert self.max_steps == 7
        return report

    monkeypatch.setattr(SubmissionPhase, "run", run)
    agent = DiagnosisAgent("sess", "served-model", llm_provider=provider, max_steps=7)
    assert await agent.submit("frozen report", {}) == "frozen report"
    assert agent.llm_provider == provider


def test_max_steps_report_keeps_latest_text_or_fails(tmp_path: Path) -> None:
    logger = MessageLogger(phase="diagnosis", session_dir=str(tmp_path))
    assert max_steps_report(logger, max_steps=3, latest_text=" bgp down ") == "bgp down"
    assert max_steps_report(logger, max_steps=3, latest_text="").startswith("ERROR:")
    assert _events(tmp_path) == [("diagnosis", "max_steps_reached")] * 2


class _RunnerAgent(DiagnosisAgent):
    """Agent the sandbox runner builds from ``task.json``."""

    def __init__(self, session_id: str, /, *, model: str, stream_output: bool):
        super().__init__(session_id, model=model, stream_output=stream_output)

    async def diagnose(self, task_description: str) -> str:
        return f"{self.model} saw {task_description}"

    async def submit(self, diagnosis_report: str, context: dict) -> str:
        assert diagnosis_report == context["diagnosis_report"]
        return f"submitted {diagnosis_report} with {len(context['resources'])}"


@pytest.fixture
def runner_workspace(agent_task):
    return agent_task(
        agent_class=f"{__name__}:_RunnerAgent",
        model="m1",
        llm_provider="custom",
        task_description="bgp down\n  邻居 192.0.2.1\n",
        stream_output=False,
    )


@pytest.fixture
def frozen_workspace(runner_workspace):
    workspace = runner_workspace
    run_phase("diagnosis")
    report = json.loads((workspace / "report.json").read_text())["report"]

    (workspace / "submission_context.json").write_text(
        json.dumps(
            {
                "diagnosis_report": report,
                "fault_ontology": [],
                "resources": [{"id": "node/r1", "kind": "node"}],
            }
        )
    )
    return workspace


def test_runner_runs_one_phase_per_process(frozen_workspace) -> None:
    """Diagnosis leaves report.json; submission reads it and the host context."""
    workspace = frozen_workspace
    report = json.loads((workspace / "report.json").read_text())["report"]
    assert report == "m1 saw bgp down\n  邻居 192.0.2.1\n"
    run_phase("submission")
    events = _events(workspace)
    assert events == [
        ("diagnosis", "agent_start"),
        ("diagnosis", "agent_done"),
        ("submission", "agent_start"),
        ("submission", "agent_done"),
    ]


def test_submission_rejects_a_different_frozen_report(frozen_workspace):
    path = frozen_workspace / "report.json"
    report = json.loads(path.read_text())["report"]
    path.write_text(json.dumps({"report": report.strip()}))
    with pytest.raises(ValueError, match="submission_context.json.*report.json"):
        run_phase("submission")
    assert _events(frozen_workspace) == [
        ("diagnosis", "agent_start"),
        ("diagnosis", "agent_done"),
    ]


@pytest.mark.parametrize(
    ("phase", "method", "invalid"),
    [("diagnosis", "diagnose", {"bad": "report"}), ("submission", "submit", None)],
)
def test_runner_only_invalidates_old_report_on_diagnosis(
    frozen_workspace, monkeypatch, phase, method, invalid
):
    path = frozen_workspace / "report.json"
    first = path.read_bytes()
    monkeypatch.setattr(_RunnerAgent, method, AsyncMock(return_value=invalid))
    with pytest.raises(TypeError, match=f"{phase} must return text"):
        run_phase(phase)
    assert _events(frozen_workspace)[-2:] == [
        (phase, "agent_start"),
        (phase, "agent_error"),
    ]
    if phase == "submission":
        assert path.read_bytes() == first
    else:
        assert not path.exists()


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize(
    "task",
    [
        {"todo": "unrelated"},
        {
            "session_id": "sess",
            "agent_class": "agent.base:DiagnosisAgent",
            "task_description": "task",
            "mcp_servers": {},
            "stream_output": "false",
        },
    ],
)
def test_bad_task_only_invalidates_report_in_explicit_workspace(
    tmp_path, monkeypatch, explicit, task
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_WORKSPACE", str(tmp_path) if explicit else "")
    (tmp_path / "task.json").write_text(json.dumps(task))
    report = tmp_path / "report.json"
    report.write_text('{"report":"previous"}')
    with pytest.raises(TypeError):
        run_phase("diagnosis")
    assert report.exists() is not explicit


@pytest.mark.parametrize("unwritable", [False, True])
def test_runner_preserves_worker_exception(runner_workspace, monkeypatch, unwritable):
    trace = runner_workspace / "messages.jsonl"
    failure = RuntimeError("provider failed \ud800")

    async def diagnose(self, prompt):
        if unwritable:
            trace.unlink()
            trace.mkdir()
        raise failure

    monkeypatch.setattr(_RunnerAgent, "diagnose", diagnose)
    with pytest.raises(RuntimeError) as error:
        run_phase("diagnosis")
    assert error.value is failure
    if unwritable:
        assert "agent_error" in failure.__notes__[0]
    else:
        assert read_messages(runner_workspace)[-1]["error"] == str(failure)


@pytest.mark.parametrize(
    ("harness", "worker"),
    [
        ("cli.codex", "codex_worker.CodexWorker"),
        ("cli.claude", "claude_worker.ClaudeWorker"),
        ("cli.dsh", "dsh_worker.DshWorker"),
        ("cli.opencode", "opencode_worker.OpenCodeWorker"),
        ("sdk.codex_sdk", "worker.CodexSdkWorker"),
        ("sdk.claude_sdk", "worker.ClaudeSdkWorker"),
    ],
)
def test_harness_phase_prompts(agent_task, monkeypatch, harness, worker):
    """Only submission sees the report and frozen catalog. SDKs split system and user turns."""
    prompts = []

    async def capture(self, prompt):
        assert self.max_steps == 7
        prompts.append((self.phase, getattr(self, "system_prompt", None), prompt))
        return "r1 is down"

    monkeypatch.setattr(f"agent.{harness}.{worker}.run", capture)
    workspace = agent_task(
        agent_class=get_agent_spec(harness).class_path,
        llm_provider="openai",
        model="gpt-5.4-mini",
        max_steps=7,
        task_description="Check BGP",
        stream_output=False,
    )
    run_phase("diagnosis")
    context = {
        "diagnosis_report": "r1 is down",
        "fault_ontology": [],
        "resources": [{"id": "node/r1"}],
    }
    (workspace / "submission_context.json").write_text(json.dumps(context))
    run_phase("submission")
    expected = [
        ("diagnosis", OVERALL_DIAGNOSIS_PROMPT, "Task: Check BGP"),
        (
            "submission",
            SUBMIT_PROMPT_TEMPLATE,
            submission_user_prompt("r1 is down", context),
        ),
    ]
    if harness.startswith("cli."):
        expected = [
            (phase, None, f"{system}\n\n{user}") for phase, system, user in expected
        ]
    assert prompts == expected


@pytest.mark.parametrize("expire_run_budget", [True, False])
def test_agent_timeout_preserves_provider_errors(
    tmp_path: Path, expire_run_budget: bool
) -> None:
    class SlowAgent(_Agent):
        async def diagnose(self, task_description: str) -> str:
            if expire_run_budget:
                await asyncio.Event().wait()
            raise TimeoutError("provider timed out")

    agent = SlowAgent(tmp_path, "unused")
    expected = AgentTimeoutError if expire_run_budget else TimeoutError
    with pytest.raises(expected) as error:
        run_agent(agent, "task", timeout_sec=0.05 if expire_run_budget else 10)
    if expire_run_budget:
        assert error.value.__context__ is None
    else:
        assert str(error.value) == "provider timed out"
    assert agent.submitted is None
