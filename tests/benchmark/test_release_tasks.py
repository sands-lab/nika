"""The benchmark engine owns release tasks and their IDs.

The frozen fixture records task IDs and admission classes from each pinned
image's task listing. Where the frontend can build the same deployment inputs,
it also checks the original request digest, independent of the current parser.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from dataclasses import replace
from functools import cache
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from nika.benchmark_engine.engine import BenchmarkEngine
from nika.benchmark_engine.protocol import EngineError, TrialRequest
from nika.benchmark_engine.tasks import (
    ResolvedTask,
    release_task_rows,
    resolve_trial,
    task_info,
)
from nika.release.catalog import ReleaseError, list_releases, load_release
from nika.workflows.benchmark.run import run_benchmark_from_release
from tests.benchmark.trial_helpers import published_engine

FIXTURE = Path(__file__).parents[1] / "fixtures/benchmark/release_tasks.json"
PUBLISHED = json.loads(FIXTURE.read_text(encoding="utf-8"))


def _deployed_sha256(resolved: ResolvedTask) -> str:
    deployed = resolved.model_dump(mode="json")
    # Compare against the original wire names in the frozen deployment digests.
    task = deployed["task"]
    task["problem"] = task.pop("failure")
    if "failures" in task:
        task["problems"] = task.pop("failures")
    return hashlib.sha256(
        json.dumps(deployed, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@pytest.mark.contract
def test_every_published_release_split_is_pinned() -> None:
    from nika.failures.registry import failure_names
    from nika.mcp.submission import fault_candidates

    assert "routing_service_down" in fault_candidates()
    assert "frr_service_down" not in failure_names()
    assert sorted(PUBLISHED) == sorted(
        f"{version}/{split}"
        for version in list_releases()
        for split in load_release(version, read_tasks=False).splits
    )


@pytest.mark.contract
@pytest.mark.parametrize("release_split", sorted(PUBLISHED))
def test_published_release_tasks_keep_their_ids_and_trials(
    release_split, monkeypatch
) -> None:
    release, split = release_split.split("/")
    manifest = load_release(release, split=split, read_tasks=False)
    assert manifest.manifest["engine"]["tag"]
    assert manifest.case_count == len(PUBLISHED[release_split])
    expected = PUBLISHED[release_split]
    assert len({row["task_id"] for row in expected}) == manifest.case_count
    if not any("deployed_sha256" in row for row in expected):
        # Retired scenarios can only be resolved by the pinned engine.
        load_release(release, split=split, read_tasks=None)
        return
    # Resolve every trial against the same frozen split without reparsing it per task.
    rows = cache(release_task_rows)
    monkeypatch.setattr("nika.benchmark_engine.tasks.release_task_rows", rows)
    tasks = [task_info(row) for row in rows(release, split).values()]
    assert [task.task_id for task in tasks] == [task["task_id"] for task in expected]
    assert [task.resource_class for task in tasks] == [
        task["resource_class"] for task in expected
    ]
    for task in expected:
        resolved = resolve_trial(
            TrialRequest(task_id=task["task_id"], release=release, split=split)
        )
        assert _deployed_sha256(resolved) == task["deployed_sha256"], task["task_id"]


@pytest.mark.contract
def test_release_task_source_is_exclusive(subtests) -> None:
    source = {"task_id": "example", "release": "0.2.0", "split": "test"}
    for field, value, reason in (
        ("task", {"scenario": "dc_clos"}, "exactly one"),
        ("failures", ["link_down"], "engine's task"),
        ("inject", {"host_name": "pc1"}, "engine's task"),
        ("expected_root_causes", [], "engine's task"),
        ("healthy", True, "engine's task"),
        ("split", None, "needs release and split"),
        ("release", None, "needs release and split"),
    ):
        with subtests.test(field=field), pytest.raises(ValidationError, match=reason):
            TrialRequest.model_validate(source | {field: value})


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
                    task={"scenario": "dc_clos", "failure": "healthy"},
                    release="0.2.0",
                )
            )
    deploy.assert_not_called()


@pytest.mark.unit
def test_frontend_refuses_a_task_list_from_another_split_file(
    tmp_path, published_release
) -> None:
    with (
        published_engine(published_release("0.2.0", "test")) as engine,
        patch("nika.workflows.benchmark.run.run_benchmark_trials") as runner,
    ):
        engine.list_tasks.return_value = engine.list_tasks.return_value.model_copy(
            update={"task_file_sha256": "0" * 64}
        )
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


@pytest.mark.e2e
@pytest.mark.usefixtures("docker_daemon")
def test_resume_stops_interrupted_pinned_trial(tmp_path):
    from uuid import uuid4

    from nika.benchmark_engine import benchmark_engine
    from nika.benchmark_engine.protocol import TrialHandle
    from nika.config import sessions_dir
    from nika.workflows.benchmark.engine_lifecycle import release_engine
    from nika.workflows.benchmark.resume import cleanup_benchmark_session
    from nika.workflows.benchmark.trial_record import TrialRecord, engine_record
    from tests.benchmark.trial_helpers import kathara_lab_resources

    release = load_release("0.2.0", split="test", read_tasks=False)
    sid = f"resume-{uuid4().hex[:12]}"
    path = tmp_path / "trials" / sid
    handle = TrialHandle(session_id=sid, trial_dir=str(path))
    with release_engine(
        release.manifest["engine"], results_root=tmp_path, name="resume"
    ) as pin:
        (tmp_path / "run.json").write_text(
            json.dumps({"schema_version": 1, "provenance": {"engine": pin}})
        )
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
            TrialRecord.create(
                handle, engine=engine_record(engine, handle, release.version), facts={}
            )
            lab = handle.environment["lab_name"]
            assert kathara_lab_resources(lab)
        except BaseException:
            engine.stop_trial(handle, status="aborted")
            raise
    # The original engine service exited before it could call stop_trial.
    try:
        assert cleanup_benchmark_session(sid, path)
        assert not path.exists()
        assert not (sessions_dir() / f"{sid}.json").exists()
        assert not kathara_lab_resources(lab)
    finally:
        if (sessions_dir() / f"{sid}.json").exists() or kathara_lab_resources(lab):
            with release_engine(
                release.manifest["engine"], results_root=tmp_path, name="resume"
            ):
                benchmark_engine().stop_trial(handle, status="aborted")


@pytest.mark.contract
def test_resume_uses_saved_image_after_release_default_changes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from nika.benchmark_engine import (
        EngineUnsupported,
        benchmark_engine,
    )
    from nika.workflows.benchmark.engine_lifecycle import release_engine

    saved = {
        "release": "0.2.0",
        "tag": "build-a",
        "commit": "aaa",
        "image": "sha256:" + "a" * 64,
    }
    current = {"tag": "build-b"}
    start = Mock(
        return_value=nullcontext(
            SimpleNamespace(
                base_url="http://test", token="test", image_id=saved["image"]
            )
        )
    )
    resolver = Mock(side_effect=AssertionError("Resume must not resolve a new engine"))
    monkeypatch.setattr("nika.benchmark_engine.container.engine_container", start)
    monkeypatch.setattr(
        "nika.benchmark_engine.container.resolve_engine_image", resolver
    )
    monkeypatch.setattr("nika.benchmark_engine.container.image_id", lambda image: image)
    monkeypatch.setattr("nika.benchmark_engine.container.image_label", lambda *_: "aaa")
    with release_engine(
        current, recorded=saved, results_root=tmp_path, name="0.2.0"
    ) as pin:
        assert pin == {"tag": "build-a", "image": saved["image"]}
        assert benchmark_engine().base_url == "http://test"
    start.assert_called_once_with(saved["image"], run_id="0.2.0", results_root=tmp_path)
    monkeypatch.setattr("nika.benchmark_engine.container.image_label", lambda *_: "bbb")
    with pytest.raises(EngineUnsupported, match="commit"):
        with release_engine(
            current, recorded=saved, results_root=tmp_path, name="0.2.0"
        ):
            pytest.fail("A different commit must not serve the saved run")
    monkeypatch.setattr("nika.benchmark_engine.container.image_id", lambda _: None)
    monkeypatch.setattr(
        "nika.firecracker.config.firecracker_settings",
        lambda: SimpleNamespace(case_images=False),
    )
    for use_vm in (False, True):
        monkeypatch.setattr(
            "nika.firecracker.config.firecracker_enabled",
            lambda use_vm=use_vm: use_vm,
        )
        for recorded_vm in (False, True):
            reason = "unavailable" if recorded_vm == use_vm else "Firecracker"
            with (
                pytest.raises(EngineUnsupported, match=reason),
                release_engine(
                    current,
                    recorded={**saved, "firecracker": recorded_vm},
                    results_root=tmp_path,
                    name="0.2.0",
                ),
            ):
                pytest.fail("Resume must use the recorded mode and image")
    resolver.assert_not_called()
    assert start.call_count == 1


@pytest.mark.e2e
@pytest.mark.usefixtures("docker_daemon")
@pytest.mark.parametrize("release_split", sorted(PUBLISHED))
def test_engine_lists_the_frozen_catalog(release_split):
    """Compare every engine result to the independently frozen deployment fixture."""
    from nika.workflows.benchmark.run_settings import pinned_release_tasks

    version, split = release_split.split("/")
    release = load_release(version, split=split)
    tasks = pinned_release_tasks(release).tasks
    for row, task, expected in zip(
        release.cases, tasks, PUBLISHED[release_split], strict=True
    ):
        assert (task.task_id, task.resource_class) == (
            expected["task_id"],
            expected["resource_class"],
        )
        assert task.scenario == row["scenario"]
        assert task.faults == row["failure"].split("+")
        assert {cause["fault_type"] for cause in row["root_causes"]} == set(
            task.faults
        ) - {"healthy"}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("max_trial_sec", "timeout", "expect_error"),
    [
        (600, 0, "disables the agent timeout"),
        (600, 600, None),
        (600, 601, "evaluation.max_trial_sec"),
        (None, 0, None),
    ],
)
def test_check_run_settings_enforces_positive_timeout_bound(
    published_dev_manifest,
    subtests,
    max_trial_sec: int | None,
    timeout: int,
    expect_error: str | None,
) -> None:
    from nika.run_config import default_run_config
    from nika.run_config.loader import use_run_config
    from nika.workflows.benchmark.run_settings import check_run_settings

    evaluation = published_dev_manifest.evaluation
    if max_trial_sec is None:
        evaluation.pop("max_trial_sec", None)
    else:
        evaluation["max_trial_sec"] = max_trial_sec
    manifest = {**published_dev_manifest.manifest, "evaluation": evaluation}
    custom_release = replace(published_dev_manifest, manifest=manifest)

    for agent in ("mock", "byo.langgraph"):
        cfg = default_run_config()
        cfg.agent.timeout_sec = timeout
        expected = (
            pytest.raises(ReleaseError, match=expect_error)
            if expect_error
            else nullcontext()
        )
        with subtests.test(agent=agent), use_run_config(cfg), expected:
            check_run_settings(custom_release, agent_type=agent)


@pytest.mark.unit
def test_pinned_engine_capabilities_preflight_for_010_and_020(
    published_dev_manifest, subtests
) -> None:
    from nika.run_config import default_run_config
    from nika.run_config.loader import use_run_config
    from nika.workflows.benchmark.run_settings import check_run_settings

    release_010 = load_release("0.1.0", split="dev", read_tasks=False)
    release_020 = published_dev_manifest
    unknown_pin = replace(
        release_020,
        manifest={**release_020.manifest, "engine": {"tag": "deadbeef1234"}},
    )

    with use_run_config(default_run_config()):
        with pytest.raises(ReleaseError, match=r"489acb5e74e4.*nika\.agents\.oracle"):
            check_run_settings(release_010, agent_type="oracle")
        check_run_settings(release_020, agent_type="oracle")
        check_run_settings(release_020, agent_type="byo.langgraph")
        check_run_settings(unknown_pin, agent_type="oracle")

        check_run_settings(release_010, agent_type="byo.langgraph")

    first = replace(
        release_020,
        manifest={**release_020.manifest, "engine": {"tag": "543fcae713ea"}},
    )
    for cap in (0, 5):
        cfg = default_run_config()
        cfg.agent.tool_call_limits = {"diagnosis": cap}
        with subtests.test(cap=cap), use_run_config(cfg):
            with pytest.raises(
                ReleaseError, match=r"489acb5e74e4.*rejects nonempty.*tool_call_limits"
            ):
                check_run_settings(release_010, agent_type="byo.langgraph")
            with pytest.raises(
                ReleaseError, match=r"543fcae713ea.*GatewayRequest.*tool_call_limits"
            ):
                check_run_settings(first, agent_type="byo.langgraph")
            check_run_settings(unknown_pin, agent_type="byo.langgraph")
            check_run_settings(unknown_pin, agent_type="oracle")
            with pytest.raises(ReleaseError, match=r"e0d61cc7be62.*tool_call_limits"):
                check_run_settings(release_020, agent_type="byo.langgraph")
            with pytest.raises(ReleaseError, match=r"e0d61cc7be62.*tool_call_limits"):
                check_run_settings(release_020, agent_type="oracle")

    # An engine that answers without capabilities and is not a published pin gets none.
    from nika.engine_protocol import EngineDescription
    from nika.workflows.benchmark.run_settings import pinned_engine_capabilities

    old = EngineDescription(
        api_versions=[1],
        release_id="nika-0.2.0",
        release_version="0.2.0",
        engine_commit="deadbeef1234",
    )
    pin, caps = pinned_engine_capabilities(None, description=old)
    assert pin == "deadbeef1234"
    assert not caps.native_oracle and not caps.phase_tool_limits

    # An unknown image-only pin with absent commit must not inherit release_version capabilities.
    no_commit = EngineDescription(
        api_versions=[1],
        release_id="nika-0.2.0",
        release_version="0.2.0",
    )
    pin, caps = pinned_engine_capabilities(
        {"image": "private/other:local", "api": {"version": 1}},
        release_version="0.2.0",
        description=no_commit,
    )
    assert pin == "0.2.0"
    assert not caps.native_oracle and not caps.phase_tool_limits

    # Digest-only image refs still resolve published capabilities from release_version.
    pin, caps = pinned_engine_capabilities(
        {"image": "sha256:" + "a" * 64},
        release_version="0.2.0",
        description=no_commit,
    )
    assert pin == "e0d61cc7be62"
    assert caps.native_oracle and not caps.phase_tool_limits
