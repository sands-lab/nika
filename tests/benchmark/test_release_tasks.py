"""The benchmark engine owns release tasks: their IDs, rows, and trials (#292).

``tests/fixtures/benchmark/release_tasks.json`` was computed once from the
frontend code that built release trials before the engine owned them. For
every task of each published release split it records the task ID, the
admission class, and the sha256 of the trial request the task deployed. A
newly published release adds its entries, computed by its engine.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest

from nika.benchmark_engine.engine import BenchmarkEngine
from nika.benchmark_engine.protocol import EngineError, TrialRequest
from nika.benchmark_engine.tasks import resolve_trial
from nika.workflows.benchmark.release import ReleaseError, list_releases, load_release
from nika.workflows.benchmark.run import run_benchmark_from_release

FIXTURE = Path(__file__).parents[1] / "fixtures/benchmark/release_tasks.json"
PUBLISHED = json.loads(FIXTURE.read_text(encoding="utf-8"))


def _deployed_sha256(request: TrialRequest) -> str:
    deployed = request.model_dump(
        mode="json",
        include={"task", "failures", "inject", "expected_root_causes", "healthy"},
    )
    return hashlib.sha256(
        json.dumps(deployed, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@pytest.mark.contract
def test_every_published_release_split_is_pinned() -> None:
    assert sorted(PUBLISHED) == sorted(
        f"{version}/{split}"
        for version in list_releases()
        for split in load_release(version, read_tasks=False).splits
    )


@pytest.mark.contract
@pytest.mark.parametrize("release_split", sorted(PUBLISHED))
def test_published_release_tasks_keep_their_ids_and_trials(release_split) -> None:
    release, split = release_split.split("/")
    listed = BenchmarkEngine().list_tasks(release, split)
    expected = PUBLISHED[release_split]
    assert [task.task_id for task in listed.tasks] == [
        task["task_id"] for task in expected
    ]
    assert [task.resource_class for task in listed.tasks] == [
        task["resource_class"] for task in expected
    ]
    for task in expected:
        request = resolve_trial(
            TrialRequest(task_id=task["task_id"], release=release, split=split)
        )
        assert _deployed_sha256(request) == task["deployed_sha256"], task["task_id"]


@pytest.mark.unit
def test_engine_refuses_unknown_task_ids_and_release_rows_before_deploying() -> None:
    engine = BenchmarkEngine()
    with patch("nika.benchmark_engine.engine.start_net_env") as deploy:
        with pytest.raises(EngineError, match="Unknown task id"):
            engine.start_trial(
                TrialRequest(task_id="no-such-task", release="0.2.0", split="test")
            )
        with pytest.raises(EngineError, match="start by task_id"):
            engine.start_trial(
                TrialRequest(
                    task={"scenario": "dc_clos", "problem": "healthy"},
                    release="0.2.0",
                )
            )
    deploy.assert_not_called()


@pytest.mark.unit
def test_frontend_refuses_a_task_list_from_another_split_file(tmp_path) -> None:
    class _Engine(BenchmarkEngine):
        def list_tasks(self, release, split):
            listed = super().list_tasks(release, split)
            return listed.model_copy(update={"task_file_sha256": "0" * 64})

    with (
        patch(
            "nika.workflows.benchmark.run.release_engine",
            lambda *args, **kwargs: nullcontext(),
        ),
        patch("nika.workflows.benchmark.run.benchmark_engine", _Engine),
        patch("nika.workflows.benchmark.run.run_benchmark_trials") as runner,
    ):
        with pytest.raises(ReleaseError, match="does not match the sha256"):
            run_benchmark_from_release(
                "0.2.0",
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                split="test",
                result_dir=str(tmp_path / "run"),
                check_images=False,
            )
    runner.assert_not_called()


@pytest.mark.contract
def test_engine_e2e_shards_follow_list_tasks(monkeypatch):
    from types import SimpleNamespace
    from tests.benchmark import test_engine_container_e2e as suite

    monkeypatch.setenv("NIKA_CI_ENGINE_TASK_ID", "all")
    monkeypatch.setenv("NIKA_CI_ENGINE_SPLIT", "dev,test")
    monkeypatch.setenv("NIKA_CI_ENGINE_SHARD_INDEX", "1")
    monkeypatch.setenv("NIKA_CI_ENGINE_SHARD_COUNT", "2")
    monkeypatch.setattr(suite, "pinned_engine_release", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(
        suite,
        "pinned_release_tasks",
        lambda release: SimpleNamespace(
            tasks=[SimpleNamespace(task_id=f"opaque-{i}") for i in range(3)]
        ),
    )
    assert [case.id for case in suite._engine_cases()] == [
        "dev-opaque-1",
        "test-opaque-0",
        "test-opaque-2",
    ]


@pytest.mark.e2e
def test_resume_stops_interrupted_pinned_trial(tmp_path):
    from uuid import uuid4
    from nika.benchmark_engine import benchmark_engine, release_engine
    from nika.benchmark_engine.protocol import TrialHandle
    from tests.benchmark.trial_helpers import kathara_lab_resources
    from nika.config import SESSIONS_DIR
    from nika.workflows.benchmark.resume import cleanup_benchmark_session
    from tests.support.prerequisites import docker_available

    if not docker_available():
        pytest.skip("Docker required")
    release = load_release("0.2.0", split="test", read_tasks=False)
    sid = f"resume-{uuid4().hex[:12]}"
    path = tmp_path / "trials" / sid
    handle = TrialHandle(session_id=sid, trial_dir=str(path))
    with release_engine(
        release.manifest["engine"], results_root=tmp_path, name="resume"
    ) as pin:
        (tmp_path / "run.json").write_text(json.dumps({"provenance": {"engine": pin}}))
        engine = benchmark_engine()
        listed = engine.list_tasks(release.version, release.split)
        task = next(
            task
            for task in listed.tasks
            if task.scenario == "dc_clos" and task.topo_size == "s"
        )
        try:
            handle = engine.start_trial(
                TrialRequest(
                    session_id=sid,
                    trial_dir=str(path),
                    result_dir=str(tmp_path),
                    task_id=task.task_id,
                    release=release.version,
                    split=release.split,
                )
            )
            lab = json.loads((path / "run.json").read_text())["lab_name"]
            assert kathara_lab_resources(lab)
        except BaseException:
            engine.stop_trial(handle, status="aborted")
            raise
    # The original engine service exited before it could call stop_trial.
    try:
        cleanup_benchmark_session(sid, path)
        assert not path.exists()
        assert not (SESSIONS_DIR / f"{sid}.json").exists()
        assert not kathara_lab_resources(lab)
    finally:
        if (SESSIONS_DIR / f"{sid}.json").exists() or kathara_lab_resources(lab):
            with release_engine(
                release.manifest["engine"], results_root=tmp_path, name="resume"
            ):
                benchmark_engine().stop_trial(handle, status="aborted")


def _staged_combination_row(name: str, release: str) -> dict:
    from nika.problems.combinations import get_combination, task_placement
    from nika.problems.rca import canonical_root_causes
    from nika.problems.rca.materialize import ground_truth_for_multi_case
    from nika.workflows.benchmark.load_config import normalize_benchmark_row
    from nika.workflows.benchmark.multi_fault import row_member_problems

    combination = get_combination(name)
    row = normalize_benchmark_row(
        {**combination.rows()[0], "slice": "multi_fault", "combination": name},
        release=release,
    )
    truth = ground_truth_for_multi_case(
        problems=row_member_problems(row),
        params=task_placement(row),
        scenario=row["scenario"],
        topo_size=row["topo_size"],
    )
    row["root_causes"] = canonical_root_causes(truth.root_causes)
    return row


@pytest.mark.contract
@pytest.mark.parametrize(
    "name", ["redundant_links_both_lost", "standby_tunnel_key_exposed"]
)
def test_staged_combination_task_resolves_its_members(monkeypatch, name) -> None:
    from nika.benchmark_engine import tasks
    from nika.problems.combinations import task_placement
    from nika.workflows.benchmark.trials import index_rows_by_task_id

    release = "0.3.0"
    row = _staged_combination_row(name, release)
    assert row["slice"] == "multi_fault" and row["combination"] == name
    indexed = index_rows_by_task_id([row])
    monkeypatch.setattr(tasks, "release_task_rows", lambda *args: indexed)
    (task_id,) = indexed
    info = tasks.task_info(row)
    assert info.slice == "multi_fault"
    assert info.faults == row["problems"]

    request = tasks.resolve_trial(
        TrialRequest(task_id=task_id, release=release, split="test")
    )
    assert request.failures == row["problems"]
    assert task_placement(request.task) == task_placement(row)
    assert request.task.get("schedule") == row.get("schedule")
    assert request.expected_root_causes == row["root_causes"]
    assert {cause["fault_type"] for cause in request.expected_root_causes} <= set(
        row["problems"]
    )
