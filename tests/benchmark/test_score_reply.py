"""The engine grades a trial and returns ``Scores``; the frontend writes the file (#292).

``tests/fixtures/benchmark/score_cases.json`` was captured once from the code
that scored inside the engine and wrote ``eval_metrics.json`` there. Each case
records the trial's files, the frontend's infrastructure flag, and the
resulting ``eval_metrics.json``, ``score_status``, and ``run.json``
``eval_metrics``. The frontend must keep writing exactly those results.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from nika.benchmark_engine.engine import BenchmarkEngine
from nika.benchmark_engine.protocol import EngineError, Scores, TrialHandle
from nika.evaluator.score_status import SCORE_KEYS
from nika.workflows.eval.session import (
    frontend_infra_evidence,
    run_eval_metrics,
    score_trial,
)

pytestmark = pytest.mark.contract

FIXTURE = Path(__file__).parents[1] / "fixtures/benchmark/score_cases.json"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
# The engine's own trial files; every other trial file is the frontend's.
ENGINE_FILES = {"submission.json", "ground_truth.json"}

_opened: list[str] | None = None


def _record_reads(event: str, args: tuple) -> None:
    if _opened is None or event != "open":
        return
    path, mode, flags = args
    if isinstance(mode, str):
        reads = "r" in mode or "+" in mode
    else:
        reads = (flags or 0) & os.O_ACCMODE != os.O_WRONLY
    if reads and isinstance(path, (str, bytes, os.PathLike)):
        _opened.append(os.fsdecode(path))


sys.addaudithook(_record_reads)


def _trial(root: Path, name: str) -> tuple[TrialHandle, dict]:
    case = CASES[name]
    trial = root / "trials" / name
    trial.mkdir(parents=True)
    files = {"run.json": case["run"], **case["files"]}
    for filename, content in files.items():
        if isinstance(content, str):
            text = content
        elif filename.endswith(".jsonl"):
            text = "".join(json.dumps(row) + "\n" for row in content)
        else:
            text = json.dumps(content)
        (trial / filename).write_text(text, encoding="utf-8")
    handle = TrialHandle(session_id=case["run"]["session_id"], trial_dir=str(trial))
    return handle, case


@pytest.mark.parametrize("path", ["engine", "offline"])
@pytest.mark.parametrize("name", sorted(CASES))
def test_frontend_writes_the_same_eval_metrics(
    tmp_path: Path, name: str, path: str
) -> None:
    handle, case = _trial(tmp_path, name)
    if path == "engine":
        score_trial(BenchmarkEngine(), handle, infra_evidence=case["infra_evidence"])
    else:
        # ``nika eval metrics`` regrades a closed trial with this NIKA's code.
        run_eval_metrics(
            session_id=handle.session_id,
            session_dir=handle.trial_dir,
            infra_evidence=case["infra_evidence"],
        )

    expected = case["expected"]
    metrics = json.loads((handle.trial_path / "eval_metrics.json").read_text())
    run_meta = json.loads((handle.trial_path / "run.json").read_text())
    assert metrics == expected["eval_metrics"]
    assert list(metrics) == list(expected["eval_metrics"])
    assert run_meta["score_status"] == expected["score_status"]
    assert run_meta["scoring_id"] == "rule-based"
    assert run_meta["eval_metrics"] == expected["run_eval_metrics"]


def test_engine_controls_the_score_columns_and_scale(tmp_path: Path) -> None:
    handle, case = _trial(tmp_path, "scored")
    engine = Mock()
    metrics = {"latency_ms": 12.5, "penalty": -3, "confidence": None}
    engine.score.return_value = Scores(
        scoring_id="latency-v2", status="scored", metrics=metrics
    )
    score_trial(engine, handle)
    run = json.loads((handle.trial_path / "run.json").read_text())
    assert run["scoring_id"] == "latency-v2"
    expected = {
        key: value
        for key, value in case["expected"]["eval_metrics"].items()
        if key not in SCORE_KEYS
    }
    saved = json.loads((handle.trial_path / "eval_metrics.json").read_text())
    assert saved == run["eval_metrics"] == {**metrics, **expected}


def test_wrong_scorer_leaves_previous_grade_untouched(tmp_path: Path) -> None:
    handle, _ = _trial(tmp_path, "scored")
    score_trial(BenchmarkEngine(), handle)
    files = [handle.trial_path / name for name in ("run.json", "eval_metrics.json")]
    before = [path.read_bytes() for path in files]
    engine = Mock()
    engine.score.return_value = Scores(
        scoring_id="other", status="scored", metrics={"latency_ms": 12.5}
    )
    with pytest.raises(EngineError, match="scoring_id"):
        score_trial(engine, handle)
    assert [path.read_bytes() for path in files] == before


def test_reject_frontend_owned_metrics(subtests) -> None:
    for field in (
        "steps",
        "in_tokens",
        "out_tokens",
        "tool_calls",
        "tool_errors",
        "validity_flags",
        "score_status",
        "scoring_id",
    ):
        with (
            subtests.test(field=field),
            pytest.raises(ValidationError, match="Frontend-owned metric names"),
        ):
            Scores.model_validate(
                {"status": "scored", "scoring_id": "custom", "metrics": {field: 1}}
            )


@pytest.mark.parametrize(
    "metrics",
    [
        {" ": 1},
        {"custom": True},
        {"custom": "0.5"},
        {"custom": float("nan")},
        {"custom": float("inf")},
        {"custom": float("-inf")},
    ],
    ids=["blank-name", "boolean", "string", "nan", "infinity", "negative-infinity"],
)
def test_reject_invalid_metrics(metrics: dict) -> None:
    with pytest.raises(ValidationError):
        Scores.model_validate(
            {"status": "scored", "scoring_id": "custom", "metrics": metrics}
        )


@pytest.mark.parametrize("name", sorted(CASES))
def test_engine_grades_from_its_own_files(tmp_path: Path, name: str) -> None:
    global _opened
    handle, case = _trial(tmp_path, name)
    before = {p.name: p.read_bytes() for p in handle.trial_path.iterdir()}
    infra = frontend_infra_evidence(handle.trial_path, case["infra_evidence"])

    _opened = []
    try:
        scores = BenchmarkEngine().score(handle, infra_evidence=infra)
        opened = list(_opened)
    finally:
        _opened = None

    trial = handle.trial_path.resolve()
    read = {Path(p).name for p in opened if Path(p).resolve().parent == trial}
    assert ENGINE_FILES & before.keys() <= read <= ENGINE_FILES
    # Scoring writes nothing into the trial directory.
    assert {p.name: p.read_bytes() for p in handle.trial_path.iterdir()} == before

    expected = case["expected"]
    assert scores.status == expected["score_status"]
    assert scores.scoring_id == "rule-based"
    assert scores.metrics == {key: expected["eval_metrics"][key] for key in SCORE_KEYS}
    assert (scores.error is None) == (scores.status in ("scored", "no_submission"))

    # A cleanup failure after submission cannot replace a grade or grading error.
    if "submission.json" in case["files"]:
        after_cleanup = BenchmarkEngine().score(handle, infra_evidence=True)
        assert after_cleanup.status == scores.status
        assert after_cleanup.metrics == scores.metrics


@pytest.mark.parametrize(
    "availability", ["available", "missing", "unrecognized", "mixed", "unknown_schema"]
)
def test_offline_metrics_require_recorded_image(tmp_path, monkeypatch, availability):
    from contextlib import nullcontext

    from nika.benchmark_engine import EngineUnsupported

    handle, _ = _trial(tmp_path, "scored")
    image = "sha256:" + "a" * 64
    run = {"schema_version": 1, "provenance": {"engine": {"image": image}}}
    if availability == "available":
        run["version"] = "0.2.0"
    if availability == "unknown_schema":
        run["schema_version"] = 99
    if availability == "mixed":
        run["provenance_history"] = [{"engine": {"image": "sha256:" + "b" * 64}}]
    (tmp_path / "run.json").write_text(json.dumps(run))
    metrics = handle.trial_path / "eval_metrics.json"
    metrics.write_text("old scores")
    client = Mock()
    client.score.return_value = Scores(
        status="scored", scoring_id="legacy", metrics={"legacy_grade": 0.25}
    )
    monkeypatch.setattr(
        "nika.benchmark_engine.container.image_id",
        lambda ref: image if availability != "missing" and ref == image else None,
    )
    monkeypatch.setattr(
        "nika.benchmark_engine.container.image_label",
        lambda *args: None if availability == "unrecognized" else "commit",
    )
    service = Mock(base_url="test", token="test", image_id=image)
    container = Mock(return_value=nullcontext(service))
    monkeypatch.setattr(
        "nika.benchmark_engine.container.engine_container",
        container,
    )
    monkeypatch.setattr(
        "nika.benchmark_engine.client.EngineClient", lambda *args, **kw: client
    )
    if availability == "available":
        second, _ = _trial(tmp_path, "no_submission")
        run_eval_metrics(result_dir=tmp_path)
        container.assert_called_once()
        assert all(c.kwargs["release"] == "0.2.0" for c in client.score.call_args_list)
        assert {call.args[0].trial_dir for call in client.score.call_args_list} == {
            handle.trial_dir,
            second.trial_dir,
        }
        assert (
            json.loads((second.trial_path / "eval_metrics.json").read_text())[
                "legacy_grade"
            ]
            == 0.25
        )
        assert json.loads(metrics.read_text())["legacy_grade"] == 0.25
    else:
        reason = {
            "missing": "Recorded benchmark engine image .* unavailable",
            "unrecognized": "no NIKA engine commit label",
            "mixed": "different engine images",
            "unknown_schema": "run-record schema version 99",
        }[availability]
        with pytest.raises(EngineUnsupported, match=reason):
            run_eval_metrics(session_id=handle.session_id, result_dir=tmp_path)
        assert metrics.read_text() == "old scores"
        client.score.assert_not_called()
        container.assert_not_called()


def test_in_process_fallback_cannot_regrade_pinned_run(tmp_path, monkeypatch):
    from nika.benchmark_engine import EngineUnsupported

    handle, _ = _trial(tmp_path, "scored")
    image = "sha256:" + "c" * 64
    (tmp_path / "run.json").write_text(
        json.dumps({"schema_version": 1, "provenance": {"engine": {"image": image}}})
    )
    monkeypatch.setattr("nika.benchmark_engine.container.image_id", lambda ref: None)
    with pytest.raises(EngineUnsupported, match=image):
        score_trial(BenchmarkEngine(), handle)
    assert not (handle.trial_path / "eval_metrics.json").exists()


def test_missing_session_can_only_settle_its_own_local_non_submission(
    tmp_path, monkeypatch
):
    from nika.utils.session import Session

    monkeypatch.setattr(
        Session, "load_closed_session", Mock(side_effect=FileNotFoundError("gone"))
    )
    handle = TrialHandle(session_id="interrupted", trial_dir=str(tmp_path))
    run = tmp_path / "run.json"
    run.write_text('{"status":"finished","outcome":"agent_failed"}')
    truth = tmp_path / "ground_truth.json"
    truth.write_text('{"benchmark_version":"0.1.0"}')
    with pytest.raises(FileNotFoundError, match="gone"):
        score_trial(BenchmarkEngine(), handle)
    metrics = tmp_path / "eval_metrics.json"
    assert not metrics.exists()

    truth.write_text('{"is_anomaly":false,"root_causes":[]}')

    def replace_trial(*args, **kwargs):
        run.write_text('{"status":"running","agent_session_id":"new"}')
        return Scores(status="no_submission", scoring_id="local", metrics={})

    monkeypatch.setattr("nika.workflows.eval.session.grade_trial", replace_trial)
    with pytest.raises(EngineError, match="changed during grading"):
        score_trial(BenchmarkEngine(), handle)
    assert not metrics.exists()


@pytest.mark.parametrize("version", ["0.1.0", "0.2.0"])
def test_detached_trial_uses_the_release_engine(tmp_path, monkeypatch, version):
    from contextlib import nullcontext

    from nika.release.catalog import load_release

    pin = load_release(version, read_tasks=False).manifest["engine"]
    engine = Mock()
    engine.score.return_value = Scores(
        status="scored", scoring_id="published", metrics={"fault_type_f1": 1.0}
    )
    client = Mock(return_value=nullcontext((engine, "image")))
    monkeypatch.setattr(
        "nika.workflows.benchmark.engine_lifecycle.release_engine_client", client
    )
    metrics = {}
    for path in ("engine", "offline"):
        trial = tmp_path / path
        trial.mkdir()
        handle = TrialHandle(session_id=f"detached-{path}", trial_dir=str(trial))
        files = {
            "run.json": {
                "session_id": handle.session_id,
                "status": "finished",
                "scenario_name": "dc_clos",
            },
            "ground_truth.json": {"is_anomaly": False, "root_causes": []},
            "submission.json": {"is_anomaly": True, "root_causes": []},
        }
        source = "run.json" if path == "engine" else "ground_truth.json"
        files[source]["benchmark_version"] = version
        for filename, content in files.items():
            (trial / filename).write_text(json.dumps(content), encoding="utf-8")
        if path == "engine":
            score_trial(BenchmarkEngine(), handle)
        else:
            run_eval_metrics(session_id=handle.session_id, session_dir=trial)
        metrics[path] = json.loads((trial / "eval_metrics.json").read_text())

    assert [call.args[0] for call in client.call_args_list] == [pin, pin]
    assert [c.kwargs["release"] for c in engine.score.call_args_list] == [version] * 2
    assert (
        metrics["engine"]["fault_type_f1"] == metrics["offline"]["fault_type_f1"] == 1.0
    )


def _audit_report(tmp_path, monkeypatch, release, submitted, grade):
    from contextlib import nullcontext

    from nika.audit.runner import audit_trajectories, read_package

    engine = Mock()
    engine.score.return_value = grade
    monkeypatch.setattr(
        "nika.workflows.benchmark.engine_lifecycle.release_engine_client",
        Mock(return_value=nullcontext((engine, "test-image"))),
    )
    handle, _ = _trial(tmp_path, "scored")
    (tmp_path / "identity.yaml").write_text(f"benchmark: {{version: {release}}}\n")
    (handle.trial_path / "eval_metrics.json").write_text(json.dumps(submitted))
    report = audit_trajectories(read_package(tmp_path))
    engine.score.assert_called_once()
    assert engine.score.call_args.kwargs["release"] == release
    return report


@pytest.mark.parametrize(
    "submitted,graded,expected",
    [
        ({"utility": 100}, {"utility": -25}, {"utility"}),
        ({}, {"utility": -25}, {"utility"}),
        ({"utility": None}, {"utility": -25}, {"utility"}),
        ({"utility": 100}, {}, {"utility"}),
        ({"utility": 100}, {"utility": None}, {"utility"}),
        ({"utility": -25}, {"utility": -25, "latency": None}, {"latency"}),
        (
            {"utility": -25, "latency": 12},
            {"utility": -25, "latency": None},
            {"latency"},
        ),
        (
            {"utility": -25, "latency": None, "steps": 3},
            {"utility": -25, "latency": None},
            set(),
        ),
    ],
)
def test_audit_compares_the_pinned_engines_metrics(
    tmp_path, monkeypatch, submitted, graded, expected
):
    from nika.audit.ci import _audit_snapshot_ok
    from nika.audit.runner import render_markdown

    release = tmp_path / "releases" / "utility-test"
    release.mkdir(parents=True)
    (release / "RELEASE.yaml").write_text(
        "engine: {api: {version: 1}, tag: test}\n"
        "scoring: {id: costs, leaderboard_primary: utility}\n"
        "splits: {dev: {cases_file: dev.yaml}}\n"
    )
    monkeypatch.setattr("nika.release.catalog.RELEASES_DIR", release.parent)
    grade = Scores(status="scored", scoring_id="costs", metrics=graded)
    report = _audit_report(tmp_path, monkeypatch, release.name, submitted, grade)
    hits = [
        hit["detail"]
        for hit in report["trials"].get("scored", [])
        if hit["issue"] == "GRADE-UNEXPLAINED-MISMATCH"
    ]
    assert {diff["metric"] for diff in hits} == expected
    if expected:
        assert report["verdict"] == "block"
    assert report["scores"]["utility_submitted"] == submitted.get("utility")
    assert report["scores"]["utility_regraded"] == graded.get("utility")
    assert "| Score | utility |" in render_markdown(report)
    assert _audit_snapshot_ok(report, report)
    assert not _audit_snapshot_ok({**report, "scores": {"rca_f1_audited": 0.0}}, report)


def test_audit_rejects_another_scorer_even_when_the_grade_matches(
    tmp_path, monkeypatch
):
    from nika.benchmark_engine import EngineUnsupported

    grade = Scores(status="scored", scoring_id="other-grader", metrics={"rca_f1": 1.0})
    with pytest.raises(
        EngineUnsupported, match=r"scoring_id.*other-grader.*rule-based"
    ):
        _audit_report(tmp_path, monkeypatch, "0.2.0", grade.metrics, grade)


@pytest.mark.parametrize(
    "release,scoring_id", [("0.1.0", "rule-based-v2"), ("0.2.0", "rule-based")]
)
def test_published_audit_retains_the_rca_report(
    tmp_path, monkeypatch, release, scoring_id
):
    from nika.audit.runner import render_markdown

    metrics = CASES["scored"]["expected"]["eval_metrics"]
    grade = Scores(
        status="scored",
        scoring_id=scoring_id,
        metrics={k: metrics[k] for k in SCORE_KEYS},
    )
    report = _audit_report(tmp_path, monkeypatch, release, metrics, grade)
    assert report["scores"] == {
        "rca_f1_submitted": metrics["rca_f1"],
        "rca_f1_regraded": metrics["rca_f1"],
        "rca_f1_audited": metrics["rca_f1"],
        "exploited_trials": 0,
    }
    assert "| Score | rca_f1 |" in render_markdown(report)


@pytest.mark.parametrize("recorded", [False, True])
def test_audit_uses_one_trusted_engine_and_private_files(
    tmp_path, monkeypatch, recorded
):
    from contextlib import nullcontext

    from nika.audit.regrade import regrade_trials
    from nika.audit.trace import load_trial
    from nika.benchmark_engine import EngineUnsupported
    from nika.release.catalog import load_release

    trials = []
    for name in ("first", "second"):
        path = tmp_path / "trials" / name
        path.mkdir(parents=True)
        for filename in ("submission.json", "ground_truth.json"):
            (path / filename).write_text('{"is_anomaly":false,"root_causes":[]}')
        (path / "eval_metrics.json").write_text('{"rca_f1":1.0}')
        trials.append(load_trial(path))
    release = "0.2.0"
    pin = load_release(release, read_tasks=False).manifest["engine"]
    image = "sha256:" + "a" * 64
    commit = "c" * 40
    monkeypatch.setattr(
        "nika.benchmark_engine.container.git_commit", lambda tag: commit
    )
    if recorded:
        (tmp_path / "run.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provenance": {
                        "engine": {
                            "release": release,
                            "image": image,
                            "commit": commit,
                        }
                    },
                }
            )
        )
    engine = Mock()
    engine.score.return_value = Scores(
        status="scored", scoring_id="rule-based", metrics={"rca_f1": 0.75}
    )
    client = Mock(return_value=nullcontext((engine, image)))
    monkeypatch.setattr(
        "nika.workflows.benchmark.engine_lifecycle.release_engine_client", client
    )
    diffs = regrade_trials(trials, release=release)
    assert [diffs[t.trial_id][0]["regraded"] for t in trials] == [0.75, 0.75]
    client.assert_called_once()
    assert client.call_args.kwargs["recorded"] == recorded
    selected = client.call_args.args[0]
    if recorded:
        assert selected["image"] == image
    else:
        assert selected == pin
    assert engine.score.call_count == 2
    root = client.call_args.kwargs["results_root"]
    assert not root.exists()
    assert all(c.args[0].trial_path.parent == root for c in engine.score.call_args_list)
    with pytest.raises(EngineUnsupported):
        regrade_trials(trials, release="untrusted")
    if recorded:
        monkeypatch.setattr(
            "nika.benchmark_engine.container.git_commit", lambda tag: "d" * 40
        )
        with pytest.raises(EngineUnsupported, match="commit"):
            regrade_trials(trials, release=release)
    client.assert_called_once()


def test_trials_that_cannot_be_scored_do_not_stop_the_rest(tmp_path):
    handles = [_trial(tmp_path, name)[0] for name in list(CASES)[:3]]
    for handle in handles[:2]:
        # The metrics file cannot be replaced, so writing the score fails.
        (handle.trial_path / "eval_metrics.json").mkdir()
    with pytest.raises(RuntimeError, match="Could not score 2 of 3") as error:
        run_eval_metrics(result_dir=tmp_path)
    assert all(h.session_id in str(error.value) for h in handles[:2])
    assert (handles[2].trial_path / "eval_metrics.json").is_file()
