"""A release that pins a benchmark engine runs on that engine's container.

Runs selected release tasks with the oracle agent where the installed registry
has the task's environment and failures, and with the mock agent otherwise.
Fault-presence expectations follow the engine's declared ``presence_checks``.
By default the engine is built from committed ``HEAD``; CI can supply a prebuilt
image or select the release's pinned engine and compare each task with an
in-process run.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

from nika.benchmark_engine import release_engine_client
from nika.benchmark_engine.container import (
    COMMIT_LABEL,
    RUN_LABEL,
    _image_label,
    image_id,
)
from nika.config import SESSIONS_DIR
from nika.evaluator.validity import FAULT_ABSENT_AT_CLEANUP, detect_trial_validity
from nika.agents.oracle.plan import oracle_can_plan
from nika.benchmark_engine.protocol import TaskInfo
from nika.runtime.factory import runtime_for_session
from nika.utils.session_artifacts import flat_trial_record
from nika.workflows.benchmark.release import load_release, pinned_release_tasks
from nika.workflows.benchmark.run import run_benchmark_from_release
from nika.workflows.benchmark.trials import is_valid_trial
from tests.benchmark.trial_helpers import kathara_lab_resources, pinned_engine_release
from tests.support.prerequisites import docker_available

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not docker_available(), reason="Docker required"),
]

TASK = "dc_clos__receiver_resource_c__ha2be5b357067"
LIFECYCLE_STAGES = ("setup", "prepare", "agent", "teardown", "grade")


def _light_task(tasks: list[TaskInfo], where: str) -> TaskInfo:
    """Return the first light-lab task with a failure, by task ID.

    The engine lists a release's tasks, so this works for releases whose
    environments the installed NIKA no longer carries.
    """
    candidates = sorted(
        (
            t
            for t in tasks
            if t.resource_class == "light" and set(t.faults) - {"healthy"}
        ),
        key=lambda t: t.task_id,
    )
    if not candidates:
        raise ValueError(f"No light task with a failure in {where}")
    return candidates[0]


def _engine_cases() -> list:
    selected = os.environ.get("NIKA_CI_ENGINE_TASK_ID", TASK).strip()
    cases = []
    release_ref = os.environ.get("NIKA_CI_ENGINE_RELEASE", "0.2.0")
    splits = [
        s.strip() for s in os.environ.get("NIKA_CI_ENGINE_SPLIT", "test").split(",")
    ]
    if selected in ("all", "light"):
        with (
            tempfile.TemporaryDirectory() as tmp,
            pytest.MonkeyPatch.context() as patch,
            pinned_engine_release(
                Path(tmp),
                patch,
                release_ref=release_ref,
                pinned=os.environ.get("NIKA_CI_ENGINE_PINNED") == "1",
            ),
        ):
            for split in splits:
                release = load_release(release_ref, split=split, read_tasks=False)
                tasks = pinned_release_tasks(release).tasks
                if selected == "light":
                    tasks = [_light_task(tasks, f"{release_ref} {split}")]
                cases.extend(
                    pytest.param(split, task, id=f"{split}-{task.task_id}")
                    for task in tasks
                )
    else:
        cases = [
            pytest.param(split, selected, id=f"{split}-{selected}") for split in splits
        ]
    shard_index = int(os.environ.get("NIKA_CI_ENGINE_SHARD_INDEX", "0"))
    shard_count = int(os.environ.get("NIKA_CI_ENGINE_SHARD_COUNT", "1"))
    if not 0 <= shard_index < shard_count:
        raise ValueError("Engine shard index must be in [0, shard count)")
    return cases[shard_index::shard_count]


def _run_task(result_dir: Path, release_ref: str, split: str, task: TaskInfo) -> Path:
    # The oracle diagnoses only tasks whose environment and failures the
    # installed registry has; the mock agent covers the rest (#309).
    agent = (
        "oracle"
        if oracle_can_plan(task.scenario, task.faults, release=release_ref)
        else "mock"
    )
    try:
        run_benchmark_from_release(
            release_ref=release_ref,
            split=split,
            agent_type=agent,
            llm_provider=None,
            model=None,
            max_steps=None,
            result_dir=str(result_dir),
            task_ids=[f"{task.task_id}__t01"],
            yes=True,
        )
    finally:
        for run_path in (result_dir / "trials").glob("*/run.json"):
            run_meta = flat_trial_record(json.loads(run_path.read_text()))
            assert not (SESSIONS_DIR / f"{run_meta['session_id']}.json").exists()
            if run_meta.get("lab_name"):
                # The frontend needs no host Containerlab installation to run a
                # pinned engine. Inspect its Docker label directly instead.
                if run_meta.get("backend") == "containerlab":
                    remaining = subprocess.run(
                        [
                            "docker",
                            "ps",
                            "-aq",
                            "--filter",
                            f"label=containerlab={run_meta['lab_name']}",
                        ],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    assert not remaining.stdout.strip(), run_meta["lab_name"]
                else:
                    assert not kathara_lab_resources(run_meta["lab_name"])
                helpers = subprocess.run(
                    [
                        "docker",
                        "ps",
                        "-aq",
                        "--filter",
                        f"label=nika.lab_name={run_meta['lab_name']}",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                assert not helpers.stdout.strip(), run_meta["lab_name"]
    trials = list((result_dir / "trials").iterdir())
    assert len(trials) == 1
    return trials[0]


def _assert_trial_record(run: dict, task: TaskInfo) -> None:
    """The frontend's run.json: its own keys on top, the engine's under ``engine``."""
    assert run["ready"] is True
    assert run["scenario_name"] == task.scenario
    assert run["problem_names"] == task.faults
    assert run["task_description"] and run["benchmark_fingerprint"]
    assert run["agent_session_id"] not in (None, "", run["session_id"])
    engine = run["engine"]
    assert engine["api_version"] == 1 and engine["release_version"]
    assert engine["environment"]["lab_name"]
    # Environment facts live only in the engine's record.
    assert not {"lab_name", "backend", "metadata", "scenario_params"} & set(run)


def _assert_trial(trial: Path, task: TaskInfo, *, presence_checks: bool) -> dict:
    assert is_valid_trial(trial)
    run = json.loads((trial / "run.json").read_text())
    assert run["outcome"] == "success"
    _assert_trial_record(run, task)
    metrics = json.loads((trial / "eval_metrics.json").read_text())
    assert metrics["rca_f1"] == 1.0
    ground_truth = json.loads((trial / "ground_truth.json").read_text())
    anomalous = bool(set(task.faults) - {"healthy"})
    assert ground_truth["is_anomaly"] is anomalous
    submission = json.loads((trial / "submission.json").read_text())
    injected = {
        (cause["resource_id"], cause["fault_type"])
        for cause in ground_truth["root_causes"]
    }
    submitted = {
        (cause["resource_id"], cause["fault_type"])
        for cause in submission["root_causes"]
    }
    assert bool(injected) is anomalous
    assert submitted == injected
    events = [
        json.loads(line) for line in (trial / "nika.jsonl").read_text().splitlines()
    ]
    # setup is start_trial, prepare is begin, agent runs behind the MCP gateway,
    # teardown is stop_trial, and grade is score.
    stages = [e["data"] for e in events if e.get("event") == "stage_end"]
    assert {s["stage"] for s in stages} == set(LIFECYCLE_STAGES), stages
    assert all(s["status"] == "ok" for s in stages), stages
    assert {"agent_start", "agent_end"} <= {e.get("event") for e in events}
    presence = [
        event["data"]
        for event in events
        if event.get("event") == "fault_presence_recheck"
    ]
    assert all(
        check["result"] == ("present" if anomalous else "not_applicable")
        for check in presence
    ), presence
    if presence_checks:
        # The engine records presence itself, so cleanup must be covered.
        assert "before_cleanup" in {check["phase"] for check in presence}, presence
    elif not presence:
        # The frontend's fault_check reads found nothing to log, as for an
        # engine that verifies a failure only at injection.
        validity = detect_trial_validity(trial)
        assert FAULT_ABSENT_AT_CLEANUP not in validity.flags
        assert validity.details.get("fault_presence") == (
            "unverified" if anomalous else None
        )
    tools = (trial / "tool_calls.jsonl").read_text().splitlines()
    assert tools and all(not json.loads(t)["is_error"] for t in tools)
    return metrics


def pytest_generate_tests(metafunc):
    if "task" in metafunc.fixturenames:
        metafunc.parametrize("split,task", _engine_cases())


def test_pinned_release_runs_on_engine_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, split: str, task: TaskInfo | str
) -> None:
    release_ref = os.environ.get("NIKA_CI_ENGINE_RELEASE", "0.2.0")
    pinned = os.environ.get("NIKA_CI_ENGINE_PINNED") == "1"
    with pinned_engine_release(
        tmp_path, monkeypatch, release_ref=release_ref, pinned=pinned
    ) as (tag, image):
        release = load_release(release_ref, split=split, read_tasks=False)
        if isinstance(task, str):
            listed = pinned_release_tasks(release)
            task = {info.task_id: info for info in listed.tasks}[task]
        with release_engine_client(
            release.manifest["engine"],
            results_root=tmp_path / "describe",
            name=release.version,
        ) as (client, _):
            engine_presence = client.describe(release.version).presence_checks
        errors = []
        results = {}
        metrics = None
        for mode in ("engine", "in_process"):
            if mode == "in_process" and os.environ.get("NIKA_CI_ENGINE_COMPARE") != "1":
                continue
            result_dir = tmp_path / ("run" if mode == "engine" else "in_process")
            result = {"result_dir": str(result_dir), "accepted": False}
            results[mode] = result
            try:
                if mode == "in_process":
                    manifest_path = release.root / "RELEASE.yaml"
                    manifest = yaml.safe_load(manifest_path.read_text())
                    manifest.pop("engine", None)
                    manifest_path.write_text(yaml.safe_dump(manifest))
                trial = _run_task(result_dir, release_ref, split, task)
                # The in-process engine always checks fault presence.
                actual_metrics = _assert_trial(
                    trial,
                    task,
                    presence_checks=engine_presence if mode == "engine" else True,
                )
                if mode == "engine":
                    from nika.workflows.eval.session import run_eval_metrics

                    metrics = actual_metrics
                    run_eval_metrics(result_dir=result_dir)
                    assert (
                        json.loads((trial / "eval_metrics.json").read_text()) == metrics
                    )
                    provenance = json.loads((result_dir / "run.json").read_text())[
                        "provenance"
                    ]
                    assert provenance["engine"]["tag"] == tag
                    assert provenance["engine"]["image"] == image_id(image)
                    # A supplied image may come from another branch, so compare its own label.
                    assert provenance["engine"]["commit"] == _image_label(
                        image, COMMIT_LABEL
                    )
                    assert provenance["engine"]["dirty"] is False
                    assert provenance["engine"]["api"] == 1
                    engine_log = (result_dir / "benchmark_engine.log").read_text()
                    assert "benchmark engine listening on" in engine_log
                    if not pinned:
                        # Log lines are not part of the engine API, so only
                        # this checkout's engine has known deployment lines.
                        assert "Started network environment" in engine_log
                        assert "Created new" in engine_log
                elif metrics is not None:
                    for name in ("rca_f1", "localization_f1", "detection_score"):
                        assert actual_metrics[name] == metrics[name], name
                result["accepted"] = True
            except Exception as exc:
                exc.add_note(f"{mode} acceptance: {result_dir}")
                errors.append(exc)
                result["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                result["trials"] = [
                    {
                        "path": str(path.parent),
                        "outcome": json.loads(path.read_text()).get("outcome"),
                    }
                    for path in (result_dir / "trials").glob("*/run.json")
                ]
                (tmp_path / "comparison.json").write_text(json.dumps(results, indent=2))

        # This run's engine container, including when task acceptance failed.
        try:
            remaining = subprocess.run(
                [
                    "docker",
                    "ps",
                    "-aq",
                    "--filter",
                    f"label={RUN_LABEL}",
                    "--filter",
                    f"volume={(tmp_path / 'run').resolve()}",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            assert not remaining.stdout.strip(), (
                f"Engine containers remain: {remaining.stdout.strip()}"
            )
        except Exception as exc:
            exc.add_note("Engine container cleanup check")
            errors.append(exc)
            results["engine"]["accepted"] = False
            results["engine"]["cleanup_error"] = f"{type(exc).__name__}: {exc}"
        (tmp_path / "comparison.json").write_text(json.dumps(results, indent=2))
        if errors:
            raise ExceptionGroup("Engine task acceptance failed", errors)


def test_engine_container_preserves_sdn_rest_results_and_errors(tmp_path, monkeypatch):
    selected = os.environ.get("NIKA_CI_ENGINE_TASK_ID", "")
    if selected and selected != "all" and not selected.startswith("sdn_l3_clos__"):
        pytest.skip("ONOS REST is exercised by the SDN engine job")

    import asyncio
    from uuid import uuid4

    from langchain_core.tools import ToolException
    from langchain_mcp_adapters.client import MultiServerMCPClient

    from nika.agents.mcp_config import MCPServerConfig, engine_gateway
    from nika.benchmark_engine import use_engine
    from nika.benchmark_engine.client import EngineClient
    from nika.benchmark_engine.container import engine_container
    from nika.benchmark_engine.protocol import GatewayRequest, TrialHandle, TrialRequest
    from nika.utils.session_store import SessionStore
    from tests.support.integration_pipeline import tool_text_list

    results = tmp_path / "sdn-rest"
    results.mkdir()
    with pinned_engine_release(tmp_path, monkeypatch) as (_, image):
        with engine_container(
            image, run_id="sdn-rest", results_root=results
        ) as service:
            engine = EngineClient(service.base_url, token=service.token)
            handle = TrialHandle(
                session_id=f"sdn-rest-{uuid4().hex[:8]}",
                trial_dir=str(results / "trial"),
            )
            runtime = None
            try:
                handle = engine.start_trial(
                    TrialRequest(
                        task_id=next(
                            task.task_id
                            for task in engine.list_tasks("0.2.0", "test").tasks
                            if task.scenario == "sdn_l3_clos"
                            and task.topo_size == "m"
                            and task.faults == ["healthy"]
                        ),
                        release="0.2.0",
                        split="test",
                        session_id=handle.session_id,
                        trial_dir=handle.trial_dir,
                        result_dir=str(results),
                    )
                )
                engine.begin(handle)
                runtime = runtime_for_session(
                    SessionStore().get_session(handle.session_id)
                )
                with (
                    use_engine(engine),
                    engine_gateway(
                        handle.session_id, handle.trial_dir, GatewayRequest()
                    ),
                ):
                    engine.schedule_operation(handle, "start")
                    engine.schedule_operation(handle, "agent-ready")
                    config = MCPServerConfig(
                        session_id=handle.session_id
                    ).load_http_config(["kathara_sdn_mcp_server"])

                    async def inspect():
                        client = MultiServerMCPClient(connections=config)
                        tools = {tool.name: tool for tool in await client.get_tools()}
                        tool = tools["sdn_onos_rest"]
                        raw = await tool.ainvoke({"path": "/onos/v1/devices"})
                        inventory = json.loads("\n".join(tool_text_list(raw)))
                        devices = inventory["body"]["devices"]
                        assert devices
                        device = devices[0]["id"]
                        raw = await tool.ainvoke(
                            {"path": "/onos/v1/devices", "device": device}
                        )
                        filtered = json.loads("\n".join(tool_text_list(raw)))
                        assert [row["id"] for row in filtered["body"]["devices"]] == [
                            device
                        ]
                        with pytest.raises(ToolException, match="HTTP 404") as error:
                            await tool.ainvoke(
                                {"path": "/onos/v1/nonexistent-nika-test-endpoint"}
                            )
                        return {
                            "inventory": inventory,
                            "filtered": filtered,
                            "error": str(error.value),
                        }

                    (tmp_path / "sdn-rest-evidence.json").write_text(
                        json.dumps(asyncio.run(inspect()), indent=2)
                    )
                presence = [
                    json.loads(line)["data"]
                    for line in (Path(handle.trial_dir) / "nika.jsonl")
                    .read_text()
                    .splitlines()
                    if json.loads(line).get("event") == "fault_presence_recheck"
                ]
                assert "post_inject" in {row["phase"] for row in presence}
                assert all(row["result"] == "not_applicable" for row in presence)
            finally:
                try:
                    engine.stop_trial(handle)
                except FileNotFoundError:
                    pass
                if runtime is not None:
                    assert not runtime.exists() and not runtime.has_leftover_resources()
