"""Trial ownership across startup, scheduled execution, and grading."""

import ast
import json
import os
import subprocess
import sys
from importlib.util import resolve_name
from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest

from nika import config
from nika.engine_protocol import AgentTask, TrialHandle, TrialRequest
from nika.net_env.isp.traffic.models import (
    TrafficFlow,
    TrafficInterval,
    TrafficMatrixSeries,
)
from nika.net_env.isp.traffic.od import series_to_od_dicts
from nika.utils.lifecycle import LifecycleTrace
from nika.utils.session_store import launcher_nonce
from nika.workflows.benchmark import attempt
from nika.workflows.benchmark import trial_execution as execution
from nika.workflows.eval.session import TrialChanged

pytestmark = pytest.mark.unit


def test_results_root_without_run_config(tmp_path):
    # Start clean because the test harness already loaded the full run schema.
    probe = """
import os, sys
from pathlib import Path
from nika import config
config.REPO_ROOT = Path.cwd()
root = config.REPO_ROOT
os.environ['NIKA_RUN_CONFIG'] = 'settings.yaml'
path = root / 'settings.yaml'
assert config.resolve_results_root() == root / 'results'
for content in ('', '{}', 'nika: {}'):
    path.write_text(content)
    assert config.resolve_results_root() == root / 'results'
path.write_text('nika: {result_dir: "  sub/../custom  "}')
assert config.resolve_results_root(' ') == root / 'custom'
for content in ('[', '[]', 'nika: null', 'nika: {result_dir: 42}', 'nika: {result_dir: "  "}'):
    path.write_text(content)
    assert config.resolve_results_root('explicit') == root / 'explicit'
    assert config.resolve_results_root(strict=False) == root / 'results'
    try:
        config.resolve_results_root(strict=True)
    except ValueError:
        pass
    else:
        raise AssertionError(content)
assert 'nika.run_config' not in sys.modules
"""
    subprocess.run(
        [sys.executable, "-B", "-c", probe],
        check=True,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        timeout=20,
    )


def test_no_deferred_return_import(subtests):
    """Include local imports and type guards when checking dependency direction."""
    for source, forbidden in (
        ("nika.config", "nika.run_config"),
        ("nika.utils.session_artifacts", "nika.utils.session_store"),
        ("nika.net_env.isp.traffic.models", "nika.net_env.isp.traffic.od"),
        ("nika.workflows.benchmark.attempt", "nika.workflows.eval.session"),
        ("nika.workflows.benchmark.trial_record", "nika.workflows.eval.session"),
        ("nika.workflows.eval.session", "nika.workflows.benchmark.trials"),
    ):
        with subtests.test(source=source, forbidden=forbidden):
            imports = _source_imports(source)
            assert not any(
                name == forbidden or name.startswith(forbidden + ".")
                for name in imports
            )


def _source_imports(source):
    path = config.REPO_ROOT / "src" / Path(*source.split(".")).with_suffix(".py")
    imports = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name(
                "." * node.level + (node.module or ""), source.rpartition(".")[0]
            )
            imports.add(module)
            imports.update(f"{module}.{alias.name}" for alias in node.names)
    return imports


def test_od_conversion_keeps_both_entry_points():
    flows = (TrafficFlow("A", "B", 2), TrafficFlow("B", "B", 9))
    series = TrafficMatrixSeries("test", "demands", (TrafficInterval(0, 5, flows),))
    assert series.to_od_dicts(scale=2) == [{"pc_a": {"pc_b": 4}}]
    assert series_to_od_dicts(series, device_by_node={"A": "x", "B": "y"}) == [
        {"pc_x": {"pc_y": 2}}
    ]


def test_registration_collision_restores_nonce(tmp_path):
    engine = Mock()

    def collide(request):
        assert launcher_nonce.get() == "worker"
        raise FileExistsError

    engine.start_trial.side_effect = collide
    request = TrialRequest(task={}, session_id="slot", trial_dir=str(tmp_path))
    token = attempt.generation.set("worker")
    previous = launcher_nonce.get()
    try:
        with pytest.raises(TrialChanged):
            execution._start_trial(
                engine,
                request,
                {},
                LifecycleTrace(
                    trial_id="slot",
                    run_id=None,
                    setup_mode="fresh",
                    session_dir=tmp_path,
                ),
            )
        assert launcher_nonce.get() == previous
        assert not (tmp_path / "run.json").exists()
    finally:
        attempt.generation.reset(token)


def test_failed_start_records_the_deployment_error(tmp_path, monkeypatch):
    """An older engine's leftover runtime record does not turn a failed start into lost ownership."""
    monkeypatch.setenv(config.ENV_STATE_DIR, str(tmp_path / "state"))
    from nika.utils.session_store import SessionStore

    slot = tmp_path / "slot"
    engine = Mock()

    def fail(request):
        # Engines before the launcher nonce register the session without it.
        SessionStore().create_session(
            {"session_id": "slot", "agent_session_id": "a-1", "session_dir": str(slot)}
        )
        raise RuntimeError("clab deploy failed")

    engine.start_trial.side_effect = fail
    request = TrialRequest(task={}, session_id="slot", trial_dir=str(slot))
    token = attempt.generation.set("worker")
    try:
        with pytest.raises(RuntimeError, match="clab deploy failed"):
            execution._start_trial(
                engine,
                request,
                {},
                LifecycleTrace(
                    trial_id="slot", run_id=None, setup_mode="fresh", session_dir=slot
                ),
            )
        run = json.loads((slot / "run.json").read_text())
        assert run["status"] == "error" and run["session_id"] == "slot"
    finally:
        attempt.generation.reset(token)


@pytest.fixture
def scheduled_trial(tmp_path, monkeypatch):
    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path / "state"))
    engine = Mock()
    handle = TrialHandle(
        session_id="slot", agent_session_id="worker", trial_dir=str(tmp_path)
    )
    engine.start_trial.return_value = handle
    engine.begin.return_value = AgentTask(task_description="diagnose", scheduled=True)
    monkeypatch.setattr(execution, "benchmark_engine", lambda: engine)
    monkeypatch.setattr(execution, "engine_record", lambda *args: {})

    def run(batch=False):
        return execution._run_engine_trial(
            {"task": {}},
            facts={},
            scheduled=True,
            summary="case",
            agent_type="mock",
            llm_provider=None,
            model=None,
            max_steps=None,
            result_dir=str(tmp_path),
            session_tag=None,
            release_meta=None,
            trial_id="case__t01" if batch else None,
            trial_index=None,
            case_key=None,
        )

    with patch("nika.benchmark_engine.schedule.EngineSessionScheduler") as scheduler:
        yield run, engine, scheduler.return_value


def test_direct_grade_error_never_restarts_teardown(
    scheduled_trial, tmp_path, monkeypatch
):
    run, engine, scheduler = scheduled_trial

    def agent(**kwargs):
        assert json.loads((tmp_path / "run.json").read_text())["ready"]
        kwargs["diagnosis_ready"]()
        (tmp_path / "submission.json").write_text("{}")

    monkeypatch.setattr(execution, "start_agent", agent)
    grade = Mock(side_effect=RuntimeError("grading"))
    monkeypatch.setattr(execution, "score_trial", grade)
    with pytest.raises(RuntimeError, match="grading"):
        run()
    assert scheduler.method_calls == [
        call.prepare(),
        call.start(),
        call.wait_agent_start(),
        call.raise_if_failed(),
        call.close(),
    ]
    engine.stop_trial.assert_called_once_with(
        engine.start_trial.return_value, status="finished"
    )
    assert grade.call_args.kwargs["complete"] is True
    assert json.loads((tmp_path / "run.json").read_text())["outcome"] == "error"


def test_prepare_failure_closes_scheduler_without_grading(scheduled_trial, monkeypatch):
    run, _, scheduler = scheduled_trial
    scheduler.prepare.side_effect = RuntimeError("prepare")
    scheduler.close.side_effect = RuntimeError("cleanup")
    close = Mock()
    monkeypatch.setattr(execution, "_close_quietly", close)
    finish = Mock()
    monkeypatch.setattr(execution, "_finish_batch_trial", finish)
    with pytest.raises(RuntimeError, match="prepare") as error:
        run(batch=True)
    assert error.value.__notes__ == ["Schedule cleanup failed: cleanup"]
    scheduler.close.assert_called_once_with()
    close.assert_called_once()
    finish.assert_not_called()


@pytest.mark.parametrize("outcome", ["agent_failed", "infra_failed"])
def test_ready_batch_preserves_retry_policy(scheduled_trial, monkeypatch, outcome):
    run, engine, scheduler = scheduled_trial
    error = RuntimeError("agent")
    monkeypatch.setattr(execution, "start_agent", Mock(side_effect=error))
    finish = Mock(return_value=outcome)
    monkeypatch.setattr(execution, "_finish_batch_trial", finish)
    if outcome == "infra_failed":
        with pytest.raises(RuntimeError, match="agent"):
            run(batch=True)
    else:
        assert run(batch=True)[0] == "slot"
    scheduler.close.assert_called_once_with()
    finish.assert_called_once()
    assert finish.call_args.kwargs["error"] is error
    assert finish.call_args.kwargs["handle"] is engine.start_trial.return_value
