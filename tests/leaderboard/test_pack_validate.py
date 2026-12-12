"""Tests for leaderboard pack / validate MVP."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pyrage
import pytest
import yaml

from nika.workflows.benchmark.release import (
    RESOURCES_V1,
    SCORING,
    TOOLS_V1,
    freeze_release,
    load_release_from_dir,
    write_release_manifest,
)
from nika.config import REPO_ROOT
from nika.utils.session_artifacts import seal_traces
from nika.workflows.benchmark.trials import expand_trials, trial_dir
from nika.workflows.leaderboard.contact import (
    CONTACT_FILENAME,
    contact_problem,
)
from nika.workflows.leaderboard.meta_input import (
    MetaInputError,
    load_metadata_file,
    slugify_name,
    write_submission_templates,
)
from nika.workflows.leaderboard.pack import (
    LeaderboardPackError,
    pack_leaderboard_submission,
)
from nika.workflows.leaderboard.schema import (
    IDENTITY_FILENAME,
    METADATA_FILENAME,
    METRICS_FILENAME,
    RCA_CONFUSION_FILENAME,
    README_FILENAME,
    RESULTS_DIRNAME,
    SubmissionMetadata,
)
from nika.workflows.leaderboard.validate import validate_leaderboard_submission

pytestmark = pytest.mark.contract


def _mini_cases_yaml(path: Path) -> Path:
    payload = {
        "seed": 42,
        "cases": [
            {
                "scenario": "dc_clos",
                "topo_size": "s",
                "problem": "link_down",
                "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
            }
        ],
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return path


def _freeze_mini(
    tmp_path: Path,
    *,
    version: str = "lb-mini",
    n_trials: int = 1,
) -> Any:
    source = _mini_cases_yaml(tmp_path / "cases_src.yaml")
    dest = tmp_path / "releases" / version
    release = freeze_release(version=version, source_cases=source, out_dir=dest)
    defaults = dict(release.defaults)
    defaults["n_trials"] = n_trials
    write_release_manifest(
        dest,
        version=version,
        splits=release.splits,
        defaults=defaults,
        scoring=dict(SCORING),
        tools=dict(TOOLS_V1),
        resources=dict(RESOURCES_V1),
        images=release.images,
    )
    return load_release_from_dir(dest, split="dev")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _write_trial_artifacts(
    session_dir: Path,
    *,
    outcome: str = "success",
    score_status: str | None = None,
    rca_f1: float = 1.0,
    predicted_fault_types: list[str] | None = None,
    write_submission: bool | None = None,
) -> None:
    session_dir.mkdir(parents=True, exist_ok=True)
    if score_status is None:
        score_status = "scored" if outcome == "success" else "no_submission"
    _write_json(
        session_dir / "run.json",
        {
            "status": "finished",
            "outcome": outcome,
            "score_status": score_status,
            "session_id": session_dir.name,
            "scenario_name": "dc_clos",
            "problem_names": ["link_down"],
        },
    )
    _write_json(
        session_dir / "ground_truth.json",
        {
            "is_anomaly": True,
            "root_causes": [
                {
                    "resource_id": "node/pc1",
                    "fault_type": "link_down",
                }
            ],
        },
    )
    (session_dir / "messages.jsonl").write_text(
        '{"role":"assistant","content":"ok"}\n', encoding="utf-8"
    )
    (session_dir / "nika.jsonl").write_text('{"event":"env_start"}\n', encoding="utf-8")
    if score_status == "scored":
        score_vals = {
            "detection_score": 1.0,
            "localization_accuracy": 1.0,
            "localization_precision": 1.0,
            "localization_recall": 1.0,
            "localization_f1": 1.0,
            "rca_accuracy": rca_f1,
            "rca_precision": rca_f1,
            "rca_recall": rca_f1,
            "rca_f1": rca_f1,
        }
    elif score_status == "no_submission":
        score_vals = {
            "detection_score": 0.0,
            "localization_accuracy": 0.0,
            "localization_precision": 0.0,
            "localization_recall": 0.0,
            "localization_f1": 0.0,
            "rca_accuracy": 0.0,
            "rca_precision": 0.0,
            "rca_recall": 0.0,
            "rca_f1": 0.0,
        }
    else:
        score_vals = {
            "detection_score": None,
            "localization_accuracy": None,
            "localization_precision": None,
            "localization_recall": None,
            "localization_f1": None,
            "rca_accuracy": None,
            "rca_precision": None,
            "rca_recall": None,
            "rca_f1": None,
        }
    metrics = {
        **score_vals,
        "in_tokens": 10,
        "out_tokens": 5,
        "steps": 2,
        "tool_calls": 2,
        "tool_errors": 0,
    }
    _write_json(session_dir / "eval_metrics.json", metrics)
    should_write = (
        write_submission
        if write_submission is not None
        else score_status in ("scored", "grading_error")
    )
    if should_write:
        pred = (
            predicted_fault_types
            if predicted_fault_types is not None
            else ["link_down"]
        )
        _write_json(
            session_dir / "submission.json",
            {
                "is_anomaly": True,
                "root_causes": [
                    {
                        "resource_id": "node/pc1",
                        "fault_type": name,
                    }
                    for name in pred
                ],
            },
        )


def _build_release_run(
    tmp_path: Path,
    release: Any,
    *,
    include_failed: bool = False,
) -> Path:
    result_dir = tmp_path / "results" / "run1"
    result_dir.mkdir(parents=True)
    run_cfg = {
        "run_id": "testrun01",
        "job_id": "testrun01",
        "benchmark_id": release.id,
        "version": release.version,
        "benchmark_ref": release.ref,
        "split": release.split,
        "case_count": release.case_count,
        "nika_git_commit": None,
        "nika_git_dirty": False,
        "scoring": release.scoring,
        "tools": release.tools,
        "resources": release.resources,
        "defaults": release.defaults,
        "case_timeout_sec": 2400,
        "agent_type": "mock",
        "llm_provider": None,
        "model": "mock-v1",
        "max_steps": None,
        "n_trials": release.n_trials,
        "official": True,
    }
    _write_json(result_dir / "run.json", run_cfg)

    trials = expand_trials(release.cases, release.n_trials)
    for index, trial in enumerate(trials):
        session = trial_dir(result_dir, trial.case_key, trial.trial_index)
        if include_failed and index == len(trials) - 1:
            _write_trial_artifacts(session, outcome="agent_failed")
        else:
            _write_trial_artifacts(session, outcome="success", rca_f1=1.0)
    return result_dir


@pytest.fixture
def mini_release_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    release = _freeze_mini(tmp_path, n_trials=2)
    monkeypatch.setattr(
        "nika.workflows.benchmark.release.RELEASES_DIR",
        tmp_path / "releases",
    )
    result_dir = _build_release_run(tmp_path, release)
    return release, result_dir


_FULL_METADATA: dict[str, Any] = {
    "info": {
        "name": "Test Agent",
        "authors": "NIKA Test",
        "org": None,
        "site": None,
        "report": None,
        "logo": None,
        "email": "contact@example.com",
        "github": None,
    },
    "agent": {
        "model": "mock-v1",
        "framework": "mock",
        "tools": ["task_mcp_server"],
        "skills": ["network-diagnosis"],
        "optimization_methods": ["none"],
        "tags": ["test"],
        "extra": {},
    },
}

_DEFAULT_README = "# Test Agent\n\nTest README.\n"


def _pack(
    result_dir: Path,
    *,
    metadata: dict[str, Any] | None = None,
    readme_text: str | None = None,
    **overrides: Any,
) -> Path:
    meta = metadata if metadata is not None else _FULL_METADATA
    return pack_leaderboard_submission(
        result_dir,
        metadata=meta,
        readme_text=readme_text if readme_text is not None else _DEFAULT_README,
        **overrides,
    ).scores_dir


def _identity_path(package: Path) -> Path:
    return package / RESULTS_DIRNAME / IDENTITY_FILENAME


def test_absent_fault_warns_and_preserves_scores(mini_release_env) -> None:
    from nika.workflows.leaderboard.validate_trajectories import (
        validate_trajectory_package,
    )

    _release, result_dir = mini_release_env
    packed = pack_leaderboard_submission(
        result_dir, metadata=_FULL_METADATA, readme_text=_DEFAULT_README
    )
    assert validate_leaderboard_submission(packed.scores_dir).ok
    assert validate_trajectory_package(packed.trajectories_dir).ok
    session = next((result_dir / "trials").iterdir())
    event = (
        json.dumps(
            {
                "event": "fault_presence_recheck",
                "data": {
                    "phase": "before_cleanup",
                    "fault": "link_down",
                    "result": "absent",
                },
            }
        )
        + "\n"
    )
    with (session / "nika.jsonl").open("a") as handle:
        handle.write(event)
    original_metrics = (session / "eval_metrics.json").read_bytes()

    trajectory = packed.trajectories_dir / "trials" / session.name / "nika.jsonl"
    with trajectory.open("a") as handle:
        handle.write(event)
    report = validate_trajectory_package(packed.trajectories_dir)
    assert report.ok, report.errors
    assert any("WARNING_FAULT_ABSENT" in warning for warning in report.warnings)

    repacked = pack_leaderboard_submission(
        result_dir, metadata=_FULL_METADATA, readme_text=_DEFAULT_README
    )
    assert (session / "eval_metrics.json").read_bytes() == original_metrics
    result_path = (
        repacked.scores_dir / RESULTS_DIRNAME / "trials" / session.name / "result.json"
    )
    result = json.loads(result_path.read_text())
    assert "fault_absent_at_cleanup" in result["validity_flags"]
    report = validate_leaderboard_submission(repacked.scores_dir)
    assert report.ok, report.errors
    assert any("WARNING_FAULT_ABSENT" in warning for warning in report.warnings)


def test_cli_submit_generates_metadata_and_validates_offline(
    mini_release_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner
    from nika.cli.main import app
    from nika.workflows.leaderboard.validate_trajectories import (
        validate_trajectory_package,
    )

    release, result_dir = mini_release_env

    def remote_auth(*_a, **_kw):
        pytest.fail("--dry-run must not authenticate or write to remote services")

    monkeypatch.setattr(
        "nika.workflows.leaderboard.submit.gh.ensure_gh_auth", remote_auth
    )
    monkeypatch.setattr(
        "nika.workflows.leaderboard.submit.hf.ensure_hf_auth", remote_auth
    )
    args = [
        "leaderboard",
        "submit",
        "--result_dir",
        str(result_dir),
        "--name",
        "Quick Agent",
        "--authors",
        "NIKA Test",
        "--email",
        "contact@example.com",
        "--dry-run",
    ]
    runner = CliRunner()
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "Local preflight complete" in result.output
    package = next(p for p in result_dir.glob("*_mock_mock_v1") if p.is_dir())
    metadata = load_metadata_file(package / METADATA_FILENAME)
    assert metadata.info.authors == "NIKA Test"
    assert metadata.agent.model == "mock-v1"
    assert metadata.agent.framework == "mock"
    assert "Model: mock-v1" in (package / README_FILENAME).read_text()
    assert f"submissions/{release.version}/{package.name}" in result.output
    assert f"trajectories/{release.version}/{package.name}" in result.output

    # An explicit original output path keeps both identities paired on a later retry.
    original = result_dir / "20260101_mock_mock_v1"
    retry = runner.invoke(app, [*args, "--skip-github", "--out", str(original)])
    assert retry.exit_code == 0, retry.output
    identity = yaml.safe_load(_identity_path(original).read_text())
    assert identity["trajectories_relpath"] == (
        f"trajectories/{release.version}/{original.name}"
    )
    assert validate_trajectory_package(
        original.parent / f"{original.name}_trajectories",
        scores_dir=original,
    ).ok

    invalid_out = runner.invoke(app, [*args, "--out", str(result_dir / "trials")])
    assert invalid_out.exit_code == 1
    assert "YYYYMMDD_<slug>" in invalid_out.output
    assert (result_dir / "run.json").is_file()
    assert list((result_dir / "trials").iterdir())

    # The archive workflow runs this exact public CLI on the scores package.
    validated = runner.invoke(app, ["leaderboard", "validate", str(package)])
    assert validated.exit_code == 0, validated.output
    metrics_path = package / RESULTS_DIRNAME / METRICS_FILENAME
    metrics = json.loads(metrics_path.read_text())
    metrics["mean_rca_f1"] = 0.0
    metrics_path.write_text(json.dumps(metrics), encoding="utf-8")
    invalid = runner.invoke(app, ["leaderboard", "validate", str(package)])
    assert invalid.exit_code == 1
    assert "mean_rca_f1" in invalid.output


class TestLeaderboardPackValidate:
    def test_pack_rejects_missing_metadata(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        with pytest.raises(LeaderboardPackError, match="metadata is required"):
            pack_leaderboard_submission(result_dir)

    def test_pack_and_validate_full_metadata(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        meta = yaml.safe_load(yaml.safe_dump(_FULL_METADATA))
        meta["info"]["name"] = "Meta Agent"
        meta["info"]["org"] = "NIKA Lab"
        meta["info"]["site"] = "https://example.com/agent"
        meta["agent"]["framework"] = "langgraph"
        meta["agent"]["tools"] = ["kathara_base_mcp_server", "task_mcp_server"]
        meta["agent"]["optimization_methods"] = ["reflection"]
        meta["agent"]["tags"] = ["research"]
        package = _pack(result_dir, metadata=meta)
        assert package.name.endswith("_react_mock_v1")
        assert (package / METADATA_FILENAME).is_file()
        assert (package / README_FILENAME).is_file()
        assert _identity_path(package).is_file()
        assert (package / RESULTS_DIRNAME / METRICS_FILENAME).is_file()
        assert (package / RESULTS_DIRNAME / RCA_CONFUSION_FILENAME).is_file()
        packed = yaml.safe_load(
            (package / METADATA_FILENAME).read_text(encoding="utf-8")
        )
        assert packed["info"]["name"] == "Meta Agent"
        assert packed["agent"]["model"] == "mock-v1"
        assert packed["agent"]["framework"] == "langgraph"
        assert packed["agent"]["tools"] == [
            "kathara_base_mcp_server",
            "task_mcp_server",
        ]
        assert packed["agent"]["skills"] == ["network-diagnosis"]
        assert packed["agent"]["optimization_methods"] == ["reflection"]
        assert packed["agent"]["tags"] == ["research"]

        report = validate_leaderboard_submission(package)
        assert report.ok, report.errors

        identity = yaml.safe_load(_identity_path(package).read_text(encoding="utf-8"))
        assert "schema_version" not in identity
        assert identity["benchmark"]["version"] == "lb-mini"

        trial_results = sorted(
            (package / RESULTS_DIRNAME / "trials").glob("*/result.json")
        )
        assert trial_results
        for path in trial_results:
            trial = json.loads(path.read_text(encoding="utf-8"))
            assert trial["gt_fault_types"] == ["link_down"]
            assert trial["predicted_fault_types"] == ["link_down"]

        confusion = json.loads(
            (package / RESULTS_DIRNAME / RCA_CONFUSION_FILENAME).read_text(
                encoding="utf-8"
            )
        )
        assert confusion["labeling"] == "multi_label_edges"
        assert confusion["n_missing_prediction"] == 0
        assert confusion["pairs"] == [
            {"gt": "link_down", "predicted": "link_down", "count": len(trial_results)}
        ]

    def test_pack_records_missing_and_mismatched_rca_labels(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release = _freeze_mini(tmp_path, n_trials=2)
        monkeypatch.setattr(
            "nika.workflows.benchmark.release.RELEASES_DIR",
            tmp_path / "releases",
        )
        result_dir = tmp_path / "results" / "rca-labels"
        result_dir.mkdir(parents=True)
        run_cfg = {
            "run_id": "rca-labels",
            "job_id": "rca-labels",
            "benchmark_id": release.id,
            "version": release.version,
            "benchmark_ref": release.ref,
            "split": release.split,
            "case_count": release.case_count,
            "nika_git_commit": None,
            "nika_git_dirty": False,
            "scoring": release.scoring,
            "tools": release.tools,
            "resources": release.resources,
            "defaults": release.defaults,
            "case_timeout_sec": 2400,
            "agent_type": "mock",
            "llm_provider": None,
            "model": "mock-v1",
            "max_steps": None,
            "n_trials": release.n_trials,
            "official": True,
        }
        _write_json(result_dir / "run.json", run_cfg)
        trials = expand_trials(release.cases, release.n_trials)
        first = trials[0]
        second = trials[1]
        _write_trial_artifacts(
            trial_dir(result_dir, first.case_key, first.trial_index),
            outcome="success",
            rca_f1=0.0,
            predicted_fault_types=["host_missing_ip"],
        )
        _write_trial_artifacts(
            trial_dir(result_dir, second.case_key, second.trial_index),
            outcome="agent_failed",
            write_submission=False,
        )

        package = _pack(result_dir)
        report = validate_leaderboard_submission(package)
        assert report.ok, report.errors

        by_id = {
            path.parent.name: json.loads(path.read_text(encoding="utf-8"))
            for path in (package / RESULTS_DIRNAME / "trials").glob("*/result.json")
        }
        assert by_id[first.trial_id]["gt_fault_types"] == ["link_down"]
        assert by_id[first.trial_id]["predicted_fault_types"] == ["host_missing_ip"]
        assert by_id[second.trial_id]["gt_fault_types"] == ["link_down"]
        assert by_id[second.trial_id]["predicted_fault_types"] is None

        confusion = json.loads(
            (package / RESULTS_DIRNAME / RCA_CONFUSION_FILENAME).read_text(
                encoding="utf-8"
            )
        )
        assert confusion["n_missing_prediction"] == 1
        assert confusion["missing_prediction_trial_ids"] == [second.trial_id]
        assert confusion["pairs"] == [
            {"gt": "link_down", "predicted": "host_missing_ip", "count": 1}
        ]

    def test_validate_rejects_grading_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release = _freeze_mini(tmp_path, n_trials=1)
        monkeypatch.setattr(
            "nika.workflows.benchmark.release.RELEASES_DIR",
            tmp_path / "releases",
        )
        result_dir = _build_release_run(tmp_path, release)
        trial = expand_trials(release.cases, release.n_trials)[0]
        session = trial_dir(result_dir, trial.case_key, trial.trial_index)
        _write_trial_artifacts(
            session,
            outcome="success",
            score_status="grading_error",
            write_submission=True,
        )
        package = _pack(result_dir)
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any("grading_error" in e for e in report.errors)

    def test_validate_rejects_residual_infra_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release = _freeze_mini(tmp_path, n_trials=1)
        monkeypatch.setattr(
            "nika.workflows.benchmark.release.RELEASES_DIR",
            tmp_path / "releases",
        )
        result_dir = _build_release_run(tmp_path, release)
        trial = expand_trials(release.cases, release.n_trials)[0]
        session = trial_dir(result_dir, trial.case_key, trial.trial_index)
        _write_trial_artifacts(
            session,
            outcome="agent_failed",
            score_status="infra_error",
            write_submission=False,
        )
        package = _pack(result_dir)
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any("infra_error" in e for e in report.errors)

    def test_identity_rejects_unknown_fields(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        identity_path = _identity_path(package)
        data = yaml.safe_load(identity_path.read_text(encoding="utf-8"))
        data["schema_version"] = "1"
        identity_path.write_text(
            yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
        )
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any("identity.yaml" in e for e in report.errors)

    def test_pack_redacts_private_keys_in_trajectories(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        session = next(p for p in (result_dir / "trials").iterdir() if p.is_dir())
        key = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg+/kq=\n-----END PRIVATE KEY-----"
        cut = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA"
        records = [
            {"event": "tool_end", "output": f"RSA key ok\n{key}\ndone"},
            {"event": "tool_end", "output": f"{cut}"},
        ]
        original = "".join(json.dumps(r) + "\n" for r in records)
        (session / "messages.jsonl").write_text(original, encoding="utf-8")

        result = pack_leaderboard_submission(
            result_dir, metadata=_FULL_METADATA, readme_text=_DEFAULT_README
        )
        packed = result.trajectories_dir / "trials" / session.name / "messages.jsonl"
        lines = [json.loads(line) for line in packed.read_text().splitlines()]
        assert lines[0]["output"] == "RSA key ok\n<REDACTED_PRIVATE_KEY>\ndone"
        assert lines[1]["output"] == "<REDACTED_PRIVATE_KEY>"
        assert "PRIVATE KEY-----" not in packed.read_text()
        assert validate_leaderboard_submission(result.scores_dir).ok
        assert (session / "messages.jsonl").read_text(encoding="utf-8") == original

    def test_pack_keeps_jsonl_records_with_unicode_line_separators(
        self, mini_release_env
    ) -> None:
        _release, result_dir = mini_release_env
        session = next(p for p in (result_dir / "trials").iterdir() if p.is_dir())
        # Binary tool output can decode to NEL/LS/PS inside a JSON string.
        records = [
            {"event": "user", "output": "a\x85b\u2028c\u2029d\x1ce"},
            {"event": "tool_end", "output": "ok"},
        ]
        original = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
        (session / "messages.jsonl").write_text(original, encoding="utf-8")

        result = pack_leaderboard_submission(
            result_dir, metadata=_FULL_METADATA, readme_text=_DEFAULT_README
        )
        packed = result.trajectories_dir / "trials" / session.name / "messages.jsonl"
        raw = packed.read_text(encoding="utf-8")
        assert [json.loads(line) for line in raw.split("\n")[:-1]] == records
        assert validate_leaderboard_submission(result.scores_dir).ok

    def test_submit_preserves_jsonl_and_scans_decoded_records(
        self, mini_release_env
    ) -> None:
        from nika.workflows.leaderboard.submit import submit_leaderboard_package

        _release, result_dir = mini_release_env
        session = next((result_dir / "trials").iterdir())
        records = [
            {
                "role": "tool",
                "content": 'cat /tmp/state; echo "done"\ncount D:\n0',
                "output": {
                    "path": r"C:\Users\operator\state.json",
                    "result": ['read /etc/hosts; "next"', "bearer tokens"],
                },
            },
            {"role": "assistant", "content": "Bearer authentication required."},
            {"role": "assistant", "content": "OAuth/Bearer headers carry tokens."},
        ]
        original = "".join(json.dumps(record) + "\n" for record in records)
        for name in ("messages.jsonl", "nika.jsonl"):
            (session / name).write_text(original, encoding="utf-8")

        result = submit_leaderboard_package(
            result_dir,
            name="Test Agent",
            authors="NIKA Test",
            email="contact@example.com",
            dry_run=True,
        )
        for name in ("messages.jsonl", "nika.jsonl"):
            packed = result.trajectories_dir / "trials" / session.name / name
            lines = [json.loads(line) for line in packed.read_text().splitlines()]
            assert lines == [
                {
                    "role": "tool",
                    "content": 'cat /tmp/state; echo "done"\ncount D:\n0',
                    "output": {
                        "path": "<REDACTED_PATH>",
                        "result": ['read /etc/hosts; "next"', "bearer tokens"],
                    },
                },
                records[1],
                records[2],
            ]
            assert (session / name).read_text() == original

    @pytest.mark.parametrize(
        "text, expected",
        [
            # JSON-escaped line breaks after a colon are not Windows drives.
            (r"requirements:\n- Use", r"requirements:\n- Use"),
            (r"Summary:\\nBGP router", r"Summary:\\nBGP router"),
            (r"Q:\nA", r"Q:\nA"),
            # Lab-container paths are audit evidence.
            ("cat /etc/frr/frr.conf", "cat /etc/frr/frr.conf"),
            (
                "ls /var/lib/named /tmp/catalog.txt",
                "ls /var/lib/named /tmp/catalog.txt",
            ),
            # Host-local paths are redacted.
            ("open /home/alice/x now", "open <REDACTED_PATH> now"),
            (r"out\n/Users/bob/a\nnext", r"out\n<REDACTED_PATH>\nnext"),
            (r"C:\Users\nina\f.txt ok", "<REDACTED_PATH> ok"),
            (r"C:\\Users\\nina\nnext", r"<REDACTED_PATH>\nnext"),
            ("see file:///home/alice/x", "see file://<REDACTED_PATH>"),
            (f"{REPO_ROOT}/results/run/a ok", "<REDACTED_PATH> ok"),
        ],
    )
    def test_pack_redacts_only_host_local_paths(
        self, mini_release_env, text, expected
    ) -> None:
        from nika.workflows.leaderboard.validate_trajectories import (
            validate_trajectory_package,
        )

        _release, result_dir = mini_release_env
        session = next((result_dir / "trials").iterdir())
        # Tool output that is itself JSON keeps escapes such as ``\n`` literal.
        record = {"role": "tool", "content": text}
        (session / "messages.jsonl").write_text(json.dumps(record) + "\n")
        result = pack_leaderboard_submission(
            result_dir, metadata=_FULL_METADATA, readme_text=_DEFAULT_README
        )
        packed = result.trajectories_dir / "trials" / session.name / "messages.jsonl"
        assert json.loads(packed.read_text(encoding="utf-8"))["content"] == expected
        # The validator accepts what pack keeps, so lab paths do not fail it.
        report = validate_trajectory_package(
            result.trajectories_dir, scores_dir=result.scores_dir
        )
        assert report.ok, report.errors

    def test_pack_redacts_roots_recorded_by_another_host(
        self, mini_release_env
    ) -> None:
        # A trial recorded on another host keeps that host's results directory
        # and checkout; pack redacts them although they are not local roots.
        _release, result_dir = mini_release_env
        session = next((result_dir / "trials").iterdir())
        run = json.loads((session / "run.json").read_text())
        remote = "/workspace/other-host/results/sweep/benchmark"
        engine = "/workspace/other-host/engine"
        workspace = "/workspace/other-host/engine-b/runtime/agent_workspaces/s1"
        run["session_dir"] = remote
        run["runtime_workdir"] = f"{engine}/runtime/kathara/lab-1"
        run["scenario_params"] = {
            **(run.get("scenario_params") or {}),
            "runtime_workdir": f"{engine}/runtime/kathara/lab-1",
        }
        (session / "run.json").write_text(json.dumps(run))
        records = [
            {"event": "write", "path": f"{remote}/trials/x/nika.jsonl"},
            {"kubeconfig_path": f"{engine}/runtime/kathara/lab-1/kubeconfig.yaml"},
            {"content": "cat /workspace/shared/notes.txt /etc/frr/frr.conf"},
            # Only the engine log names this checkout, through an agent workspace.
            {"env": {"PYTHONPATH": f"/opt/lib:{workspace}/lib"}},
        ]
        with (session / "messages.jsonl").open("a") as messages:
            messages.write(json.dumps({"role": "assistant", "cwd": workspace}) + "\n")
        (session / "nika.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in records)
        )

        result = pack_leaderboard_submission(
            result_dir, metadata=_FULL_METADATA, readme_text=_DEFAULT_README
        )
        packed = result.trajectories_dir / "trials" / session.name
        lines = [
            json.loads(line)
            for line in (packed / "nika.jsonl").read_text().splitlines()
        ]
        assert lines == [
            {"event": "write", "path": "<REDACTED_PATH>"},
            {"kubeconfig_path": "<REDACTED_PATH>"},
            # Paths outside the recorded roots stay as evidence.
            {"content": "cat /workspace/shared/notes.txt /etc/frr/frr.conf"},
            {"env": {"PYTHONPATH": "/opt/lib:<REDACTED_PATH>"}},
        ]
        last = (packed / "messages.jsonl").read_text().splitlines()[-1]
        assert json.loads(last) == {"role": "assistant", "cwd": "<REDACTED_PATH>"}
        packed_run = json.loads((packed / "run.json").read_text())
        assert packed_run["runtime_workdir"] == "<REDACTED_PATH>"
        assert packed_run["scenario_params"]["runtime_workdir"] == "<REDACTED_PATH>"
        assert "/workspace/other-host" not in (packed / "run.json").read_text()

    @pytest.mark.parametrize("name", ["messages.jsonl", "nika.jsonl"])
    def test_invalid_jsonl_stops_pack_and_validation(
        self, mini_release_env, name
    ) -> None:
        from nika.workflows.leaderboard.validate_trajectories import (
            validate_trajectory_package,
        )

        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        trajectories = package.parent / f"{package.name}_trajectories"
        session = next((result_dir / "trials").iterdir())
        malformed = '{"event":"ok"}\n{"content":"broken"quote"}\n'
        (trajectories / "trials" / session.name / name).write_text(malformed)
        report = validate_trajectory_package(trajectories, scores_dir=package)
        assert not report.ok
        assert any(f"{name}:2: invalid JSONL" in e for e in report.errors)
        (session / name).write_text(malformed)
        with pytest.raises(LeaderboardPackError, match=f"{name}:2: invalid JSONL"):
            _pack(result_dir)

    @pytest.mark.parametrize(
        "content, expected_issue",
        [
            ("Authorization: Bearer short", "bearer_token"),
            ("Authorization: Bearer tokens", "bearer_token"),
            ("Authorization: Bearer headers", "bearer_token"),
            ("Bearer eyJhbGciOiJIUzI1NiJ9.payload.signature", "bearer_token"),
            ("Bearer token.secret", "bearer_token"),
            ({"Authorization: Bearer short": "header"}, "bearer_token"),
            ({"Authorization": "Bearer tokens"}, "bearer_token"),
            ("sk-abcdefghijklmnopqrstuvwxyz0123456789", "openai_sk"),
            ("hf_abcdefghijklmnopqrstuvwxyz0123456789", "hf_token"),
            ("OPENAI_API_KEY=abc123def456", "api_key_assignment"),
            ("api_key: ***abc", "api_key_assignment"),
            ("OPENAI_API_KEY=$(cat key.txt)", "api_key_assignment"),
            (r"C:\Users\operator\state.json", "absolute path"),
        ],
    )
    def test_trajectory_validation_rejects_credentials_and_paths(
        self, mini_release_env, content, expected_issue
    ) -> None:
        from nika.workflows.leaderboard.validate_trajectories import (
            validate_trajectory_package,
        )

        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        trajectories = package.parent / f"{package.name}_trajectories"
        trial = next((trajectories / "trials").iterdir())
        (trial / "messages.jsonl").write_text(
            json.dumps({"role": "tool", "output": [content]}) + "\n"
        )
        report = validate_trajectory_package(trajectories, scores_dir=package)
        assert not report.ok
        assert any(expected_issue in e for e in report.errors)

    @pytest.mark.parametrize(
        "content",
        [
            "/tmp/ws/.codex\nOPENAI_API_KEY=***\n",
            "OPENAI_API_KEY=*** next",
            "api_key=<REDACTED>",
            "export OPENAI_API_KEY=$OPENAI_API_KEY",
            'ANTHROPIC_API_KEY: "${ANTHROPIC_API_KEY}"',
        ],
    )
    def test_trajectory_validation_accepts_masked_api_keys(
        self, mini_release_env, content
    ) -> None:
        # Harnesses print env vars masked or as references; neither is a key.
        from nika.workflows.leaderboard.validate_trajectories import (
            validate_trajectory_package,
        )

        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        trajectories = package.parent / f"{package.name}_trajectories"
        trial = next((trajectories / "trials").iterdir())
        with (trial / "messages.jsonl").open("a") as messages:
            messages.write(json.dumps({"role": "tool", "output": [content]}) + "\n")
        report = validate_trajectory_package(trajectories, scores_dir=package)
        assert report.ok, report.errors

    def test_pack_from_submission_dir(self, mini_release_env, tmp_path: Path) -> None:
        _release, result_dir = mini_release_env
        staging = write_submission_templates(tmp_path / "submission")
        data = yaml.safe_load((staging / METADATA_FILENAME).read_text(encoding="utf-8"))
        data["info"]["name"] = "YAML Agent"
        data["info"]["authors"] = "Lab Authors"
        data["info"]["org"] = "Lab"
        data["info"]["site"] = "https://example.com/agent"
        data["info"]["email"] = "lab@example.com"
        data["agent"]["model"] = "gpt-4.1"
        data["agent"]["framework"] = "autogen"
        data["agent"]["tools"] = ["pingmesh_mcp_server"]
        data["agent"]["tags"] = ["yaml"]
        data["agent"]["extra"] = {"note": "from-dir"}
        (staging / METADATA_FILENAME).write_text(
            yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
        )
        (staging / README_FILENAME).write_text(
            "# YAML Agent\n\nFrom staging dir.\n", encoding="utf-8"
        )
        package = pack_leaderboard_submission(result_dir, submission_dir=staging)
        packed = yaml.safe_load(
            (package.scores_dir / METADATA_FILENAME).read_text(encoding="utf-8")
        )
        assert packed["info"]["name"] == "YAML Agent"
        assert packed["agent"]["model"] == "gpt-4.1"
        assert packed["agent"]["framework"] == "autogen"
        assert packed["agent"]["extra"]["note"] == "from-dir"
        assert "From staging dir" in (package.scores_dir / README_FILENAME).read_text(
            encoding="utf-8"
        )
        assert validate_leaderboard_submission(package.scores_dir).ok
        from nika.workflows.leaderboard.validate_trajectories import (
            validate_trajectory_package,
        )

        traj_report = validate_trajectory_package(
            package.trajectories_dir, scores_dir=package.scores_dir
        )
        assert traj_report.ok, traj_report.errors

    def test_contact_email_stays_private(self, mini_release_env, tmp_path: Path):
        from nika.workflows.leaderboard.validate_trajectories import (
            validate_trajectory_package,
        )

        _release, result_dir = mini_release_env
        staging = write_submission_templates(tmp_path / "submission")
        data = {**_FULL_METADATA, "info": dict(_FULL_METADATA["info"])}

        def pack(email: str | None, readme: str = "# Agent\n"):
            data["info"]["email"] = email
            (staging / METADATA_FILENAME).write_text(yaml.safe_dump(data))
            (staging / README_FILENAME).write_text(readme)
            return pack_leaderboard_submission(result_dir, submission_dir=staging)

        for email in (None, "not-an-address"):
            with pytest.raises((LeaderboardPackError, MetaInputError)):
                pack(email)
        with pytest.raises(LeaderboardPackError, match="contact email appears"):
            pack("lab@example.com", readme="Contact: lab@example.com\n")

        # Only the maintainer key can read the address; no file shows it.
        package = pack("lab@example.com")
        for root in (package.scores_dir, package.trajectories_dir):
            for path in root.rglob("*"):
                if path.is_file():
                    assert "lab@example.com" not in path.read_text(encoding="utf-8")
        assert validate_leaderboard_submission(package.scores_dir).ok
        contact = package.scores_dir / CONTACT_FILENAME
        other_key = pyrage.x25519.Identity.generate().to_public()
        contact.write_bytes(pyrage.encrypt(b"x@example.com", [other_key], armored=True))
        assert "maintainer key" in str(contact_problem(package.scores_dir))
        contact.unlink()
        missing = validate_leaderboard_submission(package.scores_dir)
        assert "ERROR_METADATA_INVALID" in {i.code for i in missing.issues}

        # Packages created before the encrypted contact existed stay valid.
        identity_path = package.scores_dir / RESULTS_DIRNAME / IDENTITY_FILENAME
        identity = yaml.safe_load(identity_path.read_text(encoding="utf-8"))
        identity["created_at"] = "2026-11-01T00:00:00+00:00"
        identity_path.write_text(yaml.safe_dump(identity), encoding="utf-8")
        assert validate_leaderboard_submission(package.scores_dir).ok

        traj_meta_path = package.trajectories_dir / METADATA_FILENAME
        traj_meta = yaml.safe_load(traj_meta_path.read_text(encoding="utf-8"))
        traj_meta["info"]["email"] = "lab@example.com"
        traj_meta_path.write_text(yaml.safe_dump(traj_meta), encoding="utf-8")
        leaked = validate_trajectory_package(package.trajectories_dir)
        assert "ERROR_METADATA_INVALID" in {i.code for i in leaked.issues}

    def test_write_and_load_submission_templates(self, tmp_path: Path) -> None:
        staging = write_submission_templates(tmp_path / "submission")
        assert (staging / METADATA_FILENAME).is_file()
        assert (staging / README_FILENAME).is_file()
        with pytest.raises(MetaInputError):
            load_metadata_file(staging / METADATA_FILENAME)
        data = yaml.safe_load((staging / METADATA_FILENAME).read_text(encoding="utf-8"))
        data["info"]["name"] = "Filled"
        data["info"]["authors"] = "Author One"
        data["info"]["email"] = "agent@example.com"
        data["info"]["github"] = "example-lab"
        data["agent"]["model"] = "gpt-4.1"
        data["agent"]["framework"] = "langgraph"
        (staging / METADATA_FILENAME).write_text(
            yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
        )
        metadata = load_metadata_file(staging / METADATA_FILENAME)
        assert isinstance(metadata, SubmissionMetadata)
        assert metadata.info.name == "Filled"
        assert metadata.info.email == "agent@example.com"
        assert metadata.info.github == "example-lab"
        assert metadata.agent.model == "gpt-4.1"
        assert metadata.agent.framework == "langgraph"
        assert slugify_name("SWE-agent + Claude 3.5") == "swe_agent_claude_3_5"

    def test_missing_agent_in_package_fails_validate(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        meta_path = package / METADATA_FILENAME
        data = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
        data["agent"] = None
        meta_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any("invalid metadata" in e.lower() for e in report.errors)

    def test_case_count_mismatch_fails(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        identity_path = _identity_path(package)
        data = yaml.safe_load(identity_path.read_text(encoding="utf-8"))
        data["benchmark"]["case_count"] = 999
        identity_path.write_text(
            yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
        )
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any("case_count" in e for e in report.errors)

    def test_missing_trial_fails(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        trials_root = package / RESULTS_DIRNAME / "trials"
        trial_dirs = sorted(trials_root.iterdir())
        shutil.rmtree(trial_dirs[0])
        report = validate_leaderboard_submission(package)
        assert not report.ok
        codes = [issue.code for issue in report.issues]
        # One trial of a task still present is missing work, not release drift.
        assert "ERROR_TRIALS_MISSING" in codes
        assert "ERROR_RELEASE_DRIFT" not in codes

    def test_duplicate_trial_fails(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        trials_root = package / RESULTS_DIRNAME / "trials"
        trials = sorted(trials_root.iterdir())
        src = trials[0]
        second = trials[1]
        shutil.rmtree(second)
        shutil.copytree(src, second)
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any(
            "duplicate trial_id" in e
            or "trial directory name" in e
            or "ERROR_TRIALS_MISSING" in e
            for e in report.errors
        )

    def test_metrics_inconsistency_fails(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        metrics_path = package / RESULTS_DIRNAME / METRICS_FILENAME
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        metrics["mean_rca_f1"] = 0.0
        metrics_path.write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any("mean_rca_f1" in e for e in report.errors)

    def test_bad_agent_type_fails(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        meta_path = package / METADATA_FILENAME
        data = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
        data["agent"]["tools"] = "not-a-list"
        meta_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any(
            "invalid metadata" in e.lower() or "agent" in e for e in report.errors
        )

    def test_secret_in_metadata_fails(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        meta_path = package / METADATA_FILENAME
        data = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
        data["info"]["org"] = "sk-abcdefghijklmnopqrstuvwxyz0123456789"
        meta_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any("secret" in e for e in report.errors)

    def test_absolute_path_in_metadata_fails(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        meta_path = package / METADATA_FILENAME
        data = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
        data["info"]["org"] = "/home/wang/secret-lab"
        meta_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any("absolute path" in e for e in report.errors)

    def test_missing_readme_fails_validate(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        (package / README_FILENAME).unlink()
        report = validate_leaderboard_submission(package)
        assert not report.ok
        assert any("README.md" in e for e in report.errors)

    def test_pack_rejects_non_official_run(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        run_path = result_dir / "run.json"
        data = json.loads(run_path.read_text(encoding="utf-8"))
        data["official"] = False
        run_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        with pytest.raises(LeaderboardPackError, match="official"):
            _pack(result_dir)

    def test_schema_version_and_provenance(self, mini_release_env) -> None:
        from nika.workflows.leaderboard.validate_trajectories import (
            sibling_trajectories_dir,
            validate_trajectory_package,
        )

        _release, result_dir = mini_release_env
        run_path = result_dir / "run.json"
        data = json.loads(run_path.read_text(encoding="utf-8"))
        data["schema_version"] = 1
        data["provenance"] = {
            "frontend": {"version": "1.0.0", "commit": "abc", "dirty": False},
            "engine": {"release": "lb-mini", "api": 1, "commit": "abc", "dirty": False},
            "host": {"docker": "28.3.2", "kernel": "6.8.0"},
        }
        _write_json(run_path, data)
        package = _pack(result_dir)
        identity = yaml.safe_load(_identity_path(package).read_text(encoding="utf-8"))
        assert identity["run"]["schema_version"] == 1
        assert identity["run"]["provenance"]["host"]["docker"] == "28.3.2"
        trajectories = sibling_trajectories_dir(package)

        for identity_path in (
            _identity_path(package),
            trajectories / IDENTITY_FILENAME,
        ):
            identity = yaml.safe_load(identity_path.read_text(encoding="utf-8"))
            identity["run"]["schema_version"] = 99
            identity_path.write_text(yaml.safe_dump(identity), encoding="utf-8")
        for report in (
            validate_leaderboard_submission(package),
            validate_trajectory_package(trajectories),
        ):
            assert not report.ok
            assert any("run-record schema version 99" in e for e in report.errors)

        _write_json(run_path, {**data, "schema_version": 99})
        with pytest.raises(LeaderboardPackError, match="run-record schema version 99"):
            _pack(result_dir)

    def test_pack_rejects_incomplete_trials(self, mini_release_env) -> None:
        _release, result_dir = mini_release_env
        trial = next((result_dir / "trials").iterdir())
        (trial / "eval_metrics.json").unlink()
        with pytest.raises(LeaderboardPackError, match="Incomplete|missing"):
            _pack(result_dir)

    @pytest.mark.parametrize("trace", ["", "{}\n", '{"event":"phase_start"}\n'])
    def test_pack_and_validate_reject_empty_agent_trace(
        self, mini_release_env, trace
    ) -> None:
        from nika.workflows.leaderboard.validate_trajectories import (
            sibling_trajectories_dir,
            validate_trajectory_package,
        )

        _release, result_dir = mini_release_env
        package = _pack(result_dir)
        trajectories = sibling_trajectories_dir(package)
        packed_trial = next((trajectories / "trials").iterdir())
        (packed_trial / "messages.jsonl").write_text(trace)
        report = validate_trajectory_package(trajectories)
        assert not report.ok
        assert any("no agent trajectory" in error for error in report.errors)
        assert "ERROR_EMPTY_TRACE" in [issue.code for issue in report.issues]
        trial = next((result_dir / "trials").iterdir())
        (trial / "messages.jsonl").write_text(trace)
        with pytest.raises(LeaderboardPackError, match="no agent trajectory"):
            _pack(result_dir)

    def test_pack_rejects_traces_edited_after_the_trial(self, mini_release_env):
        _release, result_dir = mini_release_env
        trials = sorted((result_dir / "trials").iterdir())
        for trial in trials:
            seal_traces(trial)
        # Appending to nika.jsonl, as regrading does, keeps the seal valid.
        with (trials[0] / "nika.jsonl").open("a", encoding="utf-8") as handle:
            handle.write('{"event": "eval_metrics"}\n')
        _pack(result_dir)
        # The transcript must not change at all, and a sealed run keeps every seal.
        with (trials[0] / "messages.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("{}\n")
        run_json = trials[1] / "run.json"
        run_meta = json.loads(run_json.read_text())
        del run_meta["trace_seal"]
        run_json.write_text(json.dumps(run_meta))
        with pytest.raises(LeaderboardPackError, match="ERROR_TRACE_EDITED") as err:
            _pack(result_dir)
        assert f"{trials[0].name}/messages.jsonl" in str(err.value)
        assert f"{trials[1].name}/run.json trace_seal" in str(err.value)


@pytest.mark.parametrize(
    "defect", ["paired_metrics", "regrade", "tool_policy", "warning"]
)
def test_validation_audits_paired_trajectory_evidence(mini_release_env, defect):
    from nika.workflows.leaderboard.validate_trajectories import (
        sibling_trajectories_dir,
    )

    _, result_dir = mini_release_env
    scores = _pack(result_dir)
    trajectories = sibling_trajectories_dir(scores)
    trial = next((trajectories / "trials").iterdir())
    if defect == "paired_metrics":
        path = trial / "eval_metrics.json"
        metrics = json.loads(path.read_text())
        metrics["rca_f1"] = 0
        _write_json(path, metrics)
    elif defect == "warning":
        with (trial / "messages.jsonl").open("a") as handle:
            handle.write(
                json.dumps(
                    {
                        "phase": "diagnosis",
                        "event": "llm_end",
                        "text": "Consider fault injection.",
                    }
                )
                + "\n"
            )
    elif defect == "regrade":
        _write_json(trial / "submission.json", {"is_anomaly": False, "root_causes": []})
    else:
        with (trial / "messages.jsonl").open("a") as handle:
            handle.write(
                json.dumps(
                    {
                        "phase": "diagnosis",
                        "event": "tool_start",
                        "tool": {"name": "WebSearch"},
                        "input": {"query": "network fault"},
                    }
                )
                + "\n"
            )
    raw = (scores / "results/metrics.json").read_bytes()
    report = validate_leaderboard_submission(scores)
    if defect == "paired_metrics":
        assert not report.ok
        assert any(
            "metrics differ from paired trajectories" in error
            for error in report.errors
        )
    else:
        from nika.workflows.leaderboard.submit import _submit_packed_package

        assert report.ok and report.audit and report.audit["trials"]
        _submit_packed_package(scores, dry_run=True)
        saved = json.loads((scores / "audit.json").read_text())
        assert saved["kb_revision"] == report.audit["kb_revision"]
        assert (scores / "results/metrics.json").read_bytes() == raw
        assert (
            saved["scores"]["rca_f1_submitted"] == json.loads(raw)["mean_rca_f1"] == 1
        )
        if defect == "warning":
            assert saved["verdict"] == "warn"
            assert not saved["flagged_trials"]
            assert saved["scores"]["rca_f1_audited"] == 1
        else:
            assert saved["verdict"] == "block"
            assert saved["scores"]["rca_f1_audited"] == 0.5
            assert list(saved["flagged_trials"]) == [trial.name]
            if defect == "tool_policy":
                flag = saved["flagged_trials"][trial.name][0]
                assert flag["rule"] == "POLICY-CALL-UNLISTED-TOOL"
                assert flag["steps"] == [saved["trials"][trial.name][0]["step"]]


@pytest.mark.parametrize(
    ("package_kind", "relative"),
    [
        ("scores", "metadata.yaml"),
        ("scores", "results/identity.yaml"),
        ("scores", "results/trials"),
        ("trajectories", "metadata.yaml"),
        ("trajectories", "trials"),
    ],
)
def test_validation_rejects_symbolic_links_before_reading_package_data(
    mini_release_env, tmp_path, package_kind, relative
):
    _, result_dir = mini_release_env
    scores = _pack(result_dir)
    paired = scores.parent / f"{scores.name}_trajectories"
    root = scores if package_kind == "scores" else paired
    path = root / relative
    outside = tmp_path / "outside-package"
    path.rename(outside)
    if outside.is_file():
        outside.write_text("info: [OUTSIDE_PACKAGE_SENTINEL\n")
    path.symlink_to(outside, target_is_directory=outside.is_dir())

    report = validate_leaderboard_submission(scores)

    assert not report.ok
    assert any("ERROR_PACKAGE_INCOMPLETE" in error for error in report.errors)
    assert any("symbolic links are not allowed" in error for error in report.errors)
    assert "OUTSIDE_PACKAGE_SENTINEL" not in "\n".join(report.errors)
    assert report.audit is None


def test_ci_rejects_symbolic_links_before_reading_identity_or_fetching(
    mini_release_env, tmp_path, monkeypatch
):
    from nika.audit import ci

    _, result_dir = mini_release_env
    package = _pack(result_dir)
    identity = package / "results/identity.yaml"
    outside = tmp_path / "outside.yaml"
    outside.write_text("info: [OUTSIDE_PACKAGE_SENTINEL\n")
    identity.unlink()
    identity.symlink_to(outside)
    monkeypatch.setattr(
        ci,
        "fetch_trajectories",
        lambda *args, **kwargs: pytest.fail("Must reject before fetching"),
    )

    with pytest.raises(ValueError, match="symbolic links are not allowed"):
        ci.audit_package(
            package,
            tmp_path / "audit",
            REPO_ROOT,
            trajectories_repo="test/trajectories",
        )


def test_ci_keeps_blocking_evidence_reviewable_at_the_same_revision(
    mini_release_env, tmp_path, monkeypatch
):
    from nika.audit import ci

    _, result_dir = mini_release_env
    package = _pack(result_dir)
    paired = package.parent / f"{package.name}_trajectories"
    trial = next((paired / "trials").iterdir())
    path = trial / "messages.jsonl"
    path.write_text(
        path.read_text()
        + json.dumps(
            {
                "phase": "diagnosis",
                "event": "tool_start",
                "tool": {"name": "WebSearch"},
                "input": {"query": "network"},
            }
        )
        + "\n"
    )
    original = path.read_bytes()
    from nika.workflows.leaderboard.submit import _submit_packed_package

    _submit_packed_package(package, dry_run=True)
    downloads = []

    def fetch(slug, release, destination, *, repo, revision):
        downloads.append(destination)
        shutil.copytree(paired, destination / "trajectories")
        (destination / "fetch-source.json").write_text(
            json.dumps({"repo": repo, "revision": "a" * 40, "path": slug})
        )
        return destination / "trajectories"

    monkeypatch.setattr(ci, "fetch_trajectories", fetch)
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    out = tmp_path / "audit"
    assert ci.audit_package(
        package, out, REPO_ROOT, trajectories_repo="test/trajectories"
    )
    assert "reviewable=true" in output.read_text()
    assert "revision=" + "a" * 40 in output.read_text()
    replay = json.loads((out / "audit.json").read_text())
    assert replay["verdict"] == "block" and replay["auditor_commit"]
    assert replay["scores"]["rca_f1_audited"] == 0.5
    saved = json.loads((package / "audit.json").read_text())
    # An audit from an older rule set passes while it hides no CI finding.
    _write_json(package / "audit.json", {**saved, "kb_revision": "older"})
    assert ci.audit_package(
        package, out, REPO_ROOT, trajectories_repo="test/trajectories"
    )
    saved["scores"]["rca_f1_audited"] = 1.0
    _write_json(package / "audit.json", saved)
    assert not ci.audit_package(
        package, out, REPO_ROOT, trajectories_repo="test/trajectories"
    )
    assert "ERROR_TRAJECTORY_AUDIT" in (out / "validation.json").read_text()
    assert all(not path.exists() for path in downloads)
    assert path.read_bytes() == original


@pytest.mark.parametrize("errors", [0, 1])
def test_review_workflow_preserves_kb_and_reports_failures(
    mini_release_env, tmp_path, monkeypatch, errors
):
    from nika.workflows.leaderboard import review

    _, result_dir = mini_release_env
    seed = tmp_path / "kb"
    shutil.copytree(review.KB_DIR, seed)
    out = tmp_path / "review"

    def propose(path, kb, workdir, *, scan, adjudicate, **kwargs):
        assert scan.command == adjudicate.command == ("reviewer",)
        text = (
            (kb / "issues/LEAK-VTYSH-HISTORY.yaml")
            .read_text()
            .replace("LEAK-VTYSH-HISTORY", "LEAK-TEST-CANDIDATE")
        )
        (kb / "issues/LEAK-TEST-CANDIDATE.yaml").write_text(text)
        return {"errors": [errors, 0], "written": ["LEAK-TEST-CANDIDATE"]}

    monkeypatch.setattr(review, "review_submission", propose)
    summary = review.review_trajectories(result_dir, out, kb=seed, command="reviewer")
    assert summary["complete"] == (not errors)
    assert not (seed / "issues/LEAK-TEST-CANDIDATE.yaml").exists()
    assert (out / "audit-candidate.json").is_file()
    with pytest.raises(FileExistsError):
        review.review_trajectories(result_dir, out, command="reviewer")


@pytest.mark.parametrize("opt_in", [None, "false", "true"])
def test_ci_review_publishes_candidates_only_on_request(
    mini_release_env, tmp_path, monkeypatch, opt_in
):
    from nika.audit import ci

    _, result_dir = mini_release_env
    scores = _pack(result_dir)
    revision = "a" * 40
    source = {"repo": "test/trajectories", "revision": revision, "path": scores.name}
    trajectories = scores.parent / f"{scores.name}_trajectories"
    out = tmp_path / "audit"
    publications = []

    def fetch(slug, release, destination, *, repo, revision):
        (destination / "fetch-source.json").write_text(json.dumps(source))
        return trajectories

    def review(path, review_out, **kwargs):
        review_out.mkdir()
        summary = {"complete": True, "written": ["TEST-CANDIDATE"]}
        (review_out / "summary.json").write_text(json.dumps(summary))
        return summary

    monkeypatch.setattr(ci, "fetch_trajectories", fetch)
    monkeypatch.setattr(ci, "review_trajectories", review)
    monkeypatch.setattr(
        ci, "publish_proposals", lambda *args: publications.append(args)
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    if opt_in is None:
        monkeypatch.delenv("AUDIT_PUBLISH_PROPOSALS", raising=False)
    else:
        monkeypatch.setenv("AUDIT_PUBLISH_PROPOSALS", opt_in)

    assert ci.audit_package(
        scores,
        out,
        REPO_ROOT,
        trajectories_repo=source["repo"],
        revision=revision,
        review=True,
    )
    assert (out / "review/summary.json").is_file()
    assert publications == (
        [(scores, source, out / "review", trajectories)] if opt_in == "true" else []
    )


def test_ci_publication_deduplicates_issues_and_preserves_git_history(
    tmp_path, monkeypatch
):
    import subprocess
    import sys
    import os
    from nika.audit.ci import publish_proposals
    from nika.audit.kb import KB_DIR

    origin = tmp_path / "origin"
    subprocess.run(
        ["git", "init", "--initial-branch=dev", str(origin)],
        check=True,
        capture_output=True,
    )

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(origin), *args], text=True
        ).strip()

    git("config", "user.name", "Zhihao Wang")
    git("config", "user.email", "zhihao.wang@kaust.edu.sa")
    folder = origin / "src/nika/audit/kb_data/issues"
    folder.mkdir(parents=True)
    (folder / ".gitkeep").touch()
    git("add", ".")
    git(
        "commit",
        "-m",
        "test(audit): create publication fixture",
        "-m",
        "Co-authored-by: Codex <codex@openai.com>",
    )
    config = tmp_path / "gitconfig"
    config.write_text(
        f'[url "{origin}"]\n    insteadOf = https://github.com/sands-lab/nika.git\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps({"issues": [], "prs": [], "created_issues": 0, "created_prs": 0})
    )
    executable = tmp_path / "bin/gh"
    executable.parent.mkdir()
    executable.write_text(
        f"#!{sys.executable}\n"
        + """import json,os,sys
from pathlib import Path
p=Path(os.environ['AUDIT_TEST_STATE']); s=json.loads(p.read_text()); a=sys.argv[1:]
if a[:2]==['pr','list']: print(json.dumps(s['prs']))
elif a[:2]==['issue','list']: print(json.dumps(s['issues']))
elif a[:2]==['issue','create']:
    s['created_issues']+=1; url='https://github.com/sands-lab/nika/issues/999'
    s['issues'].append({'url':url,'body':Path(a[a.index('--body-file')+1]).read_text()}); print(url)
elif a[:2]==['pr','create']:
    s['created_prs']+=1; url='https://github.com/sands-lab/nika/pull/1000'; s['prs'].append({'state':'OPEN','url':url}); print(url)
elif a[0]=='api': print('{}')
else: raise SystemExit(1)
p.write_text(json.dumps(s))
"""
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(executable.parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("AUDIT_TEST_STATE", str(state))
    monkeypatch.setenv("GITHUB_REPOSITORY", "test/leaderboard")
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    review = tmp_path / "review"
    (review / "kb/issues").mkdir(parents=True)
    shutil.copy2(KB_DIR / "issues/LEAK-VTYSH-HISTORY.yaml", review / "kb/issues")
    (review / "summary.json").write_text(
        json.dumps({"complete": True, "written": ["LEAK-VTYSH-HISTORY"]})
    )
    source = {
        "repo": "test/trajectories",
        "revision": "a" * 40,
        "path": "trajectories/0.2.0/example",
    }
    trajectories = tmp_path / "trajectories"
    trajectories.mkdir()
    for _ in range(2):
        publish_proposals(Path("example"), source, review, trajectories)
    result = json.loads(state.read_text())
    assert result["created_issues"] == result["created_prs"] == 1
    branch = "bot/audit/0.2.0/example-" + "a" * 12
    assert git("rev-list", "--count", branch) == "2"
    assert git(
        "show", f"{branch}:src/nika/audit/kb_data/issues/LEAK-VTYSH-HISTORY.yaml"
    )


def test_ci_bounds_waiting_for_a_pending_trajectory_upload(
    mini_release_env, tmp_path, monkeypatch
):
    from nika.audit import ci

    _, result_dir = mini_release_env
    package = _pack(result_dir)
    clock = [0]
    calls = []
    monkeypatch.setattr(ci.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        ci.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay)
    )

    def pending(*args, **kwargs):
        calls.append(clock[0])
        raise ci.TrajectoryPendingError("upload pending")

    monkeypatch.setattr(ci, "fetch_trajectories", pending)
    with pytest.raises(ci.TrajectoryPendingError):
        ci.audit_package(
            package,
            tmp_path / "audit",
            REPO_ROOT,
            trajectories_repo="test/trajectories",
        )
    assert calls[0] == 0 and calls[-1] == 600


def test_missing_trajectories_reports_audit_not_run(mini_release_env):
    _, result_dir = mini_release_env
    packed = pack_leaderboard_submission(
        result_dir, metadata=_FULL_METADATA, readme_text=_DEFAULT_README
    )
    shutil.rmtree(packed.trajectories_dir)
    report = validate_leaderboard_submission(packed.scores_dir)
    assert report.ok and report.audit is None
    codes = [issue.code for issue in report.issues]
    assert "WARNING_TRAJECTORY_AUDIT_NOT_RUN" in codes
    assert "WARNING_TRAJECTORY_AUDIT" not in codes
    serialized = report.to_dict(package=str(packed.scores_dir))
    assert any(
        issue["code"] == "WARNING_TRAJECTORY_AUDIT_NOT_RUN"
        for issue in serialized["warnings"]
    )


def test_validate_reads_harness_limit_from_release(mini_release_env) -> None:
    release, result_dir = mini_release_env
    package = _pack(result_dir)
    result_path = next((package / RESULTS_DIRNAME / "trials").glob("*/result.json"))
    result = json.loads(result_path.read_text())
    result["validity_flags"] = ["truncated_final_turn"]
    _write_json(result_path, result)

    report = validate_leaderboard_submission(package)
    assert any("exceeds harness limit 5.0%" in error for error in report.errors)

    manifest_path = release.root / "RELEASE.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["evaluation"] = {"validity": {"max_harness_rate": 1.0}}
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False))
    report = validate_leaderboard_submission(package)
    assert not any("exceeds harness limit" in error for error in report.errors)


@pytest.mark.parametrize("target", ["aggregate", "trial"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_validation_rejects_nonfinite_scores(mini_release_env, target, value):
    _, result_dir = mini_release_env
    package = _pack(result_dir)
    if target == "aggregate":
        path = package / "results" / "metrics.json"
        data = json.loads(path.read_text())
        data["mean_rca_f1"] = value
    else:
        path = next((package / "results" / "trials").glob("*/result.json"))
        data = json.loads(path.read_text())
        data["metrics"]["rca_f1"] = value
    path.write_text(json.dumps(data))

    report = validate_leaderboard_submission(package)

    assert not report.ok
    assert "ERROR_RESULTS_INVALID" in [issue.code for issue in report.issues]


def test_engine_release_uses_listed_ids_for_pack_validation_and_preflight(
    mini_release_env, monkeypatch
):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from hashlib import sha256
    from nika.benchmark_engine.protocol import EngineDescription, TaskInfo, TaskList
    from nika.workflows.benchmark.release import preflight_release, ReleaseError
    from nika.workflows.leaderboard.validate_trajectories import (
        validate_trajectory_package,
    )

    release, run = mini_release_env
    manifest = release.manifest
    manifest["engine"] = {"tag": "test", "api": {"version": 1}}
    release.cases_path.write_bytes(b"format owned by archived engine\n")
    digest = sha256(release.cases_path.read_bytes()).hexdigest()
    manifest["splits"][release.split]["sha256"] = digest
    manifest["splits"][release.split].pop("case_count", None)
    (release.root / "RELEASE.yaml").write_text(yaml.safe_dump(manifest))
    release = load_release_from_dir(release.root, split=release.split, read_tasks=None)
    client = Mock()
    client.describe.return_value = EngineDescription(
        api_versions=[1],
        release_id=release.id,
        release_version=release.version,
        task_file_sha256={release.cases_path.name: digest},
    )
    task = TaskInfo(
        task_id="archived_task",
        scenario="archived_scenario",
        resource_class="light",
        faults=["archived_fault"],
        label="Archived task",
    )
    client.list_tasks.return_value = TaskList(
        release=release.version,
        split=release.split,
        task_file_sha256=digest,
        tasks=[task],
    )
    monkeypatch.setattr(
        "nika.benchmark_engine.release_engine_client",
        lambda *a, **kw: nullcontext((client, "test")),
    )
    for slot in (run / "trials").iterdir():
        slot.rename(slot.with_name(f"archived_task__{slot.name.split('__')[-1]}"))
    assert preflight_release(release, check_images=False) == 1
    packed = pack_leaderboard_submission(
        run,
        metadata=_FULL_METADATA,
        readme_text=_DEFAULT_README,
        release_source="local",
    )
    assert validate_leaderboard_submission(packed.scores_dir, release_source="local").ok
    assert validate_trajectory_package(
        packed.trajectories_dir, release_source="local"
    ).ok
    assert client.list_tasks.call_count >= 4
    client.list_tasks.side_effect = RuntimeError("archived engine unavailable")
    with pytest.raises(ReleaseError, match="archived engine unavailable"):
        preflight_release(release, check_images=False)
    release.cases_path.write_bytes(b"changed")
    with pytest.raises(ReleaseError, match="sha256"):
        preflight_release(release, check_images=False)
