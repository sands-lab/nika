"""Leaderboard checks against the official ``v<version>`` reference."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import replace

import pytest
import yaml
from typer.testing import CliRunner

from nika.cli.main import app
from nika.config import REPO_ROOT
from nika.workflows.benchmark import official_release
from nika.workflows.benchmark.official_release import (
    OfficialReleaseUnavailable,
    resolve_release_commit,
)
from nika.workflows.benchmark.trials import task_id_for_row
from nika.workflows.leaderboard.issues import ISSUE_SPECS
from nika.workflows.leaderboard.pack import LeaderboardPackError
from nika.workflows.leaderboard.validate import validate_leaderboard_submission
from nika.workflows.leaderboard.validate_trajectories import validate_trajectory_package
from tests.leaderboard.test_pack_validate import _pack, mini_release_env  # noqa: F401
from tests.support.official_release import FakeOfficialRepo

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("setting", ["engine", "evaluation"])
def test_pinned_engine_and_policy_changes_are_release_drift(
    mini_release_env,  # noqa: F811
    setting,
) -> None:
    release, _result_dir = mini_release_env
    changed = replace(
        release, manifest={**release.manifest, setting: {"changed": True}}
    )
    drift = official_release.release_drift(release, changed)
    assert drift.changed_settings == [setting]
    assert drift.drifted


def _error_codes(report) -> list[str]:
    return [issue.code for issue in report.issues if issue.severity == "error"]


def _publish_edited(
    fake: FakeOfficialRepo, release, edit, *, tag: bool = True
) -> tuple[str, str]:
    """Publish a copy of ``release`` with ``edit`` applied to its only case.

    Returns ``(commit, official task id)``.
    """
    files = {path.name: path.read_bytes() for path in release.root.glob("*.yaml")}
    cases_name = release.cases_path.name
    payload = yaml.safe_load(files[cases_name])
    edit(payload["cases"][0])
    files[cases_name] = yaml.safe_dump(payload, sort_keys=False).encode()
    commit = fake.publish(release.version, files)
    if tag:
        fake.tag(release.version, commit)
    edited = official_release.load_release_at(
        release.version, commit, split=release.split
    )
    return commit, task_id_for_row(edited.cases[0])


def _move_inject(case: dict) -> None:
    case["inject"]["host_name"] = "client_1"


def _add_root_cause(case: dict) -> None:
    case["root_causes"] = [
        {"resource": {"kind": "node", "node": "client_0"}, "fault_type": "link_down"}
    ]


def test_matching_release_validates_against_the_tag(
    mini_release_env,  # noqa: F811
    official_releases: FakeOfficialRepo,
) -> None:
    release, result_dir = mini_release_env
    package = _pack(result_dir)

    report = validate_leaderboard_submission(package)

    assert report.ok, report.errors
    assert report.reference is not None
    assert report.reference.source == "official"
    assert report.reference.tag == f"v{release.version}"
    assert report.reference.commit == official_releases.resolve(release.version)


def test_drifted_release_reports_one_drift_error(
    mini_release_env,  # noqa: F811
    official_releases: FakeOfficialRepo,
) -> None:
    release, result_dir = mini_release_env
    package = _pack(result_dir)
    commit, official_task = _publish_edited(official_releases, release, _move_inject)

    report = validate_leaderboard_submission(package)

    assert _error_codes(report) == ["ERROR_RELEASE_DRIFT"]
    drift = report.issues[0]
    assert drift.items == [official_task]
    assert any(commit in detail for detail in drift.details)
    assert f"git worktree add <release-checkout> {commit}" in (drift.fix or "")

    with pytest.raises(LeaderboardPackError, match="ERROR_RELEASE_DRIFT"):
        _pack(result_dir)


def test_ground_truth_change_at_run_commit_is_drift(
    mini_release_env,  # noqa: F811
    official_releases: FakeOfficialRepo,
) -> None:
    """A changed root cause keeps the trial ids; the run's commit reveals it."""
    release, result_dir = mini_release_env
    run_commit = official_releases.resolve(release.version)
    run_path = result_dir / "run.json"
    run_cfg = json.loads(run_path.read_text(encoding="utf-8"))
    run_cfg["nika_git_commit"] = run_commit
    run_path.write_text(json.dumps(run_cfg), encoding="utf-8")
    package = _pack(result_dir)
    _commit, official_task = _publish_edited(
        official_releases, release, _add_root_cause
    )
    assert official_task == task_id_for_row(release.cases[0])

    report = validate_leaderboard_submission(package)

    assert _error_codes(report) == ["ERROR_RELEASE_DRIFT"]
    assert report.issues[0].items == [official_task]


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("engine", {"tag": "different-engine", "api": {"version": 1}}),
        ("evaluation", {"max_trial_sec": 30}),
        ("images", {"required": ["different/image:tag"]}),
    ],
)
def test_run_commit_with_different_release_settings_is_rejected(
    mini_release_env,  # noqa: F811
    official_releases: FakeOfficialRepo,
    setting,
    value,
) -> None:
    release, result_dir = mini_release_env
    package = _pack(result_dir)
    files = {p.name: p.read_bytes() for p in release.root.glob("*.yaml")}
    manifest = yaml.safe_load(files["RELEASE.yaml"])
    manifest[setting] = value
    files["RELEASE.yaml"] = yaml.safe_dump(manifest).encode()
    commit = official_releases.publish(release.version, files)
    identity_path = package / "results/identity.yaml"
    identity = yaml.safe_load(identity_path.read_text())
    identity["run"]["nika_git_commit"] = commit
    identity_path.write_text(yaml.safe_dump(identity))
    paired = package.parent / f"{package.name}_trajectories"
    paired_identity_path = paired / "identity.yaml"
    paired_identity = yaml.safe_load(paired_identity_path.read_text())
    paired_identity["run"]["nika_git_commit"] = commit
    paired_identity_path.write_text(yaml.safe_dump(paired_identity))

    report = validate_leaderboard_submission(package)

    assert _error_codes(report) == ["ERROR_BENCHMARK_MISMATCH"]
    assert setting in " ".join(report.issues[0].items)
    assert _error_codes(validate_trajectory_package(paired)) == [
        "ERROR_BENCHMARK_MISMATCH"
    ]
    run_path = result_dir / "run.json"
    run = json.loads(run_path.read_text())
    run["nika_git_commit"] = commit
    run_path.write_text(json.dumps(run))
    with pytest.raises(LeaderboardPackError, match="ERROR_BENCHMARK_MISMATCH"):
        _pack(result_dir)


def test_unreachable_release_fails_unless_local(
    mini_release_env,  # noqa: F811
    official_releases: FakeOfficialRepo,
) -> None:
    _release, result_dir = mini_release_env
    package = _pack(result_dir)
    official_releases.unreachable = True

    report = validate_leaderboard_submission(package)
    assert _error_codes(report) == ["ERROR_RELEASE_UNAVAILABLE"]

    local = validate_leaderboard_submission(package, release_source="local")
    assert local.ok, local.errors
    assert "WARNING_LOCAL_RELEASE" in [issue.code for issue in local.issues]
    assert local.reference is not None and local.reference.source == "local"


def test_validate_cli_reports_codes_as_json_and_markdown(
    mini_release_env,  # noqa: F811
    official_releases: FakeOfficialRepo,
) -> None:
    release, result_dir = mini_release_env
    package = _pack(result_dir)
    _publish_edited(official_releases, release, _move_inject)
    runner = CliRunner()

    result = runner.invoke(
        app, ["leaderboard", "validate", str(package), "--format", "json"]
    )
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert [error["code"] for error in payload["errors"]] == ["ERROR_RELEASE_DRIFT"]
    assert payload["errors"][0]["guide_url"].endswith("#error_release_drift")
    assert payload["release"]["tag"] == f"v{release.version}"

    result = runner.invoke(
        app, ["leaderboard", "validate", str(package), "--format", "markdown"]
    )
    assert result.exit_code == 1
    assert "**ERROR_RELEASE_DRIFT: task definitions differ" in result.stdout
    assert "<details><summary>Affected (1)</summary>" in result.stdout


def _ls_remote(stdout: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd, **kwargs):
        assert cmd[:2] == ["git", "ls-remote"]
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(official_release.subprocess, "run", fake_run)


def test_resolve_release_commit_reads_the_tagged_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tag_object, commit = "a" * 40, "b" * 40
    _ls_remote(
        f"{tag_object}\trefs/tags/v9.9.9\n{commit}\trefs/tags/v9.9.9^{{}}\n",
        monkeypatch,
    )
    # Annotated tag: the peeled ``^{}`` entry names the commit.
    assert resolve_release_commit("9.9.9") == commit

    _ls_remote("", monkeypatch)
    with pytest.raises(OfficialReleaseUnavailable, match="no tag v9.9.9"):
        resolve_release_commit("9.9.9")


@pytest.mark.parametrize(
    ("version", "commit"),
    [
        ("0.1.0", "ac4422d8a4a03be2b905e28edf72993d467e1b81"),
        ("0.2.0", "543fcae713ea58f3c3021ac6a5f74333a180cad1"),
        ("0.2.1", "4ae3542185a5558bb1a27c289db524e2ff528b1f"),
    ],
)
def test_legacy_release_reference_does_not_depend_on_a_missing_tag(
    monkeypatch, version, commit
):
    def unexpected_network(*args, **kwargs):
        pytest.fail("A legacy release uses its declared published commit")

    monkeypatch.setattr(official_release.subprocess, "run", unexpected_network)
    assert resolve_release_commit(version) == commit


def test_published_revision_patches_are_comparable() -> None:
    """Every patch within a published revision keeps identical tasks and scoring."""
    from nika.workflows.benchmark.release import load_release

    official_release.verify_revision_patches_comparable()
    for version in ("0.2.0", "0.2.1"):
        for split in ("dev", "test"):
            release = load_release(version, split=split, read_tasks=None)
            drift, _ref = official_release.official_release_drift(release)
            assert not drift.drifted, (version, split, drift)


def _setup_patch_pair(
    tmp_path,
    monkeypatch,
    official_releases: FakeOfficialRepo,
    *,
    patch_manifest_edit=None,
    patch_cases_edit=None,
):
    """Freeze comparable base 1.0.0 and patch 1.0.1 releases with distinct engines."""
    import hashlib
    from contextlib import nullcontext

    from nika.benchmark_engine.engine import BenchmarkEngine
    from nika.workflows.benchmark import release as release_mod
    from tests.leaderboard.test_pack_validate import (
        _build_release_run,
        _freeze_mini,
    )

    releases_root = tmp_path / "releases"
    monkeypatch.setattr(release_mod, "RELEASES_DIR", releases_root)
    monkeypatch.setattr(
        "nika.benchmark_engine.release_engine_client",
        lambda *a, **kw: nullcontext((BenchmarkEngine(), "test-img")),
    )

    base = _freeze_mini(tmp_path, version="1.0.0", n_trials=1)
    patch_rel = _freeze_mini(tmp_path, version="1.0.1", n_trials=1)

    for rel, tag in ((base, "engine-commit-a"), (patch_rel, "engine-commit-b")):
        manifest_path = rel.root / "RELEASE.yaml"
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        manifest["engine"] = {"tag": tag, "api": {"version": 1}}
        for meta in manifest["splits"].values():
            meta["sha256"] = hashlib.sha256(
                (rel.root / meta["cases_file"]).read_bytes()
            ).hexdigest()
        manifest_path.write_text(
            yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
        )

    if patch_cases_edit is not None:
        cases_path = patch_rel.root / "dev.yaml"
        payload = yaml.safe_load(cases_path.read_text(encoding="utf-8"))
        patch_cases_edit(payload["cases"][0])
        cases_path.write_text(
            yaml.safe_dump(payload, sort_keys=False), encoding="utf-8"
        )
        manifest_path = patch_rel.root / "RELEASE.yaml"
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        manifest["splits"]["dev"]["sha256"] = hashlib.sha256(
            cases_path.read_bytes()
        ).hexdigest()
        manifest_path.write_text(
            yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
        )

    if patch_manifest_edit is not None:
        manifest_path = patch_rel.root / "RELEASE.yaml"
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        patch_manifest_edit(manifest)
        manifest_path.write_text(
            yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
        )

    for rel in (base, patch_rel):
        files = {p.name: p.read_bytes() for p in rel.root.glob("*.yaml")}
        commit = official_releases.publish(rel.version, files)
        official_releases.tag(rel.version, commit)

    loaded_base = release_mod.load_release("1.0.0", split="dev")
    loaded_patch = release_mod.load_release("1.0.1", split="dev")
    result_dir = _build_release_run(tmp_path / "run-1.0.1", loaded_patch)
    base_result_dir = _build_release_run(tmp_path / "run-1.0.0", loaded_base)
    return loaded_base, base_result_dir, loaded_patch, result_dir


def test_patch_release_with_different_engine_validates_and_exposes_revision(
    tmp_path,
    monkeypatch,
    official_releases: FakeOfficialRepo,
) -> None:
    _base, base_run, _patch_rel, patch_run = _setup_patch_pair(
        tmp_path, monkeypatch, official_releases
    )
    patch_pkg = _pack(patch_run)
    report = validate_leaderboard_submission(patch_pkg)
    assert report.ok, report.errors
    assert report.reference is not None
    assert report.reference.version == "1.0.1"
    assert report.reference.revision == "1.0"

    identity = yaml.safe_load((patch_pkg / "results/identity.yaml").read_text())
    assert identity["benchmark"]["version"] == "1.0.1"
    assert identity["benchmark"]["revision"] == "1.0"

    # Existing packages created before benchmark.revision existed stay valid.
    base_pkg = _pack(base_run)
    base_id_path = base_pkg / "results/identity.yaml"
    base_id = yaml.safe_load(base_id_path.read_text())
    base_id["benchmark"].pop("revision", None)
    base_id_path.write_text(yaml.safe_dump(base_id, sort_keys=False))
    paired = base_pkg.parent / f"{base_pkg.name}_trajectories/identity.yaml"
    paired_id = yaml.safe_load(paired.read_text())
    paired_id["benchmark"].pop("revision", None)
    paired.write_text(yaml.safe_dump(paired_id, sort_keys=False))

    base_report = validate_leaderboard_submission(base_pkg)
    assert base_report.ok, base_report.errors


@pytest.mark.parametrize(
    ("kind", "kwargs"),
    [
        ("task_drift", {"patch_cases_edit": _add_root_cause}),
        (
            "scoring_drift",
            {
                "patch_manifest_edit": lambda m: m["scoring"].update(
                    {"id": "different-scorer"}
                )
            },
        ),
    ],
)
def test_patch_release_task_or_scoring_drift_is_rejected(
    tmp_path,
    monkeypatch,
    official_releases: FakeOfficialRepo,
    kind,
    kwargs,
) -> None:
    base, _base_run, patch_rel, patch_run = _setup_patch_pair(
        tmp_path, monkeypatch, official_releases, **kwargs
    )
    drift = official_release.patch_comparability_drift(base, patch_rel)
    assert drift.drifted, kind

    with pytest.raises(LeaderboardPackError, match="ERROR_BENCHMARK_MISMATCH"):
        _pack(patch_run)


def test_mismatched_benchmark_revision_in_identity_is_rejected(
    mini_release_env,  # noqa: F811
    official_releases: FakeOfficialRepo,
) -> None:
    _release, result_dir = mini_release_env
    package = _pack(result_dir)
    identity_path = package / "results/identity.yaml"
    identity = yaml.safe_load(identity_path.read_text())
    identity["benchmark"]["revision"] = "9.9"
    identity_path.write_text(yaml.safe_dump(identity, sort_keys=False))

    report = validate_leaderboard_submission(package)
    assert "ERROR_BENCHMARK_MISMATCH" in _error_codes(report)


def test_every_issue_code_has_a_guide_section() -> None:
    """Validation reports link each code to ``#<code>`` in the submission guide."""
    guide = (REPO_ROOT / "docs/benchmarks/leaderboard-submission.md").read_text(
        encoding="utf-8"
    )
    headings = set(re.findall(r"^### `([A-Z_]+)`$", guide, flags=re.MULTILINE))
    assert headings == set(ISSUE_SPECS)
