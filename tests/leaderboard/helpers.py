"""Build a sealed miniature release and local result artifacts for leaderboard tests."""

import json
from pathlib import Path
from typing import Any

import yaml

from nika.evaluator.score_status import SCORE_KEYS, ScoreStatus, scores_for_status
from nika.release.catalog import (
    RESOURCES_V1,
    SCORING,
    TOOLS_V1,
    BenchmarkRelease,
    load_release_from_dir,
)
from nika.release.freeze import (
    freeze_release,
    write_release_manifest,
)
from nika.workflows.leaderboard.schema import METADATA_FILENAME, README_FILENAME
from tests.benchmark.trial_helpers import ROW_A, mini_cases_yaml


def _freeze_mini_release(
    tmp_path: Path,
    *,
    version: str = "lb-e2e",
    n_trials: int = 2,
    scoring: dict | None = None,
) -> BenchmarkRelease:
    source = mini_cases_yaml(tmp_path / "cases_src.yaml", [ROW_A])
    dest = tmp_path / "releases" / version
    release = freeze_release(version=version, source_cases=source, out_dir=dest)
    defaults = dict(release.defaults)
    defaults["n_trials"] = n_trials
    write_release_manifest(
        dest,
        version=version,
        splits=release.splits,
        defaults=defaults,
        scoring=scoring or dict(SCORING),
        tools=dict(TOOLS_V1),
        resources=dict(RESOURCES_V1),
        images=release.images,
    )
    return load_release_from_dir(dest, split="dev")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _write_mocked_trial(
    session_dir: Path,
    *,
    trial_id: str,
    trial_index: int,
    case_key: str,
    scenario: str,
    failure: str,
    release_meta: dict[str, Any] | None,
    outcome: str = "success",
    score_status: ScoreStatus | None = None,
    predicted_fault_types: list[str] | None = None,
    extra_metrics: dict[str, float] | None = None,
) -> None:
    """Write a complete trial tree as if a mock agent finished the pipeline."""
    session_dir.mkdir(parents=True, exist_ok=True)
    success = outcome == "success"
    if score_status is None:
        score_status = "scored" if success else "no_submission"
    run_meta: dict[str, Any] = {
        "session_id": trial_id,
        "status": "finished",
        "outcome": outcome,
        "score_status": score_status,
        "scoring_id": (release_meta or {}).get("scoring", SCORING)["id"],
        "trial_id": trial_id,
        "trial_index": trial_index,
        "case_key": case_key,
        "scenario_name": scenario,
        "problem_names": [failure],
        "agent_type": (release_meta or {}).get("agent_type", "mock"),
        "model": (release_meta or {}).get("model", "mock-v1"),
    }
    if release_meta:
        run_meta["benchmark_run_id"] = release_meta.get("run_id")
        run_meta["benchmark_id"] = release_meta.get("benchmark_id")
        run_meta["benchmark_version"] = release_meta.get("version")
        run_meta["benchmark_split"] = release_meta.get("split")
    _write_json(session_dir / "run.json", run_meta)
    diagnosis = {
        "is_anomaly": True,
        "root_causes": [{"resource_id": "node/pc1", "fault_type": failure}],
    }
    _write_json(session_dir / "ground_truth.json", diagnosis)
    (session_dir / "messages.jsonl").write_text(
        json.dumps({"role": "assistant", "content": "mock diagnosis"}) + "\n",
        encoding="utf-8",
    )
    (session_dir / "nika.jsonl").write_text(
        json.dumps({"event": "env_start"}) + "\n",
        encoding="utf-8",
    )
    scores = (
        dict.fromkeys(SCORE_KEYS, 1.0)
        if score_status == "scored"
        else scores_for_status(score_status)
    )
    _write_json(
        session_dir / "eval_metrics.json",
        {
            **scores,
            **(extra_metrics or {}),
            "in_tokens": 20,
            "out_tokens": 8,
            "steps": 3,
            "tool_calls": 3,
            "tool_errors": 0 if success else 1,
        },
    )
    if score_status in ("scored", "grading_error"):
        if predicted_fault_types is not None:
            diagnosis["root_causes"] = [
                {"resource_id": "node/pc1", "fault_type": name}
                for name in predicted_fault_types
            ]
        _write_json(session_dir / "submission.json", diagnosis)


def _fill_staging(staging: Path, *, name: str, **agent_overrides: Any) -> None:
    data = yaml.safe_load((staging / METADATA_FILENAME).read_text(encoding="utf-8"))
    data["info"]["name"] = name
    data["info"]["authors"] = "NIKA CI"
    data["info"]["email"] = "ci@example.com"
    data["info"]["org"] = "NIKA CI"
    data["info"]["site"] = "https://example.com/nika-e2e"
    data["agent"]["model"] = agent_overrides.get("model", "mock-v1")
    data["agent"]["framework"] = agent_overrides.get("framework", "mock")
    data["agent"]["tools"] = agent_overrides.get(
        "tools", ["task_mcp_server", "kathara_base_mcp_server"]
    )
    data["agent"]["skills"] = agent_overrides.get("skills", ["network-diagnosis"])
    data["agent"]["optimization_methods"] = agent_overrides.get(
        "optimization_methods", ["none"]
    )
    data["agent"]["tags"] = agent_overrides.get("tags", ["e2e", "mock"])
    data["agent"]["extra"] = agent_overrides.get(
        "extra", {"pipeline": "release-run-to-pack"}
    )
    (staging / METADATA_FILENAME).write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
    )
    (staging / README_FILENAME).write_text(
        f"# {name}\n\nE2E mock submission.\n", encoding="utf-8"
    )


def run_mini_release(
    tmp_path: Path,
    monkeypatch,
    *,
    outcomes: tuple[str, ...],
    version: str = "lb-e2e",
    scoring: dict | None = None,
    success_metrics: dict[str, float] | None = None,
    max_steps: int | None = 10,
) -> tuple[BenchmarkRelease, Path]:
    """Run one task through the release runner with scripted worker outcomes."""
    from nika.workflows.benchmark.attempt import claim, publish_claim
    from nika.workflows.benchmark.run import run_benchmark_from_release
    from nika.workflows.benchmark.trials import trial_dir

    release = _freeze_mini_release(
        tmp_path, version=version, n_trials=len(outcomes), scoring=scoring
    )
    result_dir = tmp_path / "results" / version
    monkeypatch.setattr("nika.release.catalog.RELEASES_DIR", tmp_path / "releases")

    def fake_trial(trial, **kwargs):
        outcome = outcomes[trial.trial_index - 1]
        slot = trial_dir(Path(kwargs["result_dir"]), trial.case_key, trial.trial_index)
        _write_mocked_trial(
            slot,
            trial_id=trial.trial_id,
            trial_index=trial.trial_index,
            case_key=trial.case_key,
            scenario=trial.task.scenario,
            failure="+".join(trial.task.faults),
            release_meta=kwargs.get("release_meta"),
            outcome=outcome,
            extra_metrics=success_metrics if outcome == "success" else None,
        )
        # A real worker claims its slot, which lets the scheduler seal the traces.
        publish_claim(claim.get(), json.loads((slot / "run.json").read_text()))

    with monkeypatch.context() as worker:
        worker.setattr(
            "nika.workflows.benchmark.worker_pool.run_trial_with_timeout", fake_trial
        )
        worker.setattr(
            "nika.metrics.run_progress.benchmark_runs_dir",
            lambda: tmp_path / "benchmark_runs",
        )
        run_benchmark_from_release(
            release_ref=release.version,
            split="dev",
            agent_type="mock",
            llm_provider=None,
            model="mock-v1",
            max_steps=max_steps,
            result_dir=str(result_dir),
            case_timeout=0,
            check_images=False,
            release=release,
        )
    return release, result_dir
