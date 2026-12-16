"""Release runs keep the same implementation across recovery and publication."""

import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import yaml

from nika.benchmark_engine import container, use_engine
from nika.benchmark_engine.client import EngineClient
from nika.engine_protocol import Scores, TrialHandle
from nika.release.catalog import ReleaseError, load_release
from nika.release.official import PUBLISHED_COMMITS, ReleaseDrift, ReleaseReference
from nika.release.provenance import merge_run_config
from nika.remote import engines
from nika.remote.protocol import EngineStartRequest
from nika.workflows.benchmark import release_plan
from nika.workflows.benchmark.run_settings import build_job_metadata
from nika.workflows.benchmark.trials import counted_trial_record, expand_trials
from nika.workflows.eval.session import score_trial
from nika.workflows.leaderboard import pack, validate, validate_trajectories
from tests.leaderboard.helpers import _freeze_mini_release
from tests.leaderboard.test_pack_validate import (
    _build_release_run,
    _identity_path,
    _pack,
)

pytestmark = pytest.mark.unit
COMMIT = PUBLISHED_COMMITS["0.2.0"][0]
IMAGE = "sha256:" + "a" * 64


@pytest.mark.parametrize("scenario", ["local", "remote", "replace", "missing", "live"])
def test_interrupted_grade(tmp_path, monkeypatch, capsys, scenario):
    monkeypatch.setattr("nika.config.CACHE_DIR", tmp_path / "cache")
    path = tmp_path / "trials" / "case"
    path.mkdir(parents=True)
    engine = {"image": IMAGE, "commit": COMMIT, "release": "0.2.0"}
    if scenario in {"remote", "missing"}:
        engine["remote"] = "http://lab"
    (tmp_path / "run.json").write_text(
        json.dumps({"schema_version": 1, "provenance": {"engine": engine}})
    )
    meta = {
        "session_id": "case",
        "status": "finished",
        "outcome": "success",
        "agent_session_id": "opaque",
    }
    (path / "run.json").write_text(json.dumps(meta))
    (path / "ground_truth.json").write_text("{}")
    (path / "submission.json").write_text('{"answer":"original"}')
    (path / "messages.jsonl").write_text("{}\n")
    live = EngineClient(
        "http://live",
        token="live",
        container=None if engine.get("remote") else Mock(image_id=IMAGE),
    )
    start = Mock(
        return_value=nullcontext(
            SimpleNamespace(base_url="http://isolated", token="local", image_id=IMAGE)
        )
    )
    monkeypatch.setattr(container, "engine_container", start)
    monkeypatch.setattr(
        container, "image_id", lambda image: None if scenario == "missing" else image
    )
    monkeypatch.setattr(container, "_image_label", lambda *_: COMMIT)
    seen = []

    def score(client, handle, **kwargs):
        seen.append((client.base_url, handle.trial_path))
        assert kwargs["release"] == engine["release"]
        if scenario == "replace":
            (path / "run.json").write_text(
                json.dumps(dict(meta, agent_session_id="other"))
            )
            (path / "submission.json").write_text("{}")
        assert (
            json.loads((handle.trial_path / "submission.json").read_text())["answer"]
            == "original"
        )
        return Scores(status="scored", scoring_id="rule-based", metrics={"rca_f1": 1.0})

    monkeypatch.setattr(EngineClient, "score", score)
    with use_engine(live):
        if scenario == "live":
            score_trial(
                live,
                TrialHandle(
                    session_id="case", trial_dir=str(path), agent_session_id="opaque"
                ),
                expected_record=meta,
            )
            start.assert_not_called()
            assert seen == [("http://live", path)]
            return
        result = counted_trial_record(path, heal=True)
    if scenario == "missing":
        assert result is None and not seen
        assert "local Docker" in capsys.readouterr().out
        start.assert_not_called()
        return
    assert start.call_args.args == (IMAGE,)
    assert start.call_args.kwargs["fenced"] is False
    assert len(seen) == 1 and seen[0][0] == "http://isolated"
    assert seen[0][1] != path and not seen[0][1].exists()
    if scenario == "replace":
        assert result is None and not (path / "eval_metrics.json").exists()
        assert (
            json.loads((path / "run.json").read_text())["agent_session_id"] == "other"
        )
    else:
        assert result and result["score_status"] == "scored"
        assert json.loads((path / "eval_metrics.json").read_text())["rca_f1"] == 1


@pytest.mark.parametrize(
    "pin", [{"tag": "489acb5e74e4"}, {"tag": "5abbbbc3d90f"}, {"image": IMAGE}]
)
def test_remote_uses_engine_image_recipes(tmp_path, monkeypatch, pin):
    host = engines.EngineHost(staging_root=tmp_path / "stage")
    request = EngineStartRequest(
        release="release",
        engine=pin,
        results_root=str(tmp_path / "results"),
        images=["nika/lab"],
    )
    instance = Mock(image_id=IMAGE)
    monkeypatch.setattr(engines, "wait_engine_ready", Mock())
    monkeypatch.setattr(engines, "engine_image", lambda _: IMAGE)
    monkeypatch.setattr(
        engines, "starting_engine_container", lambda *a, **kw: nullcontext(instance)
    )
    monkeypatch.setattr(
        container,
        "_run",
        Mock(return_value=SimpleNamespace(returncode=1, stderr="missing lab image")),
    )
    with patch(
        "nika.net_env.utils.kathara.docker_files.docker_images.ensure_nika_docker_images"
    ) as prepare:
        with pytest.raises(container.EngineContainerError, match="missing lab image"):
            host.start(request)
        prepare.assert_not_called()
    command = container._run.call_args.args[0]
    assert (
        command[:2] == ["docker", "exec"]
        and instance.container_id in command
        and command[-1] == "nika/lab"
    )


@pytest.mark.parametrize("state", ["unavailable", "drift", "verified"])
def test_launch_permission_is_independent_of_verification(monkeypatch, state):
    release = load_release("0.2.0", split="dev", read_tasks=False)
    ref = ReleaseReference(release.version, "official", commit=COMMIT)
    drift = ReleaseDrift([], [], ["engine"] if state == "drift" else [])
    monkeypatch.setattr(
        release_plan,
        "official_release_drift",
        Mock(
            side_effect=ReleaseError("offline") if state == "unavailable" else None,
            return_value=(drift, ref),
        ),
    )
    monkeypatch.setattr(release_plan, "confirm_release_drift", lambda *a, **kw: True)
    proceed, verified = release_plan.check_release_plan(
        release, release.ref, "byo.langgraph", None, yes=True
    )
    assert proceed and (verified is ref) == (state == "verified")


def test_unreadable_local_split_requires_drift_confirmation(tmp_path, monkeypatch):
    release = load_release("0.2.0", split="dev", read_tasks=False)
    ref = ReleaseReference(release.version, "official", commit=COMMIT)
    monkeypatch.setattr(
        "nika.release.official.load_reference_release",
        Mock(return_value=(release, ref)),
    )
    local = replace(release, cases_path=tmp_path / release.cases_path.name)
    confirm = Mock(side_effect=[False, True])
    monkeypatch.setattr(release_plan, "confirm_release_drift", confirm)
    for proceed in (False, True):
        assert release_plan.check_release_plan(
            local, local.ref, "byo.langgraph", None, yes=False
        ) == (proceed, None)
        assert "dev.yaml (unreadable)" in confirm.call_args.args[0]


def test_resume_upgrades_legacy_identity_then_rejects_drift(monkeypatch, capsys):
    from nika.run_config import default_run_config
    from nika.run_config.loader import use_run_config

    release = load_release("0.2.0", split="dev", read_tasks=False)
    monkeypatch.setattr("nika.remote.host_info.engine_host_info", lambda: None)

    def job():
        return build_job_metadata(
            release, agent_type=None, model=None, case_timeout_sec=120, official=False
        )

    config = default_run_config()
    with use_run_config(config):
        original = job()
    config.agent.tool_call_limits = {"submission": 0}
    with use_run_config(config):
        limited = job()
    assert limited["policy_sha256"] != original["policy_sha256"]
    assert original["split_sha256"] == release.manifest["splits"]["dev"]["sha256"]
    fields = {"policy_sha256", "tool_call_limits", "split_sha256"}
    fields.update({"fixed_model", "enable_skills", "submit_reject_limit"})
    legacy = {k: v for k, v in original.items() if k not in fields}
    upgraded = merge_run_config(existing=legacy, proposed=original)
    assert "earlier trials" in capsys.readouterr().out
    assert upgraded["identity_since"] == dict.fromkeys(fields, upgraded["updated_at"])
    resumed = merge_run_config(existing=upgraded, proposed=original)
    assert resumed["identity_since"] == upgraded["identity_since"]
    for field in fields:
        with pytest.raises(ValueError, match=field):
            merge_run_config(existing=upgraded, proposed={**original, field: "changed"})

    config.agent.tool_call_limits = {}
    with use_run_config(config):
        for field, changed in (
            ("fixed_model", True),
            ("enable_skills", False),
            ("submit_reject_limit", 0),
        ):
            with monkeypatch.context() as patch:
                patch.setattr(config.agent, field, changed)
                with pytest.raises(ValueError, match=field):
                    merge_run_config(existing=original, proposed=job())


def test_pack_and_validate_verify_executed_engine(tmp_path, monkeypatch):
    release = _freeze_mini_release(tmp_path)
    root = _build_release_run(tmp_path, release)
    reference = ReleaseReference(release.version, "official", commit=COMMIT)
    trials = expand_trials(release.cases, release.n_trials)
    release.manifest["engine"] = {"tag": COMMIT}
    for module in (pack, validate, validate_trajectories):
        monkeypatch.setattr(
            module, "load_reference", lambda *args: (release, reference, trials)
        )
    run = root / "run.json"
    data = json.loads(run.read_text())
    data["nika_git_commit"] = COMMIT
    engine = {"commit": "b" * 40, "api": 1, "image": IMAGE}
    data["provenance"] = {"frontend": {"commit": COMMIT}, "engine": engine}
    run.write_text(json.dumps(data))
    with pytest.raises(pack.LeaderboardPackError, match="engine commit"):
        _pack(root)
    engine["commit"] = COMMIT
    run.write_text(json.dumps(data))
    slot = next((root / "trials").glob("*/run.json"))
    record = json.loads(slot.read_text())
    record["engine"] = {"engine_commit": "b" * 40}
    slot.write_text(json.dumps(record))
    with pytest.raises(pack.LeaderboardPackError, match="engine commit"):
        _pack(root)
    record["engine"]["engine_commit"] = COMMIT
    slot.write_text(json.dumps(record))
    package = _pack(root)
    identity = _identity_path(package)
    document = yaml.safe_load(identity.read_text())
    document["run"]["provenance"]["engine"]["commit"] = "b" * 40
    identity.write_text(yaml.safe_dump(document))
    assert (
        "engine commit"
        in validate.validate_leaderboard_submission(package).render_text()
    )
    trajectories = validate_trajectories.sibling_trajectories_dir(package)
    record["engine"]["engine_commit"] = "b" * 40
    (trajectories / "trials" / slot.parent.name / "run.json").write_text(
        json.dumps(record)
    )
    assert (
        "engine commit"
        in validate_trajectories.validate_trajectory_package(trajectories).render_text()
    )


def test_historical_engine_evidence_is_checked_across_resumes():
    from nika.workflows.leaderboard.issues import IssueCollector
    from nika.workflows.leaderboard.release_check import run_commit_changes

    release = load_release("0.2.0", split="dev", read_tasks=False)
    reference = ReleaseReference(release.version, "official", commit=COMMIT)
    first = PUBLISHED_COMMITS[release.version][1]

    def check(**fields):
        issues = IssueCollector()
        run_commit_changes(release, reference, fields, issues)
        return issues

    legacy = check(nika_git_commit=first)
    assert (
        not legacy.has_errors
        and legacy.issues[0].code == "WARNING_RUN_COMMIT_UNVERIFIED"
    )
    assert check(nika_git_commit="b" * 40).has_errors
    assert check(
        nika_git_commit=COMMIT, provenance={"engine": {"commit": None}}
    ).has_errors
    snapshot = {"engine": {"commit": first, "image": IMAGE}}
    assert not check(nika_git_commit="b" * 40, provenance=snapshot).has_errors
    assert check(
        provenance=snapshot,
        provenance_history=[{"engine": {"commit": COMMIT, "image": IMAGE}}],
    ).has_errors
