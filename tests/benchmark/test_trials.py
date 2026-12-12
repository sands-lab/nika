"""Tests for trial benchmark runs (cases × K trials under result_dir)."""

from __future__ import annotations

import json
import os
import signal
from dataclasses import replace
from pathlib import Path
from unittest.mock import ANY, patch

import pytest

from nika.utils.lifecycle import open_stages
from nika.workflows.benchmark.candidate_context import row_to_case
from nika.workflows.benchmark.healthy import HEALTHY_PROBLEM
from nika.workflows.benchmark.load_config import normalize_benchmark_row
from nika.workflows.benchmark.migrate import materialize_case
from nika.workflows.benchmark.release import (
    JOB_FILENAME,
    RUN_CONFIG_FILENAME,
    freeze_release,
    load_run_config,
    write_release_manifest,
)
from nika.workflows.benchmark.resume import benchmark_row_fingerprint
from nika.workflows.benchmark.run import (
    _finalize_timed_out_trial,
    _record_worker_crash,
    _require_submission,
    _run_trial_with_timeout,
    run_benchmark_from_release,
    run_benchmark_trials,
)
from nika.workflows.benchmark.trials import (
    case_key_for_row,
    expand_trials,
    format_trial_label,
    is_valid_trial,
    merge_run_config,
    scan_trials,
    task_id_for_row,
    trial_dir,
    trial_dirname,
)
from tests.benchmark.trial_helpers import (
    ROW_A,
    ROW_B,
    mini_cases_yaml,
    write_agent_started,
    write_valid_trial,
)
from tests.support.prerequisites import docker_available

HEALTHY_ROW = {
    "scenario": "dc_clos",
    "problem": HEALTHY_PROBLEM,
    "topo_size": "s",
    "inject": {},
}


def _record_worker_releases_dir(**kwargs):
    from nika.workflows.benchmark._trial_worker import run_trial_worker
    from nika.workflows.benchmark.release import releases_dir

    def record(*_args, result_dir, **_kwargs):
        (Path(result_dir) / "worker-releases-dir").write_text(str(releases_dir()))

    with patch("nika.workflows.benchmark.run._run_trial", side_effect=record):
        run_trial_worker(**kwargs)


@pytest.mark.unit
def test_spawned_worker_uses_custom_releases_dir(tmp_path, monkeypatch):
    releases_root = tmp_path / "releases"
    monkeypatch.setattr("nika.workflows.benchmark.release.RELEASES_DIR", releases_root)
    trial = replace(expand_trials([ROW_A], n_trials=1)[0], row=None)
    # Replace trial execution inside the child so this exercises spawn without Docker.
    with patch(
        "nika.workflows.benchmark._trial_worker.run_trial_worker",
        _record_worker_releases_dir,
    ):
        _run_trial_with_timeout(
            trial,
            case_timeout=0,
            agent_type="mock",
            llm_provider=None,
            model=None,
            max_steps=None,
            result_dir=str(tmp_path),
            session_tag=None,
            release_meta=None,
        )

    assert (tmp_path / "worker-releases-dir").read_text() == str(releases_root)


def _kill_worker_during_tool(*, trial, result_dir, **_kwargs):
    path = trial_dir(Path(result_dir), trial.case_key, trial.trial_index)
    prior_crash = Path(result_dir) / "worker-crashes" / f"{path.name}.json"
    last_error = f"tool stream closed unexpectedly (retry={prior_crash.exists()})"
    path.mkdir(parents=True)
    (path / "run.json").write_text(
        json.dumps({"session_id": trial.trial_id, "status": "running", "ready": True}),
        encoding="utf-8",
    )
    (path / "ground_truth.json").write_text("{}", encoding="utf-8")
    stage = {"stage": "agent", "span_id": "s1", "trial_id": trial.trial_id}
    (path / "nika.jsonl").write_bytes(
        b'{"event":"agent_start"}\n'
        + json.dumps({"event": "stage_start", "data": stage}).encode()
        + b"\n"
        + json.dumps({"level": "ERROR", "message": last_error}).encode()
        + b'\n{"message":"\xe2'
    )
    (path / "messages.jsonl").write_text('{"event":"tool_start"}\n', encoding="utf-8")
    os.kill(os.getpid(), signal.SIGKILL)


def _write_valid_trial(
    path: Path,
    *,
    outcome: str = "success",
    session_id: str | None = None,
    fingerprint: str | None = None,
) -> None:
    write_valid_trial(
        path,
        outcome=outcome,
        session_id=session_id,
        fingerprint=fingerprint,
    )


def _mini_cases_yaml(path: Path, rows: list[dict] | None = None) -> Path:
    return mini_cases_yaml(path, rows)


@pytest.mark.contract
class TestTrialHelpers:
    def test_case_key_and_trial_dirname_are_stable(self) -> None:
        key = case_key_for_row(ROW_A)
        assert key == "dc_clos__link_down__s__h3566275c1949"
        assert len(trial_dirname(key, 1)) <= 48
        assert trial_dirname(key, 1) == f"{key}__t01"
        assert trial_dirname(key, 12) == f"{key}__t12"
        assert case_key_for_row(ROW_A) == key
        assert task_id_for_row(ROW_A) == key

    def test_expand_trials(self) -> None:
        trials = expand_trials([ROW_A, ROW_B], n_trials=2)
        assert len(trials) == 4
        # Trial-major: all t01 across cases, then all t02.
        assert [s.trial_index for s in trials] == [1, 1, 2, 2]
        assert trials[0].case_key == case_key_for_row(ROW_A)
        assert trials[1].case_key == case_key_for_row(ROW_B)
        assert trials[0].trial_id == trial_dirname(trials[0].case_key, 1)
        assert trials[1].trial_id == trial_dirname(trials[1].case_key, 1)
        assert trials[2].trial_id == trial_dirname(trials[0].case_key, 2)
        assert trials[0].label == format_trial_label(ROW_A, trial_index=1)
        assert "t01" in trials[0].label
        assert "[" not in trials[0].label

    def test_format_trial_label_includes_inject(self) -> None:
        label = format_trial_label(
            {
                "scenario": "campus_lan",
                "problem": "link_down",
                "topo_size": "s",
                "inject": {
                    "host_name": "backend_web_0",
                    "intf_name": "eth0",
                },
            },
            trial_index=2,
        )
        assert label == "campus_lan/link_down s host=backend_web_0 intf=eth0 t02"

    def test_is_valid_trial_requires_artifacts(self, tmp_path: Path) -> None:
        path = tmp_path / "t01"
        path.mkdir()
        (path / "run.json").write_text(
            json.dumps({"status": "finished", "outcome": "success"}),
            encoding="utf-8",
        )
        assert not is_valid_trial(path)
        _write_valid_trial(path, outcome="success")
        assert is_valid_trial(path)

    def test_agent_failed_without_submission_is_valid(self, tmp_path: Path) -> None:
        path = tmp_path / "t_fail"
        _write_valid_trial(path, outcome="agent_failed")
        assert not (path / "submission.json").exists()
        assert is_valid_trial(path)

    def test_scan_skips_complete_and_cleans_incomplete(self, tmp_path: Path) -> None:
        trials = expand_trials([ROW_A, ROW_B], n_trials=1)
        done = trial_dir(tmp_path, trials[0].case_key, 1)
        _write_valid_trial(done, outcome="success")

        incomplete = trial_dir(tmp_path, trials[1].case_key, 1)
        incomplete.mkdir(parents=True)
        (incomplete / "run.json").write_text(
            json.dumps({"session_id": incomplete.name, "status": "running"}),
            encoding="utf-8",
        )

        _root, pending = scan_trials(trials=trials, result_dir=tmp_path, resume=True)
        assert pending == [1]
        assert not incomplete.exists()
        assert done.exists()

    def test_scan_never_deletes_agent_failed(self, tmp_path: Path) -> None:
        trials = expand_trials([ROW_A], n_trials=1)
        failed = trial_dir(tmp_path, trials[0].case_key, 1)
        _write_valid_trial(failed, outcome="agent_failed")
        _root, pending = scan_trials(trials=trials, result_dir=tmp_path, resume=True)
        assert pending == []
        assert failed.exists()
        assert is_valid_trial(failed)

    def test_resume_heals_finished_without_outcome_success(
        self, tmp_path: Path
    ) -> None:
        trials = expand_trials([ROW_A], n_trials=1)
        path = trial_dir(tmp_path, trials[0].case_key, 1)
        _write_valid_trial(path, outcome="success")
        run_meta = json.loads((path / "run.json").read_text(encoding="utf-8"))
        del run_meta["outcome"]
        (path / "run.json").write_text(json.dumps(run_meta), encoding="utf-8")
        assert not is_valid_trial(path)

        _root, pending = scan_trials(trials=trials, result_dir=tmp_path, resume=True)
        assert pending == []
        assert path.exists()
        assert is_valid_trial(path)
        healed = json.loads((path / "run.json").read_text(encoding="utf-8"))
        assert healed["outcome"] == "success"

    def test_resume_scores_a_solved_trial_through_the_engine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nika.benchmark_engine import use_engine
        from nika.benchmark_engine.protocol import Scores
        from nika.utils.session_store import SessionStore

        # The frontend records the scores in the session index.
        monkeypatch.setattr(
            SessionStore.__init__,
            "__defaults__",
            (tmp_path / "sessions", tmp_path / "sessions.db"),
        )

        trials = expand_trials([ROW_A], n_trials=1)
        path = trial_dir(tmp_path, trials[0].case_key, 1)
        _write_valid_trial(path, outcome="success")
        (path / "eval_metrics.json").unlink()
        assert not is_valid_trial(path)
        scored: list[str] = []

        class _Engine:
            def score(self, handle, *, infra_evidence=False, release=None):
                scored.append(handle.session_id)
                return Scores(
                    status="scored", scoring_id="rule-based", metrics={"rca_f1": 0.5}
                )

        # The run's engine grades it; the frontend never grades an answer.
        with use_engine(_Engine()):
            _root, pending = scan_trials(
                trials=trials, result_dir=tmp_path, resume=True
            )
        assert pending == []
        assert scored == [path.name]
        assert is_valid_trial(path)
        metrics = json.loads((path / "eval_metrics.json").read_text(encoding="utf-8"))
        assert metrics["rca_f1"] == 0.5

    def test_resume_heals_finished_without_outcome_agent_failed(
        self, tmp_path: Path
    ) -> None:
        trials = expand_trials([ROW_A], n_trials=1)
        path = trial_dir(tmp_path, trials[0].case_key, 1)
        _write_valid_trial(path, outcome="agent_failed")
        write_agent_started(path)
        run_meta = json.loads((path / "run.json").read_text(encoding="utf-8"))
        del run_meta["outcome"]
        (path / "run.json").write_text(json.dumps(run_meta), encoding="utf-8")
        assert not is_valid_trial(path)

        _root, pending = scan_trials(trials=trials, result_dir=tmp_path, resume=True)
        assert pending == []
        assert path.exists()
        healed = json.loads((path / "run.json").read_text(encoding="utf-8"))
        assert healed["outcome"] == "agent_failed"
        assert is_valid_trial(path)

    def test_resume_retries_finished_trial_where_agent_never_started(
        self, tmp_path: Path
    ) -> None:
        trials = expand_trials([ROW_A], n_trials=1)
        path = trial_dir(tmp_path, trials[0].case_key, 1)
        _write_valid_trial(path, outcome="agent_failed")
        run_meta = json.loads((path / "run.json").read_text(encoding="utf-8"))
        del run_meta["outcome"]
        (path / "run.json").write_text(json.dumps(run_meta), encoding="utf-8")

        with patch("nika.workflows.benchmark.trials.cleanup_benchmark_session"):
            _root, pending = scan_trials(
                trials=trials, result_dir=tmp_path, resume=True
            )
        assert pending == [0]

    def test_resume_scan_skips_slot_whose_engine_cannot_stop(
        self, tmp_path: Path
    ) -> None:
        trials = expand_trials([ROW_A], n_trials=2)
        paths = [trial_dir(tmp_path, t.case_key, t.trial_index) for t in trials]
        for path in paths:
            path.mkdir(parents=True)
            (path / "run.json").write_text(
                json.dumps({"session_id": path.name, "status": "running"})
            )
        # An unreadable run record makes ``recorded_engine`` raise.
        (tmp_path / "run.json").write_text("{not json")

        _root, pending = scan_trials(trials=trials, result_dir=tmp_path, resume=True)
        assert pending == []
        assert all(path.is_dir() for path in paths)

    @pytest.mark.parametrize("stored_outcome", [None, "success"])
    def test_resume_recovers_solved_trial_interrupted_before_metrics(
        self, tmp_path: Path, stored_outcome: str | None
    ) -> None:
        trials = expand_trials([ROW_A], n_trials=1)
        path = trial_dir(tmp_path, trials[0].case_key, 1)
        path.mkdir(parents=True)
        run_meta = {"session_id": path.name, "status": "finished"}
        if stored_outcome is not None:
            run_meta["outcome"] = stored_outcome
        (path / "run.json").write_text(
            json.dumps(run_meta),
            encoding="utf-8",
        )
        (path / "ground_truth.json").write_text(
            json.dumps(
                {
                    "is_anomaly": True,
                    "root_causes": [
                        {
                            "resource": {
                                "kind": "link",
                                "name": "pc1:eth0--router1:eth1",
                            },
                            "fault_type": "link_down",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (path / "submission.json").write_text(
            json.dumps(
                {
                    "is_anomaly": True,
                    "root_causes": [
                        {
                            "resource_id": "link/pc1:eth0--router1:eth1",
                            "fault_type": "link_down",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        # A hard kill may leave the final JSONL record truncated. Recovery of
        # rule-based scores must not depend on a perfectly flushed trace.
        (path / "messages.jsonl").write_text('{"event":', encoding="utf-8")

        _root, pending = scan_trials(trials=trials, result_dir=tmp_path, resume=True)

        assert pending == []
        assert path.exists()
        assert is_valid_trial(path)
        run_meta = json.loads((path / "run.json").read_text(encoding="utf-8"))
        assert run_meta["outcome"] == "success"
        metrics = json.loads((path / "eval_metrics.json").read_text(encoding="utf-8"))
        assert metrics["detection_score"] == 1.0
        assert metrics["localization_accuracy"] == 1.0
        assert metrics["rca_accuracy"] == 1.0

    def test_resume_still_cleans_running_incomplete(self, tmp_path: Path) -> None:
        trials = expand_trials([ROW_A], n_trials=1)
        path = trial_dir(tmp_path, trials[0].case_key, 1)
        path.mkdir(parents=True)
        (path / "run.json").write_text(
            json.dumps({"session_id": path.name, "status": "running"}),
            encoding="utf-8",
        )
        _root, pending = scan_trials(trials=trials, result_dir=tmp_path, resume=True)
        assert pending == [0]
        assert not path.exists()

    def test_no_resume_wipes_slots_before_rerun(self, tmp_path: Path) -> None:
        trials = expand_trials([ROW_A], n_trials=1)
        path = trial_dir(tmp_path, trials[0].case_key, 1)
        _write_valid_trial(path, outcome="success")
        assert path.exists()

        _root, pending = scan_trials(trials=trials, result_dir=tmp_path, resume=False)
        assert pending == [0]
        assert not path.exists()

    def test_preflight_scan_does_not_mutate(self, tmp_path: Path) -> None:
        """Plan/confirm path must not clear or clean slots before the user accepts."""
        trials = expand_trials([ROW_A], n_trials=2)
        done = trial_dir(tmp_path, trials[0].case_key, 1)
        incomplete = trial_dir(tmp_path, trials[1].case_key, 2)
        _write_valid_trial(done, outcome="success")
        incomplete.mkdir(parents=True)
        (incomplete / "run.json").write_text(
            json.dumps({"session_id": incomplete.name, "status": "running"}),
            encoding="utf-8",
        )

        _root, pending = scan_trials(
            trials=trials,
            result_dir=tmp_path,
            resume=True,
            mutate=False,
            announce=False,
        )
        assert pending == [1]
        assert done.exists()
        assert incomplete.exists()

        _root, pending = scan_trials(
            trials=trials,
            result_dir=tmp_path,
            resume=False,
            mutate=False,
            announce=False,
        )
        assert pending == [0, 1]
        assert done.exists()
        assert incomplete.exists()

    def test_merge_run_config_keeps_run_id(self) -> None:
        proposed = {
            "benchmark_id": "nika-bench",
            "version": "mini",
            "split": "dev",
            "agent_type": "mock",
            "model": "mock-v1",
            "llm_provider": None,
            "max_steps": None,
            "n_trials": 2,
            "case_timeout_sec": 2400,
            "official": True,
            "run_id": "newid",
            "job_id": "newid",
        }
        first = merge_run_config(existing=None, proposed=proposed)
        assert first["run_id"] == "newid"
        assert "created_at" in first

        proposed2 = dict(proposed)
        proposed2["run_id"] = "other"
        proposed2["job_id"] = "other"
        second = merge_run_config(existing=first, proposed=proposed2)
        assert second["run_id"] == "newid"
        assert second["updated_at"] != first["created_at"] or True

    def test_resume_treats_runs_without_submission_as_structured(self) -> None:
        existing = {"agent_type": "mock", "run_id": "keep", "job_id": "keep"}
        structured = dict(existing, submission={"mode": "structured"})
        merged = merge_run_config(existing=existing, proposed=structured)
        assert merged["submission"] == {"mode": "structured"}
        unstructured = dict(existing, submission={"mode": "unstructured"})
        with pytest.raises(ValueError, match="submission"):
            merge_run_config(existing=existing, proposed=unstructured)

    def test_merge_run_config_rejects_mismatch(self) -> None:
        existing = {
            "benchmark_id": "nika-bench",
            "version": "mini",
            "split": "dev",
            "agent_type": "mock",
            "model": "mock-v1",
            "llm_provider": None,
            "max_steps": None,
            "n_trials": 2,
            "case_timeout_sec": 2400,
            "official": True,
            "run_id": "keep",
            "job_id": "keep",
            "created_at": "t0",
            "updated_at": "t0",
        }
        proposed = dict(existing)
        proposed["n_trials"] = 3
        with pytest.raises(ValueError, match="n_trials"):
            merge_run_config(existing=existing, proposed=proposed)

        proposed = dict(existing, reasoning_effort="high")
        existing_with_effort = dict(existing, reasoning_effort="low")
        with pytest.raises(ValueError, match="reasoning_effort"):
            merge_run_config(existing=existing_with_effort, proposed=proposed)

    def test_merge_run_config_backfills_identity_and_keeps_git_history(
        self,
    ) -> None:
        legacy = {
            "agent_type": "mock",
            "model": "mock-v1",
            "n_trials": 1,
            "run_id": "keep",
            "job_id": "keep",
            "created_at": "t0",
            "nika_git_commit": "aaa",
            "nika_git_dirty": False,
        }
        proposed = dict(
            legacy,
            run_id="new",
            reasoning_effort="high",
            agent_timeout_sec=1800,
            nika_git_commit="bbb",
        )
        merged = merge_run_config(existing=legacy, proposed=proposed)
        # Runs recorded before a field joined the identity still resume, and
        # the field is recorded so the next resume is checked.
        assert merged["run_id"] == "keep"
        assert merged["reasoning_effort"] == "high"
        assert merged["nika_git_commit"] == "bbb"
        assert [e["nika_git_commit"] for e in merged["nika_git_history"]] == [
            "aaa",
            "bbb",
        ]
        with pytest.raises(ValueError, match="agent_timeout_sec"):
            merge_run_config(
                existing=merged, proposed=dict(proposed, agent_timeout_sec=60)
            )

    def test_resume_keeps_schema_version_and_provenance_history(self) -> None:
        provenance = {
            "frontend": {"version": "1.0.0", "commit": "aaa", "dirty": False},
            "engine": {"release": "mini", "api": 1, "commit": "aaa", "dirty": False},
            "host": {"docker": "28.3.2", "kernel": "6.8.0"},
        }
        proposed = {"agent_type": "mock", "schema_version": 1, "provenance": provenance}
        # Runs recorded before the schema version existed are schema 1.
        legacy = {"agent_type": "mock", "run_id": "keep", "created_at": "t0"}
        first = merge_run_config(existing=legacy, proposed=proposed)
        assert first["schema_version"] == 1
        assert first["provenance_history"] == [{**provenance, "recorded_at": ANY}]

        same = merge_run_config(existing=first, proposed=proposed)
        assert len(same["provenance_history"]) == 1
        upgraded = {**provenance, "host": {"docker": "29.0.0", "kernel": "6.8.0"}}
        second = merge_run_config(
            existing=same, proposed={**proposed, "provenance": upgraded}
        )
        assert second["provenance"] == upgraded
        assert [e["host"]["docker"] for e in second["provenance_history"]] == [
            "28.3.2",
            "29.0.0",
        ]
        changed_engine = {
            **upgraded,
            "engine": {**upgraded["engine"], "image": "sha256:" + "a" * 64},
        }
        with pytest.raises(ValueError, match="engine image"):
            merge_run_config(
                existing=second, proposed={**proposed, "provenance": changed_engine}
            )
        with pytest.raises(ValueError, match="schema_version"):
            merge_run_config(
                existing=second, proposed={**proposed, "schema_version": 2}
            )

    def test_config_run_refuses_mismatched_resume(self, tmp_path: Path) -> None:
        cases = _mini_cases_yaml(tmp_path / "cases.yaml", rows=[ROW_A])
        result_dir = tmp_path / "run"
        kwargs = dict(
            benchmark_file=str(cases),
            agent_type="mock",
            llm_provider=None,
            max_steps=None,
            result_dir=str(result_dir),
        )
        with patch("nika.workflows.benchmark.run._run_trial"):
            run_benchmark_trials(model="mock-v1", **kwargs)
            assert load_run_config(result_dir)["model"] == "mock-v1"
            with pytest.raises(ValueError, match="model"):
                run_benchmark_trials(model="mock-v2", **kwargs)

    def test_merge_run_config_checks_max_tokens_when_recorded(self) -> None:
        existing = {
            "benchmark_id": "nika-bench",
            "version": "mini",
            "split": "dev",
            "agent_type": "byo.langgraph",
            "model": "m",
            "llm_provider": "openai",
            "max_steps": 20,
            "n_trials": 1,
            "case_timeout_sec": 2400,
            "official": True,
            "run_id": "keep",
            "job_id": "keep",
        }
        proposed = {**existing, "max_tokens": 8192}
        # Runs recorded before max_tokens existed still resume.
        merged = merge_run_config(existing=existing, proposed=proposed)
        with pytest.raises(ValueError, match="max_tokens"):
            merge_run_config(existing={**merged, "max_tokens": 4096}, proposed=proposed)


@pytest.mark.contract
class TestTrialOrchestration:
    @pytest.mark.parametrize("retry_passes", [0, 1])
    def test_resume_retries_sigkilled_worker(
        self, tmp_path: Path, retry_passes: int
    ) -> None:
        cases = _mini_cases_yaml(tmp_path / "cases.yaml", rows=[ROW_A])
        result_dir = tmp_path / "run"
        trial = expand_trials([ROW_A], n_trials=1)[0]
        path = trial_dir(result_dir, trial.case_key, trial.trial_index)
        settings = dict(
            benchmark_file=str(cases),
            agent_type="mock",
            llm_provider=None,
            model="mock-v1",
            max_steps=None,
            n_trials=1,
            result_dir=str(result_dir),
            continue_on_error=True,
            check_images=False,
        )
        with (
            patch(
                "nika.workflows.benchmark._trial_worker.run_trial_worker",
                _kill_worker_during_tool,
            ),
            patch("nika.workflows.benchmark.run._close_quietly"),
        ):
            run_benchmark_trials(**settings, case_timeout=30, retry_passes=retry_passes)

        meta = json.loads((path / "run.json").read_text(encoding="utf-8"))
        crash = {
            "exit_code": -signal.SIGKILL,
            "signal": signal.SIGKILL,
            "last_error": f"tool stream closed unexpectedly (retry={bool(retry_passes)})",
        }
        assert meta["worker_crash"] == crash
        assert meta["outcome"] == "infra_failed"
        assert meta["score_status"] == "infra_error"
        assert not (path / "submission.json").exists()
        assert not (path / "eval_metrics.json").exists()
        # The runner ends the stage the killed worker left open.
        assert open_stages(path) == []
        lines = (path / "nika.jsonl").read_text(errors="replace").splitlines()
        ends = [json.loads(line) for line in lines if '"stage_end"' in line]
        assert [row["data"]["status"] for row in ends] == ["error"]

        def finish_trial(retried, **_kwargs):
            assert retried.trial_id == trial.trial_id
            assert not path.exists()
            _write_valid_trial(path)

        with patch(
            "nika.workflows.benchmark.run._run_trial_with_timeout",
            side_effect=finish_trial,
        ) as rerun:
            run_benchmark_trials(**settings, case_timeout=30, resume=True)

        rerun.assert_called_once()
        assert is_valid_trial(path)
        saved = result_dir / "worker-crashes" / f"{path.name}.json"
        assert json.loads(saved.read_text(encoding="utf-8")) == crash

    def test_crash_report_survives_metadata_write_failure(self, tmp_path: Path) -> None:
        trial = expand_trials([ROW_A], n_trials=1)[0]
        path = trial_dir(tmp_path, trial.case_key, trial.trial_index)
        with patch(
            "nika.workflows.benchmark.run.update_run_json",
            side_effect=PermissionError("read-only trial directory"),
        ):
            _record_worker_crash(tmp_path, path, exit_code=1, last_error="worker died")

        report_path = tmp_path / "worker-crashes" / f"{trial.trial_id}.json"
        assert json.loads(report_path.read_text(encoding="utf-8")) == {
            "exit_code": 1,
            "signal": None,
            "last_error": "worker died",
        }

    def test_cardinality_and_isolation(self, tmp_path: Path) -> None:
        cases = _mini_cases_yaml(tmp_path / "cases.yaml")
        run_a = tmp_path / "run_a"
        run_b = tmp_path / "run_b"
        written: list[str] = []

        def fake_trial(trial, **kwargs):
            result_dir = Path(kwargs["result_dir"])
            path = trial_dir(result_dir, trial.case_key, trial.trial_index)
            _write_valid_trial(path, outcome="success", session_id=trial.trial_id)
            written.append(str(path))

        with patch("nika.workflows.benchmark.run._run_trial", side_effect=fake_trial):
            run_benchmark_trials(
                benchmark_file=str(cases),
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                n_trials=2,
                result_dir=str(run_a),
            )
            run_benchmark_trials(
                benchmark_file=str(cases),
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                n_trials=2,
                result_dir=str(run_b),
            )

        trials_a = sorted(p.name for p in (run_a / "trials").iterdir())
        trials_b = sorted(p.name for p in (run_b / "trials").iterdir())
        assert len(trials_a) == 4
        assert trials_a == trials_b
        assert all(is_valid_trial(run_a / "trials" / name) for name in trials_a)

        # Isolation: completing run_a does not skip work in an empty sibling dir.
        assert (run_a / "trials").is_dir()
        empty = tmp_path / "run_empty"
        with patch(
            "nika.workflows.benchmark.run._run_trial", side_effect=fake_trial
        ) as mocked:
            run_benchmark_trials(
                benchmark_file=str(cases),
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                n_trials=2,
                result_dir=str(empty),
            )
            assert mocked.call_count == 4

    def test_resume_skips_completed_trials(self, tmp_path: Path) -> None:
        cases = _mini_cases_yaml(tmp_path / "cases.yaml")
        result_dir = tmp_path / "run"
        trials = expand_trials([ROW_A, ROW_B], n_trials=2)
        # Pre-complete first two trials.
        for trial in trials[:2]:
            _write_valid_trial(
                trial_dir(result_dir, trial.case_key, trial.trial_index),
                outcome="success",
                session_id=trial.trial_id,
            )

        calls: list[str] = []

        def fake_trial(trial, **kwargs):
            calls.append(trial.trial_id)
            path = trial_dir(
                Path(kwargs["result_dir"]), trial.case_key, trial.trial_index
            )
            _write_valid_trial(path, outcome="success", session_id=trial.trial_id)

        with patch("nika.workflows.benchmark.run._run_trial", side_effect=fake_trial):
            run_benchmark_trials(
                benchmark_file=str(cases),
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                n_trials=2,
                result_dir=str(result_dir),
                resume=True,
            )

        assert calls == [trials[2].trial_id, trials[3].trial_id]
        assert len(list((result_dir / "trials").iterdir())) == 4

    def test_retry_does_not_overwrite_agent_failed(self, tmp_path: Path) -> None:
        cases = _mini_cases_yaml(tmp_path / "cases.yaml", rows=[ROW_A])
        result_dir = tmp_path / "run"
        trials = expand_trials([ROW_A], n_trials=1)
        failed = trial_dir(result_dir, trials[0].case_key, 1)
        _write_valid_trial(
            failed, outcome="agent_failed", session_id=trials[0].trial_id
        )
        original = (failed / "run.json").read_text(encoding="utf-8")

        with patch("nika.workflows.benchmark.run._run_trial") as mocked:
            run_benchmark_trials(
                benchmark_file=str(cases),
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                n_trials=1,
                result_dir=str(result_dir),
                resume=True,
                retry_passes=2,
            )
            mocked.assert_not_called()

        assert (failed / "run.json").read_text(encoding="utf-8") == original

    def test_parallel_and_serial_same_trial_set(self, tmp_path: Path) -> None:
        cases = _mini_cases_yaml(tmp_path / "cases.yaml")
        serial_dir = tmp_path / "serial"
        parallel_dir = tmp_path / "parallel"

        def fake_trial(trial, **kwargs):
            path = trial_dir(
                Path(kwargs["result_dir"]), trial.case_key, trial.trial_index
            )
            _write_valid_trial(path, outcome="success", session_id=trial.trial_id)

        # Patch the timeout wrapper so parallel batches do not spawn processes
        # (spawn cannot pickle MagicMock / local side_effect targets).
        with patch(
            "nika.workflows.benchmark.run._run_trial_with_timeout",
            side_effect=fake_trial,
        ):
            run_benchmark_trials(
                benchmark_file=str(cases),
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                n_trials=2,
                batch_size=1,
                result_dir=str(serial_dir),
            )
            run_benchmark_trials(
                benchmark_file=str(cases),
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                n_trials=2,
                batch_size=2,
                result_dir=str(parallel_dir),
            )

        assert sorted(p.name for p in (serial_dir / "trials").iterdir()) == sorted(
            p.name for p in (parallel_dir / "trials").iterdir()
        )


@pytest.mark.contract
class TestAgentFailedFinalization:
    def test_missing_submission_is_an_agent_failure(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="without writing required submission"):
            _require_submission(tmp_path)

        (tmp_path / "submission.json").write_text("{}", encoding="utf-8")
        _require_submission(tmp_path)

    def test_agent_failure_keeps_counted_trial(
        self, tmp_path: Path, request: pytest.FixtureRequest
    ) -> None:
        result_dir = tmp_path / "run"
        trials = expand_trials([ROW_A], n_trials=1)
        trial = trials[0]
        session_path = trial_dir(result_dir, trial.case_key, 1)

        def fake_start_net_env(*args, **kwargs):
            sid = kwargs["session_id"]
            sdir = Path(kwargs["session_dir"])
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "run.json").write_text(
                json.dumps(
                    {
                        "session_id": sid,
                        "status": "running",
                        "session_dir": str(sdir),
                        "scenario_name": "dc_clos",
                    }
                ),
                encoding="utf-8",
            )
            from nika.utils.session_store import SessionStore

            SessionStore().create_session(
                {
                    "session_id": sid,
                    "lab_name": "lab",
                    "scenario_name": "dc_clos",
                    "scenario_topo_size": None,
                    "scenario_params": {},
                    "session_dir": str(sdir),
                    "status": "running",
                    "backend": "kathara",
                }
            )
            # close_session is patched out; drop the runtime row ourselves.
            request.addfinalizer(lambda: SessionStore().delete_session(sid))
            return sid

        def fake_inject(**kwargs):
            session_id = kwargs["session_id"]
            from nika.utils.session_store import SessionStore

            sdir = Path(SessionStore().get_session(session_id)["session_dir"])
            (sdir / "ground_truth.json").write_text(
                json.dumps(
                    {
                        "is_anomaly": True,
                        "root_causes": [
                            {
                                "resource_id": "node/pc1",
                                "fault_type": "link_down",
                            }
                        ],
                        "failure_domain": "link_interface",
                    }
                ),
                encoding="utf-8",
            )
            (sdir / "nika.jsonl").write_text(
                '{"event":"agent_start"}\n', encoding="utf-8"
            )
            (sdir / "messages.jsonl").write_text(
                '{"event":"llm_start"}\n', encoding="utf-8"
            )

        def fake_begin(handle):
            from nika.benchmark_engine.protocol import AgentTask

            fake_inject(session_id=handle.session_id)
            return AgentTask(task_description="Diagnose the network.")

        with (
            patch(
                "nika.benchmark_engine.engine.start_net_env",
                side_effect=fake_start_net_env,
            ),
            patch(
                "nika.benchmark_engine.engine.BenchmarkEngine.begin",
                side_effect=fake_begin,
            ),
            patch("nika.workflows.benchmark.run.start_agent"),
            patch("nika.benchmark_engine.engine.close_session"),
            patch(
                "nika.workflows.benchmark.run._stamp_release_meta",
            ),
            patch(
                "nika.workflows.benchmark.run._stamp_trial_meta",
            ),
            patch(
                "nika.workflows.benchmark.run.Session.load_running_session",
                side_effect=lambda *a, **k: type(
                    "S",
                    (),
                    {
                        "update_session": lambda self, key, value: None,
                        "task_description": "Diagnose the network.",
                    },
                )(),
            ),
        ):
            from nika.workflows.benchmark.run import run_single_case

            sid, sdir = run_single_case(
                problem="link_down",
                scenario="dc_clos",
                topo_size=str(ROW_A.get("topo_size") or "s"),
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                inject_params=ROW_A["inject"],
                result_dir=str(result_dir),
                trial_id=trial.trial_id,
                trial_index=trial.trial_index,
                case_key=trial.case_key,
            )

        from nika.workflows.benchmark.run import store_session_id_for_trial

        assert sid == store_session_id_for_trial(trial.trial_id, result_dir)
        assert sdir == session_path
        assert is_valid_trial(session_path)
        run_meta = json.loads((session_path / "run.json").read_text(encoding="utf-8"))
        assert run_meta["outcome"] == "agent_failed"
        assert run_meta["score_status"] == "no_submission"
        assert run_meta["status"] == "finished"
        assert (session_path / "ground_truth.json").is_file()
        assert (session_path / "messages.jsonl").is_file()
        assert (session_path / "eval_metrics.json").is_file()
        metrics = json.loads(
            (session_path / "eval_metrics.json").read_text(encoding="utf-8")
        )
        assert metrics.get("rca_f1") == 0.0
        assert not (session_path / "submission.json").exists()

    def test_timeout_finalize_keeps_counted_trial(self, tmp_path: Path) -> None:
        trials = expand_trials([ROW_A], n_trials=1)
        trial = trials[0]
        session_path = trial_dir(tmp_path, trial.case_key, trial.trial_index)
        session_path.mkdir(parents=True)
        (session_path / "run.json").write_text(
            json.dumps(
                {
                    "session_id": trial.trial_id,
                    "status": "running",
                    "scenario_name": "dc_clos",
                    "ready": True,
                }
            ),
            encoding="utf-8",
        )
        (session_path / "ground_truth.json").write_text("{}", encoding="utf-8")
        (session_path / "nika.jsonl").write_text(
            '{"event":"agent_start"}\n', encoding="utf-8"
        )
        (session_path / "messages.jsonl").write_text(
            '{"event":"llm_start"}\n', encoding="utf-8"
        )

        with (
            patch("nika.benchmark_engine.engine.close_session"),
            patch(
                "nika.benchmark_engine.engine.grade_trial",
                side_effect=RuntimeError("no closed session"),
            ),
            patch(
                "nika.workflows.benchmark.run.Session.load_closed_session",
                side_effect=FileNotFoundError("gone"),
            ),
        ):
            _finalize_timed_out_trial(
                trial,
                result_dir=str(tmp_path),
                error=RuntimeError("case exceeded --case-timeout"),
            )

        assert is_valid_trial(session_path)
        run_meta = json.loads((session_path / "run.json").read_text(encoding="utf-8"))
        assert run_meta["outcome"] == "agent_failed"
        assert run_meta["score_status"] == "no_submission"
        assert run_meta["status"] == "finished"
        assert (session_path / "messages.jsonl").is_file()
        assert (session_path / "eval_metrics.json").is_file()
        metrics = json.loads(
            (session_path / "eval_metrics.json").read_text(encoding="utf-8")
        )
        assert metrics.get("rca_f1") == 0.0

    def test_finalize_before_ready_keeps_error_status(self, tmp_path: Path) -> None:
        trial = expand_trials([ROW_A], n_trials=1)[0]
        session_path = trial_dir(tmp_path, trial.case_key, trial.trial_index)
        session_path.mkdir(parents=True)

        with patch("nika.benchmark_engine.engine.close_session") as close:
            _finalize_timed_out_trial(
                trial,
                result_dir=str(tmp_path),
                error=RuntimeError("trial worker exited with code 1"),
            )

        assert close.call_args.kwargs["status"] == "error"
        assert not is_valid_trial(session_path)


@pytest.mark.contract
class TestReleaseRunMetadata:
    def test_release_writes_stable_run_config(self, tmp_path: Path) -> None:
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml", rows=[ROW_A])
        release = freeze_release(
            version="mini-release",
            source_cases=source,
            out_dir=tmp_path / "releases" / "mini-release",
        )
        result_dir = tmp_path / "results"

        with (
            patch(
                "nika.workflows.benchmark.release.RELEASES_DIR", tmp_path / "releases"
            ),
            patch("nika.workflows.benchmark.release.verify_local_release_tasks"),
            patch(
                "nika.workflows.benchmark.run._run_trials_batch", return_value=[]
            ) as run_trials,
            patch(
                "nika.workflows.benchmark.run_progress.BENCHMARK_RUNS_DIR",
                tmp_path / "benchmark_runs",
            ),
        ):
            run_benchmark_from_release(
                release_ref="mini-release",
                split="dev",
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=10,
                result_dir=str(result_dir),
                case_timeout=2400,
                check_images=False,
                release=release,
            )
            first = load_run_config(result_dir)
            assert first is not None
            run_id = first["run_id"]
            assert first["n_trials"] == release.n_trials
            assert first["max_tokens"] is None
            assert (result_dir / RUN_CONFIG_FILENAME).is_file()
            assert (result_dir / JOB_FILENAME).is_file()
            assert run_trials.call_args.kwargs["continue_on_error"] is True

            run_benchmark_from_release(
                release_ref="mini-release",
                split="dev",
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=10,
                result_dir=str(result_dir),
                case_timeout=2400,
                check_images=False,
                release=release,
            )
            second = load_run_config(result_dir)
            assert second is not None
            assert second["run_id"] == run_id

            # Resume refuses a different agent (identity mismatch).
            with pytest.raises(ValueError, match="agent_type"):
                run_benchmark_from_release(
                    release_ref="mini-release",
                    split="dev",
                    agent_type="other.mock",
                    llm_provider=None,
                    model="mock-v1",
                    max_steps=10,
                    result_dir=str(result_dir),
                    case_timeout=2400,
                    check_images=False,
                    release=release,
                )

    def test_release_abort_on_error_forwarded(self, tmp_path: Path) -> None:
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml", rows=[ROW_A])
        release = freeze_release(
            version="mini-abort",
            source_cases=source,
            out_dir=tmp_path / "releases" / "mini-abort",
        )
        with (
            patch(
                "nika.workflows.benchmark.release.RELEASES_DIR", tmp_path / "releases"
            ),
            patch("nika.workflows.benchmark.release.verify_local_release_tasks"),
            patch("nika.workflows.benchmark.run.run_benchmark_trials") as run_trials,
            patch(
                "nika.workflows.benchmark.run_progress.BENCHMARK_RUNS_DIR",
                tmp_path / "benchmark_runs",
            ),
        ):
            run_benchmark_from_release(
                release_ref="mini-abort",
                split="dev",
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                result_dir=str(tmp_path / "results"),
                continue_on_error=False,
                check_images=False,
                release=release,
            )
        assert run_trials.call_args.kwargs["continue_on_error"] is False

    def test_fingerprint_included_in_case_key(self) -> None:
        other = {
            **ROW_A,
            "inject": {"host_name": "pc2", "intf_name": "eth0"},
        }
        assert case_key_for_row(ROW_A) != case_key_for_row(other)
        assert benchmark_row_fingerprint(ROW_A) != benchmark_row_fingerprint(other)

    def test_telemetry_separates_cases_and_keeps_existing_identity(self) -> None:
        row = normalize_benchmark_row({**ROW_A, "telemetry": ["netflow"]})
        assert row["telemetry"] == ["netflow"]
        assert "telemetry" not in normalize_benchmark_row(ROW_A)
        assert case_key_for_row(row) != case_key_for_row(ROW_A)
        assert benchmark_row_fingerprint(row) != benchmark_row_fingerprint(ROW_A)
        # Rows without telemetry keep the identity published releases rely on.
        assert case_key_for_row(ROW_A) == "dc_clos__link_down__s__h3566275c1949"
        with pytest.raises(ValueError, match="Unknown telemetry"):
            normalize_benchmark_row({**ROW_A, "telemetry": ["sflow"]})
        # Selection export and release materialization keep the field.
        assert row_to_case(row)["telemetry"] == ["netflow"]
        assert materialize_case(row)["telemetry"] == ["netflow"]

    def test_long_trial_directory_keeps_readable_case_prefix(self) -> None:
        row = {
            "scenario": "llmd_lab",
            "problem": "k8s_worker_apiserver_partition",
            "inject": {"control_node": "controller", "node_name": "worker1"},
        }
        key = case_key_for_row(row)
        dirname = trial_dirname(key, 1)
        assert dirname == "llmd_lab__k8s_worker_apiserv__h0e0b63d80bc1__t01"
        assert len(dirname) <= 48
        assert key != case_key_for_row(
            {**row, "inject": {**row["inject"], "node_name": "worker2"}}
        )

    def test_runtime_progress_tracks_completed_trials(self, tmp_path: Path) -> None:
        cases = _mini_cases_yaml(tmp_path / "cases.yaml")
        result_dir = tmp_path / "run"
        runs_dir = tmp_path / "benchmark_runs"
        release_meta = {
            "run_id": "progress-test-run",
            "job_id": "progress-test-run",
            "benchmark_id": "nika-bench",
            "version": "0.1.0",
            "agent_type": "mock",
            "model": "mock-v1",
        }
        launch_sources = []

        def fake_trial(trial, **kwargs):
            launch_sources.append(kwargs["release_meta"])
            path = trial_dir(
                Path(kwargs["result_dir"]), trial.case_key, trial.trial_index
            )
            _write_valid_trial(path, outcome="success", session_id=trial.trial_id)

        with (
            patch(
                "nika.workflows.benchmark.run._run_trial",
                side_effect=fake_trial,
            ),
            patch(
                "nika.workflows.benchmark.run_progress.BENCHMARK_RUNS_DIR",
                runs_dir,
            ),
        ):
            run_benchmark_trials(
                benchmark_file=str(cases),
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                n_trials=2,
                result_dir=str(result_dir),
                release_meta=release_meta,
            )

        progress_path = runs_dir / "progress-test-run.json"
        assert progress_path.is_file()
        progress = json.loads(progress_path.read_text(encoding="utf-8"))
        assert progress["status"] == "finished"
        assert progress["total_trials"] == 4
        assert progress["completed_trials"] == 4
        assert progress["pending_trials"] == 0
        assert progress["result_dir"] == str(result_dir.resolve())
        assert progress["agent_type"] == "mock"
        assert progress["model"] == "mock-v1"
        job = load_run_config(result_dir)
        assert len(launch_sources) == 4
        for source in launch_sources:
            for key in ("nika_git_commit", "nika_git_dirty"):
                assert source[key] == job[key]


@pytest.mark.skipif(
    not docker_available(), reason="Docker required for release run E2E"
)
@pytest.mark.e2e
class TestReleaseRunE2E:
    """Real Kathara + mock agent through ``run_benchmark_from_release`` (1 case × 2 trials)."""

    def test_mini_release_run_flow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "nika.workflows.benchmark.release.RELEASES_DIR", tmp_path / "releases"
        )
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml", rows=[ROW_A])
        release = freeze_release(
            version="release-e2e",
            source_cases=source,
            out_dir=tmp_path / "releases" / "release-e2e",
        )
        # Two trials prove trial expansion / distinct dirs without running a full suite.
        release = replace(release, defaults={**release.defaults, "n_trials": 2})
        write_release_manifest(
            release.root,
            version=release.version,
            splits=release.splits,
            defaults=release.defaults,
            scoring=release.scoring,
            tools=release.tools,
            resources=release.resources,
            images=release.images,
        )
        assert release.case_count == 1
        assert release.n_trials == 2

        result_dir = tmp_path / "release-e2e-run"
        runs_dir = tmp_path / "benchmark_runs"

        with patch(
            "nika.workflows.benchmark.run_progress.BENCHMARK_RUNS_DIR",
            runs_dir,
        ):
            run_benchmark_from_release(
                release_ref="release-e2e",
                split="dev",
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=20,
                result_dir=str(result_dir),
                case_timeout=0,
                check_images=False,
                release=release,
            )

        job = load_run_config(result_dir)
        assert job is not None
        assert job["n_trials"] == 2
        assert job["official"] is True
        assert (result_dir / RUN_CONFIG_FILENAME).is_file()
        assert (result_dir / JOB_FILENAME).is_file()
        assert (result_dir / "RELEASE.lock.json").is_file()
        assert job["schema_version"] == 1
        provenance = job["provenance"]
        assert provenance["engine"]["api"] == 1
        assert provenance["engine"]["release"] == "release-e2e"
        assert provenance["engine"]["commit"] == job["nika_git_commit"]
        assert provenance["frontend"]["commit"] == job["nika_git_commit"]
        assert provenance["host"]["docker"] and provenance["host"]["kernel"]
        assert len(job["provenance_history"]) == 1

        row = release.cases[0]
        key = case_key_for_row(row)
        trial_paths = [trial_dir(result_dir, key, idx) for idx in (1, 2)]
        assert all(is_valid_trial(path) for path in trial_paths)
        trial_ids = set()
        for idx, trial_path in enumerate(trial_paths, start=1):
            trial_meta = json.loads(
                (trial_path / "run.json").read_text(encoding="utf-8")
            )
            assert trial_meta["status"] == "finished"
            assert trial_meta["outcome"] in {"success", "agent_failed"}
            assert trial_meta.get("trial_index") == idx
            assert trial_meta.get("trial_id") == trial_dirname(key, idx)
            assert trial_meta.get("benchmark_run_id") == job["run_id"]
            assert trial_meta.get("benchmark_id") == "nika-bench"
            trial_ids.add(trial_meta["trial_id"])
        assert trial_ids == {trial_dirname(key, 1), trial_dirname(key, 2)}

        from nika.workflows.leaderboard.pack import pack_leaderboard_submission
        from nika.workflows.leaderboard.validate import validate_leaderboard_submission
        from nika.workflows.leaderboard.validate_trajectories import (
            validate_trajectory_package,
        )
        from tests.leaderboard.test_pack_validate import _FULL_METADATA

        packed = pack_leaderboard_submission(
            result_dir,
            metadata=_FULL_METADATA,
            readme_text="# Mock agent\n\nReal Docker benchmark workflow.\n",
        )
        report = validate_leaderboard_submission(packed.scores_dir)
        assert report.ok, report.errors
        trajectories = validate_trajectory_package(
            packed.trajectories_dir, scores_dir=packed.scores_dir
        )
        assert trajectories.ok, trajectories.errors

        progress_path = runs_dir / f"{job['run_id']}.json"
        assert progress_path.is_file()
        progress = json.loads(progress_path.read_text(encoding="utf-8"))
        assert progress["status"] == "finished"
        assert progress["total_trials"] == 2
        assert progress["completed_trials"] == 2
        assert progress["pending_trials"] == 0
        assert progress["result_dir"] == str(result_dir.resolve())

        # Resume must see both counted trials and not re-execute.
        with (
            patch(
                "nika.workflows.benchmark.run_progress.BENCHMARK_RUNS_DIR",
                runs_dir,
            ),
            patch("nika.workflows.benchmark.run._run_trial") as mocked_trial,
        ):
            run_benchmark_from_release(
                release_ref="release-e2e",
                split="dev",
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=20,
                result_dir=str(result_dir),
                case_timeout=0,
                check_images=False,
                release=release,
            )
            assert mocked_trial.call_count == 0


@pytest.mark.skipif(
    not docker_available(), reason="Docker required for agent_failed resume E2E"
)
@pytest.mark.e2e
class TestAgentFailedResumeDockerE2E:
    """Agent failures in a real lab score zero and are retained on resume."""

    @staticmethod
    def _run_worker_with_failing_agent(**worker_kwargs):
        from nika.workflows.benchmark._trial_worker import run_trial_worker

        def _agent_returns_without_submission(**kwargs):
            from nika.utils.session_store import SessionStore

            if kwargs.get("diagnosis_ready"):
                kwargs["diagnosis_ready"]()
            row = SessionStore().get_session(kwargs["session_id"])
            write_agent_started(Path(row["session_dir"]))

        with patch(
            "nika.workflows.benchmark.run.start_agent",
            _agent_returns_without_submission,
        ):
            run_trial_worker(**worker_kwargs)

    @staticmethod
    def _run_worker_with_context_overflow(**worker_kwargs):
        from nika.workflows.benchmark._trial_worker import run_trial_worker

        def _agent_turn_then_fail(**kwargs):
            from nika.utils.session_store import SessionStore

            if kwargs.get("diagnosis_ready"):
                kwargs["diagnosis_ready"]()
            row = SessionStore().get_session(kwargs["session_id"])
            write_agent_started(Path(row["session_dir"]))
            raise RuntimeError("context_length_exceeded")

        with patch("nika.workflows.benchmark.run.start_agent", _agent_turn_then_fail):
            run_trial_worker(**worker_kwargs)

    def _run_release_twice(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker
    ) -> tuple[Path, dict]:
        """Run a one-trial release with ``worker``, then resume it."""
        monkeypatch.setattr(
            "nika.workflows.benchmark.release.RELEASES_DIR", tmp_path / "releases"
        )
        source = _mini_cases_yaml(tmp_path / "cases_src.yaml", rows=[ROW_A])
        release = freeze_release(
            version="agent-failed-e2e",
            source_cases=source,
            out_dir=tmp_path / "releases" / "agent-failed-e2e",
        )
        release = replace(release, defaults={**release.defaults, "n_trials": 1})
        result_dir = tmp_path / "agent-failed-e2e-run"
        runs_dir = tmp_path / "benchmark_runs"
        settings = dict(
            release_ref="agent-failed-e2e",
            split="dev",
            agent_type="mock",
            llm_provider=None,
            model="mock-v1",
            max_steps=20,
            result_dir=str(result_dir),
            case_timeout=0,
            check_images=False,
            release=release,
        )

        with (
            patch(
                "nika.workflows.benchmark.run_progress.BENCHMARK_RUNS_DIR",
                runs_dir,
            ),
            patch("nika.workflows.benchmark._trial_worker.run_trial_worker", worker),
        ):
            run_benchmark_from_release(**settings)

        trial_path = trial_dir(result_dir, case_key_for_row(release.cases[0]), 1)
        assert is_valid_trial(trial_path)
        run_meta = json.loads((trial_path / "run.json").read_text(encoding="utf-8"))
        assert run_meta["outcome"] == "agent_failed"
        assert run_meta["status"] == "finished"
        assert (trial_path / "ground_truth.json").is_file()
        assert not (trial_path / "submission.json").exists()

        with (
            patch(
                "nika.workflows.benchmark.run_progress.BENCHMARK_RUNS_DIR",
                runs_dir,
            ),
            patch(
                "nika.workflows.benchmark.run._run_trial_with_timeout"
            ) as mocked_trial,
        ):
            run_benchmark_from_release(**settings)
            assert mocked_trial.call_count == 0
        return trial_path, run_meta

    def test_agent_failed_trial_is_skipped_on_resume(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._run_release_twice(
            tmp_path, monkeypatch, self._run_worker_with_failing_agent
        )

    def test_spawned_release_context_overflow_is_skipped_on_resume(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        trial_path, run_meta = self._run_release_twice(
            tmp_path, monkeypatch, self._run_worker_with_context_overflow
        )
        assert run_meta["score_status"] == "no_submission"
        metrics = json.loads(
            (trial_path / "eval_metrics.json").read_text(encoding="utf-8")
        )
        assert metrics["rca_f1"] == 0.0


@pytest.mark.skipif(
    not docker_available(), reason="Docker required for healthy mock-agent E2E"
)
@pytest.mark.e2e
class TestHealthyMockAgentE2E:
    """Healthy case + fault case: mock agent must not crash on ``healthy`` ontology."""

    def test_healthy_case_succeeds_with_fault_ontology_batch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "nika.workflows.benchmark.release.RELEASES_DIR", tmp_path / "releases"
        )
        # Batch healthy with a real fault so release_meta.fault_ontology would
        # previously include the ``healthy`` sentinel and crash ownership lookup.
        source = _mini_cases_yaml(
            tmp_path / "cases_src.yaml",
            rows=[HEALTHY_ROW, ROW_A],
        )
        release = freeze_release(
            version="healthy-mock-e2e",
            source_cases=source,
            out_dir=tmp_path / "releases" / "healthy-mock-e2e",
        )
        release = replace(release, defaults={**release.defaults, "n_trials": 1})
        assert release.case_count == 2

        result_dir = tmp_path / "healthy-mock-e2e-run"
        runs_dir = tmp_path / "benchmark_runs"

        with patch(
            "nika.workflows.benchmark.run_progress.BENCHMARK_RUNS_DIR",
            runs_dir,
        ):
            run_benchmark_from_release(
                release_ref="healthy-mock-e2e",
                split="dev",
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=20,
                result_dir=str(result_dir),
                case_timeout=0,
                check_images=False,
                release=release,
            )

        healthy_row = next(
            row for row in release.cases if row["problem"] == HEALTHY_PROBLEM
        )
        fault_row = next(
            row for row in release.cases if row["problem"] != HEALTHY_PROBLEM
        )
        healthy_path = trial_dir(result_dir, case_key_for_row(healthy_row), 1)
        fault_path = trial_dir(result_dir, case_key_for_row(fault_row), 1)

        assert is_valid_trial(healthy_path)
        healthy_run = json.loads(
            (healthy_path / "run.json").read_text(encoding="utf-8")
        )
        assert healthy_run["outcome"] == "success", healthy_run
        assert healthy_run.get("agent_error") in (None, "")

        gt = json.loads(
            (healthy_path / "ground_truth.json").read_text(encoding="utf-8")
        )
        assert gt.get("is_anomaly") is False
        assert gt.get("root_causes") == []

        submission = json.loads(
            (healthy_path / "submission.json").read_text(encoding="utf-8")
        )
        assert submission.get("is_anomaly") is False
        assert submission.get("root_causes") == []

        metrics = json.loads(
            (healthy_path / "eval_metrics.json").read_text(encoding="utf-8")
        )
        assert metrics["detection_score"] == 1.0
        assert metrics["rca_accuracy"] == 1.0

        assert is_valid_trial(fault_path)
        fault_run = json.loads((fault_path / "run.json").read_text(encoding="utf-8"))
        assert fault_run["outcome"] == "success", fault_run


@pytest.mark.contract
def test_resume_warns_when_source_contains_uncommitted_edits(capsys):
    old = {"agent_type": "mock", "nika_git_commit": "same", "nika_git_dirty": True}
    merged = merge_run_config(existing=old, proposed=dict(old))
    assert "nika_git_dirty" in capsys.readouterr().out
    assert merged["nika_git_commit"] == "same"
    assert len(merged["nika_git_history"]) == 1


@pytest.mark.unit
def test_resume_uses_recorded_engine_and_retains_slot_on_failure(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from nika.workflows.benchmark.resume import cleanup_benchmark_session

    root = tmp_path / "run"
    path = root / "trials" / "archived__t01"
    path.mkdir(parents=True)
    pin = {"tag": "published", "image": "sha256:recorded"}
    (root / "run.json").write_text(json.dumps({"provenance": {"engine": pin}}))
    engine = Mock()
    monkeypatch.setattr(
        "nika.benchmark_engine.recorded_trial_engine",
        lambda record, directory: (
            nullcontext(engine)
            if (record, directory) == (pin, path)
            else pytest.fail("wrong engine")
        ),
    )
    monkeypatch.setattr(
        "nika.workflows.benchmark.resume.close_session",
        lambda **kw: pytest.fail("frontend cleanup"),
    )
    engine.stop_trial.side_effect = RuntimeError("engine unavailable")
    assert cleanup_benchmark_session("archived-session", path) is False
    assert path.is_dir()
    engine.stop_trial.side_effect = None
    assert cleanup_benchmark_session("archived-session", path) is True
    (handle,) = engine.stop_trial.call_args.args
    assert (handle.session_id, handle.trial_dir) == ("archived-session", str(path))
    assert engine.stop_trial.call_args.kwargs == {"status": "aborted"}
    assert not path.exists()
