"""Check one parallel mock-agent batch on three lightweight Kathara labs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from agent.protocols import DIAGNOSIS, SUBMISSION
from nika.config import sessions_dir
from nika.release.load_config import load_benchmark_input
from nika.utils.session_id import resolve_session_tag
from nika.utils.session_store import SessionStore
from nika.workflows.benchmark.trials import expand_trials, store_session_id_for_trial
from nika.workflows.eval.summary import collect_eval_summary
from tests.benchmark.trial_helpers import cleanup_benchmark_sessions, mini_cases_yaml
from tests.support.integration_pipeline import DEFAULT_INJECT_PARAMS

pytestmark = pytest.mark.e2e

_FAILURES = ("link_down", "link_flap", "link_detach")


@pytest.fixture(scope="module")
def batch(tmp_path_factory, docker_daemon):
    with TemporaryDirectory(dir=tmp_path_factory.getbasetemp()) as scratch:
        root = Path(scratch) / "results"
        config = mini_cases_yaml(
            Path(scratch) / "cases.yaml",
            [
                {
                    "scenario": "simple_bgp",
                    "failure": failure,
                    "topo_size": None,
                    "inject": DEFAULT_INJECT_PARAMS,
                }
                for failure in _FAILURES
            ],
        )
        trials = expand_trials(load_benchmark_input(config), n_trials=1)
        slots = {
            failure: root / "trials" / trial.trial_id
            for failure, trial in zip(_FAILURES, trials, strict=True)
        }
        try:
            proc = subprocess.run(
                [
                    "uv",
                    "run",
                    "python",
                    "-m",
                    "tests.support.nika_cli",
                    "benchmark",
                    "run",
                    "--config",
                    str(config),
                    "--batch-size",
                    "3",
                    "--agent",
                    "mock",
                    "--model",
                    "mock-v1",
                    "-n",
                    "5",
                    "-y",
                    "--result_dir",
                    str(root),
                    "--session-tag",
                    resolve_session_tag(context="test"),
                ],
                cwd=Path(__file__).resolve().parents[2],
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, proc.stdout + proc.stderr
            yield root, slots
        finally:
            cleanup_benchmark_sessions(root, trial_ids={t.trial_id for t in trials})


def _read(slot: Path, name: str) -> dict:
    return json.loads((slot / name).read_text(encoding="utf-8"))


def test_parallel_sessions_are_isolated_and_closed(batch):
    root, slots = batch
    assert len(set(slots.values())) == len(_FAILURES)
    store = SessionStore()
    ids = set()
    for slot in slots.values():
        run = _read(slot, "run.json")
        sid = run["session_id"]
        assert sid == store_session_id_for_trial(slot.name, root)
        assert sid not in ids
        ids.add(sid)
        assert run["scenario_name"] == "simple_bgp"
        assert run["agent_type"] == "mock"
        assert run["status"] == "finished"
        assert not (sessions_dir() / f"{sid}.json").exists()
        with pytest.raises(FileNotFoundError):
            store.get_session(sid)


def test_parallel_agent_reports_only_its_own_fault(batch):
    _, slots = batch
    for failure, slot in slots.items():
        truth = _read(slot, "ground_truth.json")
        assert truth["is_anomaly"]
        assert failure in {cause["fault_type"] for cause in truth["root_causes"]}
        submission = _read(slot, "submission.json")
        assert submission["is_anomaly"] == truth["is_anomaly"]
        assert {cause["fault_type"] for cause in submission["root_causes"]} == {failure}

        trace = (slot / "messages.jsonl").read_text(encoding="utf-8")
        events = [json.loads(line) for line in trace.splitlines() if line.strip()]
        assert {DIAGNOSIS, SUBMISSION} <= {event["phase"] for event in events}
        assert "submit" in {
            event["tool"]["name"]
            for event in events
            if event.get("event") == "tool_start" and "tool" in event
        }

        metrics = _read(slot, "eval_metrics.json")
        assert {"localization_accuracy", "localization_f1", "rca_f1"} <= metrics.keys()
        assert metrics["detection_score"] == metrics["rca_accuracy"] == 1.0
        assert metrics["tool_calls"] > 0
        assert not (slot / "llm_judge.json").exists()


def test_eval_summary_aggregates_batch(batch):
    root, slots = batch
    summary = collect_eval_summary(results_dir=str(root)).csv_path
    text = summary.read_text(encoding="utf-8")
    for slot in slots.values():
        assert _read(slot, "run.json")["session_id"] in text
        assert not (slot / "llm_judge.json").exists()
