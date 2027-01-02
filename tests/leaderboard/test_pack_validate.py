"""Leaderboard packaging and validation contracts."""

from __future__ import annotations

import json
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any

import pyrage
import pytest
import yaml

from nika.config import REPO_ROOT
from nika.evaluator.score_status import SCORE_KEYS, ScoreStatus
from nika.release.catalog import (
    BenchmarkRelease,
    load_release_from_dir,
)
from nika.utils.session_artifacts import seal_traces
from nika.workflows.benchmark.trials import expand_trials, trial_dir
from nika.workflows.leaderboard.contact import (
    CONTACT_FILENAME,
    contact_error,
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
from nika.workflows.leaderboard.validate_trajectories import (
    sibling_trajectories_dir,
    validate_trajectory_package,
)
from tests.leaderboard.helpers import _write_json, _write_mocked_trial

pytestmark = pytest.mark.contract


def _write_trial_artifacts(
    session_dir: Path,
    *,
    outcome: str = "success",
    score_status: ScoreStatus | None = None,
    rca_f1: float = 1.0,
    predicted_fault_types: list[str] | None = None,
) -> None:
    case_key, index = session_dir.name.rsplit("__t", 1)
    overrides = {}
    if score_status in (None, "scored") and rca_f1 != 1.0:
        overrides = {
            key: rca_f1 for key in SCORE_KEYS if key.startswith(("rca_", "fault_type_"))
        }
    _write_mocked_trial(
        session_dir,
        trial_id=session_dir.name,
        trial_index=int(index),
        case_key=case_key,
        scenario="dc_clos",
        failure="link_down",
        release_meta=None,
        outcome=outcome,
        score_status=score_status,
        predicted_fault_types=predicted_fault_types,
        extra_metrics=overrides,
    )


def _write_run_config(result_dir: Path, release: BenchmarkRelease, run_id: str) -> None:
    result_dir.mkdir(parents=True)
    run_cfg = {
        "run_id": run_id,
        "schema_version": 1,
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


def _build_release_run(tmp_path: Path, release: BenchmarkRelease) -> Path:
    result_dir = tmp_path / "results" / "run1"
    _write_run_config(result_dir, release, "testrun01")
    for trial in expand_trials(release.cases, release.n_trials):
        _write_trial_artifacts(trial_dir(result_dir, trial.case_key, trial.trial_index))
    return result_dir


@pytest.fixture
def mini_release_env(tmp_path: Path, mini_release: BenchmarkRelease):
    return mini_release, _build_release_run(tmp_path, mini_release)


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


def _pack(result_dir: Path, *, metadata=_FULL_METADATA, **overrides) -> Path:
    return pack_leaderboard_submission(
        result_dir, metadata=metadata, readme_text=_DEFAULT_README, **overrides
    ).scores_dir


@pytest.fixture(scope="module")
def packed_example(tmp_path_factory, frozen_release):
    """Create one real, pristine package for validation and replacement checks."""
    release = load_release_from_dir(frozen_release, split="dev")
    run = _build_release_run(tmp_path_factory.mktemp("packed-example"), release)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("nika.release.catalog.RELEASES_DIR", frozen_release.parent)
        return _pack(run, release_source="local")


@pytest.fixture
def package(mini_release_env, packed_example) -> Path:
    """Each test owns both copies, including permissions, links and backups."""
    _, run = mini_release_env
    for root in (packed_example, sibling_trajectories_dir(packed_example)):
        shutil.copytree(root, run / root.name)
    return run / packed_example.name


def _read_jsonl(path: Path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def _append_event(path: Path, event: dict):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")


def _identity_path(package: Path) -> Path:
    return package / RESULTS_DIRNAME / IDENTITY_FILENAME


def test_summary_and_package_use_the_same_tasks(mini_release, tmp_path, monkeypatch):
    from dataclasses import replace

    from nika.task_identity import task_id_for_row
    from nika.workflows.eval.report import build_summary_report

    core = dict(mini_release.cases[0], slice="core")
    detection = dict(core, topo_size="m", objectives=["detection"])
    twin = dict(
        core,
        slice="vendor_twin",
        device_profile="sonic",
        router_platform="sonic",
        vendor_tier="C",
        base_task_id=task_id_for_row(core),
    )
    release = replace(mini_release, cases=[core, detection, twin], case_count=3)
    monkeypatch.setattr(
        "nika.release.catalog.load_release_from_dir",
        lambda *args, **kwargs: release,
    )
    root = _build_release_run(tmp_path / "mixed", release)
    second = trial_dir(root, task_id_for_row(core), 2)
    _write_trial_artifacts(second, outcome="agent_failed")
    paths = sorted((root / "trials").iterdir())
    package = _pack(root, release_source="local")
    metrics = json.loads((package / RESULTS_DIRNAME / METRICS_FILENAME).read_text())
    report = build_summary_report(paths, result_dir=root)
    assert report.n_trials_expected == metrics["n_trials_expected"] == 6
    assert report.main_score == metrics["main_score"] == 0.5
    assert report.mean_detection_score == metrics["mean_detection_score"] == 0.75
    assert report.conditional_mean_rca_f1 == metrics["conditional_mean_rca_f1"] == 1
    first = trial_dir(root, task_id_for_row(core), 1)
    partial = build_summary_report([first], result_dir=root)
    assert partial.main_score == 0.5
    assert partial.n_trials_expected == 4
    filtered = build_summary_report([first], result_dir=root, n_trials_expected=1)
    assert filtered.main_score == 1.0

    for index in (1, 2):
        vendor = trial_dir(root, task_id_for_row(twin), index)
        vendor.rename(tmp_path / vendor.name)
    _pack(root, out_dir=package, release_source="local")
    for base in (package / RESULTS_DIRNAME, sibling_trajectories_dir(package)):
        assert {p.name for p in (base / "trials").iterdir()} == {
            p.name for p in paths if p.exists()
        }

    run = second / "run.json"
    _write_json(run, {**json.loads(run.read_text()), "scoring_id": "other"})
    with pytest.raises(ValueError, match="scoring_id"):
        build_summary_report(paths, result_dir=root)


def test_scored_trial_must_record_its_rubric(mini_release_env):
    _, root = mini_release_env
    package = _pack(root)
    trajectories = sibling_trajectories_dir(package)
    for directory in (root, trajectories):
        path = next((directory / "trials").glob("*/run.json"))
        trial = json.loads(path.read_text())
        del trial["scoring_id"]
        _write_json(path, trial)
    with pytest.raises(LeaderboardPackError, match="scoring_id"):
        _pack(root)
    report = validate_trajectory_package(trajectories)
    assert not report.ok and "scoring_id" in report.render_text()


@pytest.mark.parametrize("key", ["case_consistency", "mean_rca_f1"])
def test_validation_recomputes_required_aggregates(package, key):
    path = package / RESULTS_DIRNAME / METRICS_FILENAME
    metrics = json.loads(path.read_text())
    if key == "case_consistency":
        del metrics[key]
    else:
        metrics[key] = 0.0
    _write_json(path, metrics)
    report = validate_leaderboard_submission(package)
    assert not report.ok and any(key in error for error in report.errors)


def test_packaged_copies_do_not_become_source_trials(mini_release_env) -> None:
    from nika.utils.session_artifacts import iter_session_dirs

    _, result_dir = mini_release_env
    source = iter_session_dirs(result_dir)
    assert source
    trajectories = sibling_trajectories_dir(_pack(result_dir))
    # A copied or renamed package still contains the same session IDs.
    export = trajectories.rename(result_dir / "export")
    assert iter_session_dirs(result_dir) == source
    assert {p.name for p in iter_session_dirs(export)} == {p.name for p in source}


def test_absent_fault_warns_and_preserves_scores(mini_release_env, package):
    _, result_dir = mini_release_env
    trajectories = sibling_trajectories_dir(package)
    assert validate_leaderboard_submission(package).ok
    assert validate_trajectory_package(trajectories).ok
    session = next((result_dir / "trials").iterdir())
    original_metrics = (session / "eval_metrics.json").read_bytes()
    for trial in (session, trajectories / "trials" / session.name):
        _append_event(
            trial / "nika.jsonl",
            {
                "event": "fault_presence_recheck",
                "data": {
                    "phase": "before_cleanup",
                    "fault": "link_down",
                    "result": "absent",
                },
            },
        )
    trajectory_report = validate_trajectory_package(trajectories)
    contact = package / CONTACT_FILENAME
    package.chmod(0o700)
    contact.chmod(0o600)
    repacked = _pack(result_dir, out_dir=package)
    assert package.stat().st_mode & 0o077 == contact.stat().st_mode & 0o077 == 0
    assert (session / "eval_metrics.json").read_bytes() == original_metrics
    result_path = repacked / RESULTS_DIRNAME / "trials" / session.name / "result.json"
    assert (
        "fault_absent_at_cleanup"
        in json.loads(result_path.read_text())["validity_flags"]
    )
    for report in (trajectory_report, validate_leaderboard_submission(repacked)):
        assert report.ok, report.errors
        assert any("WARNING_FAULT_ABSENT" in warning for warning in report.warnings)


def test_cli_submit_generates_metadata_and_validates_offline(
    mini_release_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from nika.cli.main import app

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


def _package_files(package):
    return {
        path: path.read_bytes()
        for root in (package, sibling_trajectories_dir(package))
        for path in root.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize(
    "defect",
    [
        "scores-link",
        "trajectories-link",
        "inside-link",
        "unrelated",
        "other-run",
        "input-link",
        "extra-trial",
        "trials",
    ],
)
def test_pack_only_overwrites_owned_packages(mini_release_env, tmp_path, defect):
    _, run = mini_release_env
    output = tmp_path / "20261213_mock_mock_v1"
    output.mkdir()
    outside = tmp_path / "keep"
    outside.mkdir()
    (outside / "notes").write_text("unchanged")
    if defect == "scores-link":
        output.rmdir()
        output.symlink_to(outside, target_is_directory=True)
    elif defect == "trajectories-link":
        sibling_trajectories_dir(output).symlink_to(outside, target_is_directory=True)
    elif defect == "trials":
        output = run / "trials" / output.name
    else:
        _pack(run, out_dir=output)
        if defect == "inside-link":
            identity = _identity_path(output)
            identity.rename(outside / "identity")
            identity.symlink_to(outside / "identity")
        elif defect == "unrelated":
            (output / "notes").write_text("unchanged")
        elif defect == "input-link":
            path = run / "run.json"
            path.symlink_to(path.rename(output / "audit.json"))
        elif defect == "extra-trial":
            extra = sibling_trajectories_dir(output) / "trials" / "notes"
            extra.mkdir()
            _write_json(extra / "run.json", {"session_dir": "notes"})
        else:
            path = run / "run.json"
            _write_json(path, {**json.loads(path.read_text()), "run_id": "different"})

    original = _package_files(output)
    with pytest.raises(LeaderboardPackError):
        _pack(run, out_dir=output)
    assert _package_files(output) == original
    assert (outside / "notes").read_text() == "unchanged"
    if defect == "inside-link":
        assert identity.is_symlink()


@pytest.mark.parametrize("mode", [0, 0o555])
def test_repack_requires_access_to_the_whole_tree(mini_release_env, package, mode):
    _, run = mini_release_env
    trial = next((sibling_trajectories_dir(package) / "trials").iterdir())
    original = _package_files(package)
    trial.chmod(mode)
    try:
        with pytest.raises(LeaderboardPackError, match="restricted directory"):
            _pack(run, out_dir=package)
    finally:
        trial.chmod(0o700)
    assert _package_files(package) == original


@pytest.mark.parametrize("restore_error", [False, True])
def test_failed_second_rename_restores_the_pair_or_keeps_a_backup(
    mini_release_env, package, monkeypatch, restore_error
):
    _, run = mini_release_env
    original = _package_files(package)
    trajectories = sibling_trajectories_dir(package)
    rename = Path.rename
    failed = False

    def fail_install(path, dest):
        nonlocal failed
        if dest == trajectories and (not failed or restore_error):
            failed = True
            raise OSError("rename failed")
        return rename(path, dest)

    monkeypatch.setattr(Path, "rename", fail_install)
    with pytest.raises(LeaderboardPackError, match="failed") as error:
        _pack(run, out_dir=package)
    assert failed
    backups = list(run.glob(".nika-previous-*"))
    if restore_error:
        (backup,) = backups
        assert str(backup) in str(error.value)
        rename(backup / trajectories.name, trajectories)
    else:
        assert not backups
    assert _package_files(package) == original
    assert not list(run.glob(".nika-pack-*"))


def test_pack_rejects_missing_metadata(mini_release_env) -> None:
    _release, result_dir = mini_release_env
    with pytest.raises(LeaderboardPackError, match="metadata is required"):
        pack_leaderboard_submission(result_dir)


def test_pack_and_validate_full_metadata(mini_release_env) -> None:
    _release, result_dir = mini_release_env
    meta = deepcopy(_FULL_METADATA)
    meta["info"].update(
        name="Meta Agent", org="NIKA Lab", site="https://example.com/agent"
    )
    meta["agent"].update(
        framework="langgraph",
        tools=["kathara_base_mcp_server", "task_mcp_server"],
        optimization_methods=["reflection"],
        tags=["research"],
    )
    package = _pack(result_dir, metadata=meta)
    assert package.name.endswith("_react_mock_v1")
    assert slugify_name("SWE-agent + Claude 3.5") == "swe_agent_claude_3_5"
    assert (package / README_FILENAME).is_file()
    assert (package / RESULTS_DIRNAME / METRICS_FILENAME).is_file()
    packed = yaml.safe_load((package / METADATA_FILENAME).read_text())
    assert packed["info"]["name"] == "Meta Agent"
    assert packed["agent"] == {**meta["agent"], "attempts": 1}

    report = validate_leaderboard_submission(package)
    assert report.ok, report.errors

    identity = yaml.safe_load(_identity_path(package).read_text(encoding="utf-8"))
    assert "schema_version" not in identity
    assert identity["benchmark"]["version"] == "lb-mini"

    trial_results = sorted((package / RESULTS_DIRNAME / "trials").glob("*/result.json"))
    assert trial_results
    for path in trial_results:
        trial = json.loads(path.read_text(encoding="utf-8"))
        assert trial["gt_fault_types"] == ["link_down"]
        assert trial["predicted_fault_types"] == ["link_down"]

    confusion = json.loads(
        (package / RESULTS_DIRNAME / RCA_CONFUSION_FILENAME).read_text()
    )
    assert confusion["labeling"] == "multi_label_edges"
    assert confusion["n_missing_prediction"] == 0
    assert confusion["pairs"] == [
        {"gt": "link_down", "predicted": "link_down", "count": len(trial_results)}
    ]


def test_pack_records_missing_and_mismatched_rca_labels(
    tmp_path: Path, mini_release: BenchmarkRelease
) -> None:
    result_dir = tmp_path / "results" / "rca-labels"
    _write_run_config(result_dir, mini_release, "rca-labels")
    first, second = expand_trials(mini_release.cases, mini_release.n_trials)
    _write_trial_artifacts(
        trial_dir(result_dir, first.case_key, first.trial_index),
        outcome="success",
        rca_f1=0.0,
        predicted_fault_types=["host_missing_ip"],
    )
    _write_trial_artifacts(
        trial_dir(result_dir, second.case_key, second.trial_index),
        outcome="agent_failed",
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
        (package / RESULTS_DIRNAME / RCA_CONFUSION_FILENAME).read_text()
    )
    assert confusion["n_missing_prediction"] == 1
    assert confusion["missing_prediction_trial_ids"] == [second.trial_id]
    assert confusion["pairs"] == [
        {"gt": "link_down", "predicted": "host_missing_ip", "count": 1}
    ]


@pytest.mark.parametrize(
    ("outcome", "status"),
    [("success", "grading_error"), ("agent_failed", "infra_error")],
)
def test_validate_rejects_invalid_scores(mini_release_env, outcome, status):
    _, result_dir = mini_release_env
    session = next((result_dir / "trials").iterdir())
    # An answer left on disk cannot turn an explicit error into a valid score.
    _write_trial_artifacts(
        session,
        outcome=outcome,
        score_status=status,
    )
    package = _pack(result_dir)
    report = validate_leaderboard_submission(package)
    assert not report.ok
    assert any(status in e for e in report.errors)


def test_validation_rejects_invalid_identity(package) -> None:
    identity_path = _identity_path(package)
    data = yaml.safe_load(identity_path.read_text(encoding="utf-8"))
    data["schema_version"] = "1"
    identity_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    report = validate_leaderboard_submission(package)
    assert not report.ok
    assert any("identity.yaml" in e for e in report.errors)

    trajectories = sibling_trajectories_dir(package)
    for invalid in ("private-value: [", "x: !!bool private-value"):
        identity_path.write_text(invalid, encoding="utf-8")
        report = validate_leaderboard_submission(package)
        assert [i.code for i in report.issues] == ["ERROR_IDENTITY_INVALID"]
        assert "private-value" not in str(report.errors)
    paired = validate_trajectory_package(trajectories, scores_dir=package)
    assert "ERROR_PACKAGE_PAIR_MISMATCH" in {i.code for i in paired.issues}
    (trajectories / IDENTITY_FILENAME).write_bytes(b"\xff")
    report = validate_trajectory_package(trajectories)
    assert [i.code for i in report.issues] == ["ERROR_IDENTITY_INVALID"]


def test_pack_redacts_private_keys_without_splitting_unicode_records(mini_release_env):
    _, result_dir = mini_release_env
    session = next((result_dir / "trials").iterdir())
    key = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg+/kq=\n-----END PRIVATE KEY-----"
    cut = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA"
    records = [
        {"event": "tool_end", "output": f"RSA key ok\n{key}\ndone"},
        {"event": "tool_end", "output": cut},
        {"event": "user", "output": "a\x85b\u2028c\u2029d\x1ce"},
        {"event": "tool_end", "output": "ok"},
    ]
    original = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    (session / "messages.jsonl").write_text(original)
    package = _pack(result_dir)
    packed = (
        sibling_trajectories_dir(package) / "trials" / session.name / "messages.jsonl"
    )
    assert _read_jsonl(packed) == [
        {"event": "tool_end", "output": "RSA key ok\n<REDACTED_PRIVATE_KEY>\ndone"},
        {"event": "tool_end", "output": "<REDACTED_PRIVATE_KEY>"},
        *records[2:],
    ]
    assert "PRIVATE KEY-----" not in packed.read_text()
    assert packed.read_text().endswith("\n")
    assert validate_leaderboard_submission(package).ok
    assert (session / "messages.jsonl").read_text() == original


def test_submit_preserves_jsonl_and_scans_decoded_records(mini_release_env) -> None:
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
        expected = deepcopy(records)
        expected[0]["output"]["path"] = "<REDACTED_PATH>"
        assert _read_jsonl(packed) == expected
        assert (session / name).read_text() == original


def test_pack_redacts_only_host_local_paths(mini_release_env):
    cases = [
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
    ]
    _, result_dir = mini_release_env
    session = next((result_dir / "trials").iterdir())
    # One record per input checks the original JSON escapes and ordering.
    with (session / "messages.jsonl").open("w") as messages:
        for text, _ in cases:
            messages.write(json.dumps({"role": "tool", "content": text}) + "\n")
    package = _pack(result_dir)
    trajectories = sibling_trajectories_dir(package)
    packed = trajectories / "trials" / session.name / "messages.jsonl"
    assert [row["content"] for row in _read_jsonl(packed)] == [
        expected for _, expected in cases
    ]
    report = validate_trajectory_package(trajectories, scores_dir=package)
    assert report.ok, report.errors


def test_pack_redacts_roots_recorded_by_another_host(mini_release_env) -> None:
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
    _append_event(session / "messages.jsonl", {"role": "assistant", "cwd": workspace})
    (session / "nika.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    packed = sibling_trajectories_dir(_pack(result_dir)) / "trials" / session.name
    lines = _read_jsonl(packed / "nika.jsonl")
    assert lines == [
        {"event": "write", "path": "<REDACTED_PATH>"},
        {"kubeconfig_path": "<REDACTED_PATH>"},
        # Paths outside the recorded roots stay as evidence.
        {"content": "cat /workspace/shared/notes.txt /etc/frr/frr.conf"},
        {"env": {"PYTHONPATH": "/opt/lib:<REDACTED_PATH>"}},
    ]
    assert _read_jsonl(packed / "messages.jsonl")[-1] == {
        "role": "assistant",
        "cwd": "<REDACTED_PATH>",
    }
    packed_run = json.loads((packed / "run.json").read_text())
    assert packed_run["runtime_workdir"] == "<REDACTED_PATH>"
    assert packed_run["scenario_params"]["runtime_workdir"] == "<REDACTED_PATH>"
    assert "/workspace/other-host" not in (packed / "run.json").read_text()


@pytest.mark.parametrize(
    "name, content, reason",
    [
        (
            "messages.jsonl",
            '{"event":"ok"}\n{"content":"broken"quote"}\n',
            "messages.jsonl:2: invalid JSONL",
        ),
        (
            "nika.jsonl",
            '{"event":"ok"}\n{"content":"broken"quote"}\n',
            "nika.jsonl:2: invalid JSONL",
        ),
        ("messages.jsonl", "", "no agent trajectory"),
        ("messages.jsonl", "{}\n", "no agent trajectory"),
        ("messages.jsonl", '{"event":"phase_start"}\n', "no agent trajectory"),
    ],
    ids=["broken-message", "broken-log", "empty", "empty-object", "phase-only"],
)
def test_pack_and_validate_reject_invalid_traces(
    mini_release_env, package, name, content, reason
):
    _, run = mini_release_env
    trajectories = sibling_trajectories_dir(package)
    trial = next((run / "trials").iterdir())
    original = _package_files(package)
    (trial / name).write_text(content)
    with pytest.raises(LeaderboardPackError, match=reason):
        _pack(run, out_dir=package)
    assert _package_files(package) == original
    (trajectories / "trials" / trial.name / name).write_text(content)
    empty = reason == "no agent trajectory"
    report = validate_trajectory_package(
        trajectories, scores_dir=None if empty else package
    )
    assert not report.ok and any(reason in error for error in report.errors)
    if empty:
        assert "ERROR_EMPTY_TRACE" in {issue.code for issue in report.issues}


def test_trajectory_validation_distinguishes_masked_and_exposed_keys(package):
    masked = [
        "/tmp/ws/.codex\nOPENAI_API_KEY=***\n",
        "OPENAI_API_KEY=*** next",
        "api_key=<REDACTED>",
        "export OPENAI_API_KEY=$OPENAI_API_KEY",
        'ANTHROPIC_API_KEY: "${ANTHROPIC_API_KEY}"',
    ]
    exposed = [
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
    ]
    trajectories = sibling_trajectories_dir(package)
    trial = next((trajectories / "trials").iterdir())
    messages = trial / "messages.jsonl"

    def output(content):
        return json.dumps({"role": "tool", "output": [content]}) + "\n"

    with messages.open("a") as stream:
        stream.writelines(map(output, masked))
    report = validate_trajectory_package(trajectories, scores_dir=package)
    assert report.ok, report.errors

    messages.write_text("".join(output(content) for content, _ in exposed))
    report = validate_trajectory_package(trajectories, scores_dir=package)
    assert not report.ok
    findings = [
        item
        for issue in report.issues
        if issue.code == "ERROR_SECRET_FOUND"
        for item in issue.items
    ]
    for number, (_, reason) in enumerate(exposed, 1):
        assert any(
            f"messages.jsonl:{number}:" in item and reason in item for item in findings
        ), (number, reason)


def test_submit_preserves_the_input_template(mini_release_env, tmp_path, package):
    from functools import partial

    from nika.workflows.leaderboard.submit import (
        LeaderboardSubmitError,
        submit_leaderboard_package,
    )

    _, run = mini_release_env
    staging = write_submission_templates(tmp_path / "20261213_mock_mock_v1")
    metadata = staging / METADATA_FILENAME
    original = yaml.safe_dump(_FULL_METADATA)
    metadata.write_text(original)
    submit = partial(
        submit_leaderboard_package, run, submission_dir=staging, out_dir=package
    )
    with pytest.raises(LeaderboardSubmitError, match="overlaps an input"):
        submit(out_dir=staging, dry_run=True)
    assert metadata.read_text() == original
    before = _package_files(package)
    with pytest.raises(LeaderboardSubmitError, match="nothing to submit"):
        submit(skip_github=True, skip_trajectories=True)
    readme = staging / "README.md"
    readme.write_bytes(b"\xff")
    with pytest.raises(LeaderboardSubmitError, match="utf-8"):
        submit(dry_run=True)
    readme.unlink()
    readme.symlink_to(package / "README.md")
    with pytest.raises(LeaderboardSubmitError, match="overlaps an input"):
        submit(dry_run=True)
    assert _package_files(package) == before


def test_submission_template_and_private_contact(mini_release_env, tmp_path):
    _, run = mini_release_env
    staging = write_submission_templates(tmp_path / "submission")
    template = staging / METADATA_FILENAME
    readme = staging / README_FILENAME
    assert readme.is_file()
    with pytest.raises(MetaInputError):
        load_metadata_file(template)
    data = yaml.safe_load(template.read_text())
    data["info"].update(
        name="YAML Agent",
        authors="Lab Authors",
        org="Lab",
        site="https://example.com/agent",
        github="example-lab",
    )
    data["agent"].update(
        model="gpt-4.1",
        framework="autogen",
        tools=["pingmesh_mcp_server"],
        tags=["yaml"],
        extra={"note": "from-dir"},
    )

    def pack(email, readme_text="# YAML Agent\n\nFrom staging dir.\n"):
        data["info"]["email"] = email
        template.write_text(yaml.safe_dump(data))
        readme.write_text(readme_text)
        return pack_leaderboard_submission(run, submission_dir=staging)

    for email in (None, "not-an-address"):
        with pytest.raises((LeaderboardPackError, MetaInputError)):
            pack(email)
    with pytest.raises(LeaderboardPackError, match="contact email appears"):
        pack("lab@example.com", readme_text="Contact: lab@example.com\n")

    # Only the maintainer key can read the address; no file shows it.
    package = pack("lab@example.com")
    metadata = load_metadata_file(template)
    assert isinstance(metadata, SubmissionMetadata)
    assert metadata.agent.model == "gpt-4.1" and metadata.agent.framework == "autogen"
    assert metadata.agent.extra["note"] == "from-dir"
    assert metadata.info.email == "lab@example.com"
    for root in (package.scores_dir, package.trajectories_dir):
        packed = load_metadata_file(root / METADATA_FILENAME)
        assert packed.info.name == "YAML Agent"
        assert packed.info.github == "example-lab"
        assert packed.agent == metadata.agent
        assert "From staging dir" in (root / README_FILENAME).read_text()
    assert all(
        b"lab@example.com" not in content
        for content in _package_files(package.scores_dir).values()
    )
    report = validate_trajectory_package(
        package.trajectories_dir, scores_dir=package.scores_dir
    )
    assert report.ok, report.errors
    assert validate_leaderboard_submission(package.scores_dir).ok
    contact = package.scores_dir / CONTACT_FILENAME
    other_key = pyrage.x25519.Identity.generate().to_public()
    contact.write_bytes(pyrage.encrypt(b"x@example.com", [other_key], armored=True))
    assert "maintainer key" in str(contact_error(package.scores_dir))
    contact.unlink()
    missing = validate_leaderboard_submission(package.scores_dir)
    assert "ERROR_METADATA_INVALID" in {i.code for i in missing.issues}

    # A timestamp supplied by the submitter cannot waive the contact check.
    identity_path = _identity_path(package.scores_dir)
    identity = yaml.safe_load(identity_path.read_text(encoding="utf-8"))
    identity["created_at"] = "2026-11-01T00:00:00+00:00"
    identity_path.write_text(yaml.safe_dump(identity), encoding="utf-8")
    backdated = validate_leaderboard_submission(package.scores_dir)
    assert "ERROR_METADATA_INVALID" in {issue.code for issue in backdated.issues}

    traj_meta_path = package.trajectories_dir / METADATA_FILENAME
    traj_meta = yaml.safe_load(traj_meta_path.read_text(encoding="utf-8"))
    traj_meta["info"]["email"] = "lab@example.com"
    traj_meta_path.write_text(yaml.safe_dump(traj_meta), encoding="utf-8")
    leaked = validate_trajectory_package(package.trajectories_dir)
    assert "ERROR_METADATA_INVALID" in {i.code for i in leaked.issues}


@pytest.mark.parametrize(
    "override, reason",
    [
        ({"agent": None}, "invalid metadata"),
        ({"agent": {"tools": "not-a-list"}}, "invalid metadata"),
        ({"info": {"org": "sk-abcdefghijklmnopqrstuvwxyz0123456789"}}, "secret"),
        ({"info": {"org": "/home/wang/secret-lab"}}, "absolute path"),
    ],
    ids=["missing-agent", "bad-tools", "secret", "host-path"],
)
def test_invalid_public_metadata(package, override, reason):
    path = package / METADATA_FILENAME
    data = yaml.safe_load(path.read_text())
    for field, value in override.items():
        data[field] = None if value is None else data[field] | value
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    report = validate_leaderboard_submission(package)
    assert not report.ok
    assert any(reason in error.lower() for error in report.errors)


def test_case_count_mismatch_fails(package):
    identity_path = _identity_path(package)
    data = yaml.safe_load(identity_path.read_text())
    data["benchmark"]["case_count"] = 999
    identity_path.write_text(yaml.safe_dump(data, sort_keys=False))
    report = validate_leaderboard_submission(package)
    assert not report.ok and any("case_count" in e for e in report.errors)


@pytest.mark.parametrize("duplicate", [False, True], ids=["missing", "duplicate"])
def test_validation_checks_expected_trials(package, duplicate):
    first, second = sorted((package / RESULTS_DIRNAME / "trials").iterdir())
    if duplicate:
        shutil.rmtree(second)
        shutil.copytree(first, second)
    else:
        shutil.rmtree(first)
    report = validate_leaderboard_submission(package)
    assert not report.ok
    if duplicate:
        assert any(
            "duplicate trial_id" in e
            or "trial directory name" in e
            or "ERROR_TRIALS_MISSING" in e
            for e in report.errors
        )
    else:
        # Missing one repeat of a known task is not release drift.
        codes = {issue.code for issue in report.issues}
        assert "ERROR_TRIALS_MISSING" in codes and "ERROR_RELEASE_DRIFT" not in codes


def test_missing_readme_fails_validate(package):
    (package / README_FILENAME).unlink()
    report = validate_leaderboard_submission(package)
    assert not report.ok and any("README.md" in e for e in report.errors)


def test_pack_rejects_non_official_run(mini_release_env) -> None:
    _release, result_dir = mini_release_env
    run_path = result_dir / "run.json"
    data = json.loads(run_path.read_text(encoding="utf-8"))
    data["official"] = False
    run_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(LeaderboardPackError, match="official"):
        _pack(result_dir)


@pytest.mark.parametrize(
    ("invalid", "reason"),
    [
        (99, "run-record schema version 99"),
        (True, "run-record schema version must be"),
    ],
)
def test_schema_version_and_provenance(mini_release_env, invalid, reason) -> None:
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
        identity["run"]["schema_version"] = invalid
        identity_path.write_text(yaml.safe_dump(identity), encoding="utf-8")
    for report in (
        validate_leaderboard_submission(package),
        validate_trajectory_package(trajectories),
    ):
        assert not report.ok
        assert any(reason in e for e in report.errors)

    _write_json(run_path, {**data, "schema_version": invalid})
    with pytest.raises(LeaderboardPackError, match=reason):
        _pack(result_dir)


def test_pack_rejects_incomplete_trials(mini_release_env) -> None:
    _release, result_dir = mini_release_env
    trial = next((result_dir / "trials").iterdir())
    (trial / "eval_metrics.json").unlink()
    with pytest.raises(LeaderboardPackError, match="Incomplete|missing"):
        _pack(result_dir)


def test_pack_rejects_traces_edited_after_the_trial(mini_release_env):
    _release, result_dir = mini_release_env
    trials = sorted((result_dir / "trials").iterdir())
    for trial in trials:
        seal_traces(trial)
    # Appending to nika.jsonl, as regrading does, keeps the seal valid.
    _append_event(trials[0] / "nika.jsonl", {"event": "eval_metrics"})
    _pack(result_dir)
    # The transcript must not change at all, and a sealed run keeps every seal.
    _append_event(trials[0] / "messages.jsonl", {})
    run_json = trials[1] / "run.json"
    run_meta = json.loads(run_json.read_text())
    del run_meta["trace_seal"]
    run_json.write_text(json.dumps(run_meta))
    with pytest.raises(LeaderboardPackError, match="ERROR_TRACE_EDITED") as err:
        _pack(result_dir)
    assert f"{trials[0].name}/messages.jsonl" in str(err.value)
    assert f"{trials[1].name}/run.json trace_seal" in str(err.value)


def _web_search(query):
    return {
        "phase": "diagnosis",
        "event": "tool_start",
        "tool": {"name": "WebSearch"},
        "input": {"query": query},
    }


@pytest.mark.parametrize(
    "defect", ["paired_metrics", "regrade", "tool_policy", "warning"]
)
def test_validation_audits_paired_trajectory_evidence(package, defect):
    trajectories = sibling_trajectories_dir(package)
    trial = next((trajectories / "trials").iterdir())
    if defect == "paired_metrics":
        path = trial / "eval_metrics.json"
        metrics = json.loads(path.read_text())
        metrics["rca_f1"] = 0
        _write_json(path, metrics)
    elif defect == "warning":
        _append_event(
            trial / "messages.jsonl",
            {
                "phase": "diagnosis",
                "event": "llm_end",
                "text": "Consider fault injection.",
            },
        )
    elif defect == "regrade":
        _write_json(trial / "submission.json", {"is_anomaly": False, "root_causes": []})
    else:
        _append_event(trial / "messages.jsonl", _web_search("network fault"))
    raw = (package / "results/metrics.json").read_bytes()
    report = validate_leaderboard_submission(package)
    if defect == "paired_metrics":
        assert not report.ok
        assert any(
            "metrics differ from paired trajectories" in error
            for error in report.errors
        )
    else:
        from nika.workflows.leaderboard.submit import _submit_packed_package

        assert report.ok and report.audit and report.audit["trials"]
        _submit_packed_package(package, dry_run=True)
        saved = json.loads((package / "audit.json").read_text())
        assert saved["kb_revision"] == report.audit["kb_revision"]
        assert (package / "results/metrics.json").read_bytes() == raw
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
    package, tmp_path, package_kind, relative
):
    paired = sibling_trajectories_dir(package)
    root = package if package_kind == "scores" else paired
    path = root / relative
    outside = tmp_path / "outside-package"
    path.rename(outside)
    if outside.is_file():
        outside.write_text("info: [OUTSIDE_PACKAGE_SENTINEL\n")
    path.symlink_to(outside, target_is_directory=outside.is_dir())

    report = validate_leaderboard_submission(package)

    assert not report.ok
    assert any("ERROR_PACKAGE_INCOMPLETE" in error for error in report.errors)
    assert any("symbolic links are not allowed" in error for error in report.errors)
    assert "OUTSIDE_PACKAGE_SENTINEL" not in "\n".join(report.errors)
    assert report.audit is None


def test_ci_rejects_symbolic_links_before_reading_identity_or_fetching(
    package, tmp_path, monkeypatch
):
    from nika.audit import ci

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
    package, tmp_path, monkeypatch
):
    from nika.audit import ci

    paired = sibling_trajectories_dir(package)
    trial = next((paired / "trials").iterdir())
    path = trial / "messages.jsonl"
    _append_event(path, _web_search("network"))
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

    def audit():
        return ci.audit_package(
            package, out, REPO_ROOT, trajectories_repo="test/trajectories"
        )

    assert audit()
    assert "reviewable=true" in output.read_text()
    assert "revision=" + "a" * 40 in output.read_text()
    replay = json.loads((out / "audit.json").read_text())
    assert replay["verdict"] == "block" and replay["auditor_commit"]
    assert replay["scores"]["rca_f1_audited"] == 0.5
    saved = json.loads((package / "audit.json").read_text())
    # An audit from an older rule set passes while it hides no CI finding.
    _write_json(package / "audit.json", {**saved, "kb_revision": "older"})
    assert audit()
    saved["scores"]["rca_f1_audited"] = 1.0
    _write_json(package / "audit.json", saved)
    assert not audit()
    assert "ERROR_TRAJECTORY_AUDIT" in (out / "validation.json").read_text()
    assert all(not path.exists() for path in downloads)
    assert path.read_bytes() == original


@pytest.mark.parametrize("errors", [0, 1])
def test_review_workflow_preserves_kb_and_reports_failures(
    mini_release_env, tmp_path, monkeypatch, errors
):
    from nika.audit import review_run as review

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
    package, tmp_path, monkeypatch, opt_in
):
    from nika.audit import ci

    revision = "a" * 40
    source = {"repo": "test/trajectories", "revision": revision, "path": package.name}
    trajectories = sibling_trajectories_dir(package)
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
        package,
        out,
        REPO_ROOT,
        trajectories_repo=source["repo"],
        revision=revision,
        review=True,
    )
    assert (out / "review/summary.json").is_file()
    assert publications == (
        [(package, source, out / "review", trajectories)] if opt_in == "true" else []
    )


def test_ci_publication_deduplicates_issues_and_preserves_git_history(
    tmp_path, monkeypatch
):
    import os
    import subprocess
    import sys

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
    package, tmp_path, monkeypatch
):
    from nika.audit import ci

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


def test_missing_trajectories_reports_audit_not_run(package):
    shutil.rmtree(sibling_trajectories_dir(package))
    report = validate_leaderboard_submission(package)
    assert report.ok and report.audit is None
    codes = [issue.code for issue in report.issues]
    assert "WARNING_TRAJECTORY_AUDIT_NOT_RUN" in codes
    assert "WARNING_TRAJECTORY_AUDIT" not in codes
    serialized = report.to_dict(package=str(package))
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


@pytest.mark.parametrize("field", ["mean_rca_f1", "rca_f1"], ids=["aggregate", "trial"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), None])
def test_validation_rejects_nonfinite_or_truncated_scores(package, field, value):
    results = package / RESULTS_DIRNAME
    aggregate = field == "mean_rca_f1"
    path = (
        results / METRICS_FILENAME
        if aggregate
        else next((results / "trials").glob("*/result.json"))
    )
    data = json.loads(path.read_text())
    scores = data if aggregate else data["metrics"]
    scores[field] = value
    path.write_text("{" if value is None else json.dumps(data))
    report = validate_leaderboard_submission(package)
    assert not report.ok
    assert "ERROR_RESULTS_INVALID" in [issue.code for issue in report.issues]


def test_engine_release_uses_listed_ids_for_pack_validation_and_preflight(
    mini_release_env, monkeypatch
):
    from contextlib import nullcontext
    from hashlib import sha256
    from unittest.mock import Mock

    from nika.benchmark_engine.engine import BenchmarkEngine
    from nika.benchmark_engine.protocol import EngineDescription, TaskInfo, TaskList
    from nika.release.catalog import ReleaseError
    from nika.workflows.benchmark.run_settings import preflight_release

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
    client.score.side_effect = BenchmarkEngine().score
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
        "nika.workflows.benchmark.engine_lifecycle.release_engine_client",
        lambda *a, **kw: nullcontext((client, "test")),
    )
    for slot in (run / "trials").iterdir():
        slot.rename(slot.with_name(f"archived_task__{slot.name.split('__')[-1]}"))
    assert preflight_release(release, check_images=False) == 1
    package = _pack(run, release_source="local")
    assert validate_leaderboard_submission(package, release_source="local").ok
    assert validate_trajectory_package(
        sibling_trajectories_dir(package), release_source="local"
    ).ok
    assert client.list_tasks.call_count >= 4
    result_path = next((package / RESULTS_DIRNAME / "trials").glob("*/result.json"))
    result = json.loads(result_path.read_text())
    assert result["problem"] == "archived_fault"
    result["problem"] = "other_fault"
    _write_json(result_path, result)
    report = validate_leaderboard_submission(package, release_source="local")
    assert any(
        "problem" in error and "archived_fault" in error for error in report.errors
    )

    client.list_tasks.side_effect = RuntimeError("archived engine unavailable")
    with pytest.raises(ReleaseError, match="archived engine unavailable"):
        preflight_release(release, check_images=False)
    release.cases_path.write_bytes(b"changed")
    with pytest.raises(ReleaseError, match="sha256"):
        preflight_release(release, check_images=False)


def test_pack_rejects_replaced_trial_before_either_rename(
    mini_release_env, package, monkeypatch
):
    from nika.workflows.leaderboard import pack

    _, run = mini_release_env

    before = _package_files(package)
    copy = pack._copy_trajectory_trial_files

    def replace(**kwargs):
        path = run / "trials" / kwargs["trial_id"] / "run.json"
        path.write_text(
            json.dumps(
                dict(json.loads(path.read_text()), agent_session_id="replacement")
            )
        )
        copy(**kwargs)

    monkeypatch.setattr(pack, "_copy_trajectory_trial_files", replace)
    with pytest.raises(pack.LeaderboardPackError, match="changed during packaging"):
        _pack(run)
    assert _package_files(package) == before


def test_a_url_does_not_hide_a_host_path():
    from nika.workflows.leaderboard.secrets import scan_value_for_issues

    url = "https://example.com/home/alice/page"
    assert not scan_value_for_issues(url, label="notes")
    for text in (f"{url}\n/home/alice/nika", f"{url} and /home/alice/nika"):
        assert scan_value_for_issues(text, label="notes")
