"""A release that pins a benchmark engine runs on that engine's container.

The frontend uses the manifest pin. The optional comparison runs the image's
own frontend and engine in process against the same pinned task.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from nika.benchmark_engine.container import (
    COMMIT_LABEL,
    ENV_ENGINE_TOKEN,
    RUN_LABEL,
    EngineContainer,
    engine_container,
    image_id,
    image_label,
    resolve_engine_image,
)
from nika.benchmark_engine.protocol import TaskInfo
from nika.config import sessions_dir
from nika.evaluator.validity import FAULT_ABSENT_AT_CLEANUP, detect_trial_validity
from nika.execution.presence import DURING_AGENT_DELAY_SEC
from nika.mcp.gateway.tool_log import is_tool_timeout
from nika.release.catalog import load_release
from nika.runtime.factory import runtime_for_session
from nika.workflows.benchmark.run import run_benchmark_from_release
from nika.workflows.benchmark.run_settings import pinned_release_tasks
from nika.workflows.benchmark.trials import is_valid_trial
from tests.benchmark.trial_helpers import kathara_lab_resources

pytestmark = [pytest.mark.e2e, pytest.mark.usefixtures("docker_daemon")]

TASK = "dc_clos__receiver_resource_c__ha2be5b357067"
TOPOLOGY_TASK = "dc_clos_bgp__link_down__1f4505f8"  # Published 0.1.0 test split.


def _shard_position() -> tuple[int, int]:
    shard_index = int(os.environ.get("NIKA_CI_ENGINE_SHARD_INDEX", "0"))
    shard_count = int(os.environ.get("NIKA_CI_ENGINE_SHARD_COUNT", "1"))
    if not 0 <= shard_index < shard_count:
        raise ValueError("Engine shard index must be in [0, shard count)")
    return shard_index, shard_count


def _release_shards(cases: list, count: int) -> list[list]:
    # Spread similar deployments across runners, then restore release order.
    def group(i: int):
        task = cases[i].values[1]
        return task.resource_class, task.scenario

    ranked = sorted(range(len(cases)), key=group)
    return [[cases[i] for i in sorted(ranked[index::count])] for index in range(count)]


def _selected_splits() -> list[str]:
    return [
        s.strip() for s in os.environ.get("NIKA_CI_ENGINE_SPLIT", "test").split(",")
    ]


def _fixed_checks() -> list[str]:
    """Distribute checks that still need a separate deployment."""
    selected = os.environ.get("NIKA_CI_ENGINE_TASK_ID", "").strip()
    includes_topology = (
        selected in {"all", TOPOLOGY_TASK}
        and os.environ.get("NIKA_CI_ENGINE_RELEASE") == "0.1.0"
        and "test" in _selected_splits()
    )
    checks = [] if selected == "light" or includes_topology else ["topology"]
    if selected in {"", "all"} or selected.startswith("sdn_l3_clos__"):
        checks.append("sdn_rest")
    index, count = _shard_position()
    return checks[index::count]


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


def _selected_cases(release_ref: str, splits: list[str], selected: str) -> list:
    cases = []
    if selected in {"all", "sample", "light"}:
        for split in splits:
            release = load_release(release_ref, split=split, read_tasks=False)
            tasks = pinned_release_tasks(release).tasks
            if selected == "light":
                tasks = [_light_task(tasks, f"{release_ref} {split}")]
            for task in tasks:
                case = pytest.param(split, task, id=f"{split}-{task.task_id}")
                if selected != "sample":
                    cases.append(case)
                elif task.resource_class == "light" and set(task.faults) - {"healthy"}:
                    return [case]
        if not cases:
            raise ValueError(f"No {selected} tasks for {release_ref} in {splits}")
    else:
        cases = [
            pytest.param(split, selected, id=f"{split}-{selected}") for split in splits
        ]
    return cases


def release_plan(release_ref: str, max_shards: int) -> list[list[str]]:
    """Freeze the expected JUnit parameter IDs before distributing the image."""
    splits = load_release(release_ref, read_tasks=False).manifest["splits"]
    cases = _selected_cases(release_ref, sorted(splits), "all")
    if len({case.id for case in cases}) != len(cases):
        raise ValueError(f"Duplicate release task IDs in {release_ref}")
    shards = _release_shards(cases, min(len(cases), max_shards))
    return [[case.id for case in shard] for shard in shards]


def _engine_cases() -> list:
    selected = os.environ.get("NIKA_CI_ENGINE_TASK_ID", TASK).strip()
    release_ref = os.environ.get("NIKA_CI_ENGINE_RELEASE", "0.2.0")
    cases = _selected_cases(release_ref, _selected_splits(), selected)
    if selected == "sample":
        return cases
    index, count = _shard_position()
    if selected == "all":
        return _release_shards(cases, count)[index]
    return cases[index::count]


def _execute_in_image(service: EngineContainer, script: str, **options) -> None:
    """Use the image's own code as its service user, without the service token."""
    setup = """
import json, os, pwd, sys
account = pwd.getpwuid(os.getuid())
os.environ.update(HOME=account.pw_dir, USER=account.pw_name)
try:
    from nika.release.catalog import load_release
    from nika.workflows.benchmark.run_settings import preflight_release
except ImportError:
    from nika.workflows.benchmark.release import load_release, preflight_release
options = json.loads(sys.argv[1])
release = load_release(options["release_ref"], split=options["split"])
"""
    subprocess.run(
        [
            "docker",
            "exec",
            "--user",
            str(os.getuid()),
            "--env",
            f"{ENV_ENGINE_TOKEN}=",
            service.container_id,
            "python",
            "-I",
            "-c",
            setup + script,
            json.dumps(options),
        ],
        check=True,
    )


def prepare_lab_images(release_ref: str, root: Path) -> None:
    """Run once per CI shard, before admitting trials based on remaining disk."""
    from nika.benchmark_engine.client import EngineClient

    release = load_release(release_ref, read_tasks=False)
    if release.images.get("required"):
        image = resolve_engine_image(release.manifest["engine"])
        with engine_container(image, run_id="prepare", results_root=root) as service:
            # Pin upstream tags by digest before the native builder sees them.
            client = EngineClient(service.base_url, token=service.token)
            client.list_tasks(release.version, release.split)
            _execute_in_image(
                service,
                'release.manifest.pop("engine", None)\n'
                "preflight_release(release, check_images=True)",
                release_ref=release.version,
                split=release.split,
            )


def _replay_in_image(image: str, result_dir: Path, options: dict) -> None:
    script = """
from nika.workflows.benchmark.run import run_benchmark_from_release
release.manifest.pop("engine", None)
run_benchmark_from_release(**options, release=release, check_images=False)
"""
    with engine_container(image, run_id="replay", results_root=result_dir) as service:
        _execute_in_image(service, script, **options)


def _run_task(
    result_dir: Path,
    release_ref: str,
    split: str,
    task: TaskInfo,
    *,
    agent: str,
    replay_image: str | None = None,
) -> Path:
    options = dict(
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
    try:
        if replay_image is None:
            run_benchmark_from_release(**options)
        else:
            _replay_in_image(replay_image, result_dir, options)
    finally:
        for run_path in (result_dir / "trials").glob("*/run.json"):
            run_meta = json.loads(run_path.read_text())
            assert not (sessions_dir() / f"{run_meta['session_id']}.json").exists()
            if run_meta.get("engine"):
                run_meta = run_meta["engine"]["environment"]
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


def _assert_trial_record(run: dict, task: TaskInfo, *, native: bool) -> None:
    """The frontend's run.json: its own keys on top, the engine's under ``engine``."""
    assert run["ready"] is True
    assert run["scenario_name"] == task.scenario
    assert run["problem_names"] == task.faults
    assert run["task_description"] and run["benchmark_fingerprint"]
    assert run["agent_session_id"] not in (None, "", run["session_id"])
    if native:
        assert run["lab_name"]
        return
    engine = run["engine"]
    assert engine["api_version"] == 1 and engine["release_version"]
    assert engine["environment"]["lab_name"]
    if task.task_id == TOPOLOGY_TASK:
        for node in ("pc_0_0", "leaf_router_0_0", "super_spine_router_0"):
            assert node in run["task_description"]
    # Environment facts live only in the engine's record.
    assert not {"lab_name", "backend", "metadata", "scenario_params"} & set(run)


def _assert_trial(
    trial: Path, task: TaskInfo, *, agent: str, native: bool = False
) -> dict:
    assert is_valid_trial(trial)
    run = json.loads((trial / "run.json").read_text())
    assert run["outcome"] == "success"
    assert run["trial_id"] == f"{task.task_id}__t01"
    _assert_trial_record(run, task, native=native)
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
    assert bool(injected) is bool(submitted) is anomalous
    # rca_f1 rejects missing causes; some failures accept any one of several.
    assert submitted <= injected
    if anomalous:
        from nika.evaluator.scoring import _truth_groups, parse_root_causes

        gt_causes = parse_root_causes(ground_truth)
        assert gt_causes is not None
        gt_groups = _truth_groups(gt_causes, ground_truth["root_causes"])
        assert len(submitted) == len(gt_groups)
        for group in gt_groups:
            group_pairs = {cause.pair_key() for cause in group}
            assert submitted & group_pairs, (submitted, group_pairs)
    events = [
        json.loads(line) for line in (trial / "nika.jsonl").read_text().splitlines()
    ]
    if not native:
        stages = [e["data"] for e in events if e.get("event") == "stage_end"]
        assert {s["stage"] for s in stages} == {
            "setup",
            "prepare",
            "agent",
            "teardown",
            "grade",
        }, stages
        assert all(s["status"] == "ok" for s in stages), stages
    assert {"agent_start", "agent_end"} <= {e.get("event") for e in events}
    presence = [
        event["data"]
        for event in events
        if event.get("event") == "fault_presence_recheck"
    ]
    if native or run["engine"]["release_version"] != "0.1.0":
        phases = {check["phase"] for check in presence}
        assert {"post_inject", "before_cleanup"} <= phases, presence
        assert phases <= {"post_inject", "during_agent", "before_cleanup"}, presence
        # Per specs/benchmark-contracts.md, during_agent runs 2s after
        # agent-ready and is skipped if stop_trial arrives first.
        agent_end = next(
            (e for e in events if e.get("event") == "agent_end"),
            None,
        )
        if (
            agent_end
            and float(agent_end.get("duration_ms") or 0)
            >= (DURING_AGENT_DELAY_SEC + 1.0) * 1000
        ):
            assert "during_agent" in phases, presence
        assert all(
            check["result"] == ("present" if anomalous else "not_applicable")
            for check in presence
        ), presence
    else:
        assert all(check["result"] == "error" for check in presence), presence
        # The frontend's fault_check reads found nothing to log, as for an
        # engine that verifies a failure only at injection.
        validity = detect_trial_validity(trial)
        assert FAULT_ABSENT_AT_CLEANUP not in validity.flags
        assert validity.details.get("fault_presence") == (
            "unverified" if anomalous else None
        )
    calls = [
        json.loads(line)
        for line in (trial / "tool_calls.jsonl").read_text().splitlines()
    ]
    # A timed-out probe is a valid observation of an overloaded service.
    assert calls and all(
        not call["is_error"] or is_tool_timeout(call["output"]) for call in calls
    )
    # Each oracle verdict must have evidence from the trial's diagnosis tools.
    diagnosis_tools = {call["tool"] for call in calls if call["phase"] == "diagnosis"}
    assert diagnosis_tools
    if agent == "mock":
        assert any(call["tool"] == "submit" for call in calls)
        return metrics
    oracle = json.loads((trial / "oracle.json").read_text())
    assert oracle["solved"], oracle
    assert sorted(fault["fault_type"] for fault in oracle["faults"]) == sorted(
        task.faults or ["healthy"]
    )
    for fault in oracle["faults"]:
        evidence = [step for step in fault["steps"] if step["evidence"]]
        assert fault["confirmed"] and evidence, fault
        for step in evidence:
            assert step["passed"] is True, step
            assert step["tool"] in diagnosis_tools, step
    return metrics


def pytest_generate_tests(metafunc):
    if "task" in metafunc.fixturenames:
        metafunc.parametrize("split,task", _engine_cases())


def test_pinned_release_runs_on_engine_container(
    tmp_path: Path, split: str, task: TaskInfo | str
) -> None:
    release_ref = os.environ.get("NIKA_CI_ENGINE_RELEASE", "0.2.0")
    release = load_release(release_ref, split=split, read_tasks=False)
    pin = release.manifest["engine"]
    image = resolve_engine_image(pin)
    if isinstance(task, str):
        listed = pinned_release_tasks(release)
        task = {info.task_id: info for info in listed.tasks}[task]
    # Some 0.1.0 failures have no Oracle playbook in their published engine. The
    # current engine's Oracle confirms a healthy task only from PingMesh telemetry.
    unconfirmed = Path(release_ref).name == "ci-working" and task.faults == ["healthy"]
    agent = "mock" if release.version == "0.1.0" or unconfirmed else "oracle"
    errors = []
    results = {}
    reference = None
    for mode in ("engine", "in_process"):
        if mode == "in_process" and os.environ.get("NIKA_CI_ENGINE_COMPARE") != "1":
            continue
        result_dir = tmp_path / ("run" if mode == "engine" else "in_process")
        result = {"result_dir": str(result_dir), "accepted": False}
        results[mode] = result
        try:
            trial = _run_task(
                result_dir,
                release_ref if mode == "engine" else release.version,
                split,
                task,
                agent=agent,
                replay_image=image if mode == "in_process" else None,
            )
            actual_metrics = _assert_trial(
                trial, task, agent=agent, native=mode == "in_process"
            )
            provenance = json.loads((result_dir / "run.json").read_text())["provenance"]
            assert provenance["engine"]["commit"] == image_label(image, COMMIT_LABEL)
            assert provenance["engine"]["dirty"] is False
            assert provenance["engine"]["api"] == 1
            if mode == "engine":
                from nika.workflows.eval.session import run_eval_metrics

                reference = trial
                run_eval_metrics(result_dir=result_dir)
                assert (
                    json.loads((trial / "eval_metrics.json").read_text())
                    == actual_metrics
                )
                assert provenance["engine"]["tag"] == pin["tag"]
                assert provenance["engine"]["image"] == image_id(image)
                engine_log = (result_dir / "benchmark_engine.log").read_text()
                assert "benchmark engine listening on" in engine_log
                # The deployment log format belongs to each release's engine.
                if Path(release_ref).name == "ci-working":
                    assert "Started network environment" in engine_log
                    assert "Created new" in engine_log
            else:
                assert not provenance["engine"].get("image")
                if reference is not None:
                    assert json.loads(
                        (reference / "ground_truth.json").read_text()
                    ) == json.loads((trial / "ground_truth.json").read_text())
                    metrics = json.loads((reference / "eval_metrics.json").read_text())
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
            try:
                remaining = subprocess.check_output(
                    [
                        "docker",
                        "ps",
                        "-aq",
                        "--filter",
                        f"label={RUN_LABEL}",
                        "--filter",
                        f"volume={result_dir.resolve()}",
                    ],
                    text=True,
                ).strip()
                assert not remaining, f"Engine containers remain: {remaining}"
            except Exception as exc:
                exc.add_note(f"{mode} engine container cleanup check")
                errors.append(exc)
                result["accepted"] = False
                result["cleanup_error"] = f"{type(exc).__name__}: {exc}"
            (tmp_path / "comparison.json").write_text(json.dumps(results, indent=2))
    if errors:
        raise ExceptionGroup("Engine task acceptance failed", errors)


def test_published_release_preserves_device_names(tmp_path: Path) -> None:
    if "topology" not in _fixed_checks():
        pytest.skip("No separate topology deployment on this shard")
    release_ref = "0.1.0"
    listed = pinned_release_tasks(
        load_release(release_ref, split="test", read_tasks=False)
    )
    task = next(task for task in listed.tasks if task.task_id == TOPOLOGY_TASK)
    trial = _run_task(
        tmp_path / "topology-run", release_ref, "test", task, agent="mock"
    )
    _assert_trial(trial, task, agent="mock")


def test_engine_container_preserves_sdn_rest_results_and_errors(tmp_path):
    if "sdn_rest" not in _fixed_checks():
        pytest.skip("Another engine job checks ONOS REST")

    import asyncio
    from uuid import uuid4

    from langchain_core.tools import ToolException
    from langchain_mcp_adapters.client import MultiServerMCPClient

    from nika.agents.mcp_config import MCPServerConfig, engine_gateway
    from nika.benchmark_engine import use_engine
    from nika.benchmark_engine.client import EngineClient
    from nika.benchmark_engine.protocol import GatewayRequest, TrialHandle, TrialRequest
    from nika.utils.session_store import SessionStore
    from tests.support.integration_pipeline import tool_text_list

    results = tmp_path / "sdn-rest"
    results.mkdir()
    # The current CI fixture carries its own healthy control. The release-wide
    # check uses the published SDN control, including for releases without one.
    release_ref = os.environ.get("NIKA_CI_ENGINE_RELEASE", "0.2.0")
    current_engine = Path(release_ref).name == "ci-working"
    if current_engine:
        release = load_release(release_ref, split="dev", read_tasks=False)
    else:
        release = load_release("0.2.0", split="test", read_tasks=False)
    image = resolve_engine_image(release.manifest["engine"])
    with engine_container(image, run_id="sdn-rest", results_root=results) as service:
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
                        for task in engine.list_tasks(
                            release.version, release.split
                        ).tasks
                        if task.scenario == "sdn_l3_clos"
                        and task.topo_size == "m"
                        and task.faults == ["healthy"]
                    ),
                    release=release.version,
                    split=release.split,
                    session_id=handle.session_id,
                    trial_dir=handle.trial_dir,
                    result_dir=str(results),
                )
            )
            task = engine.begin(handle)
            runtime = runtime_for_session(SessionStore().get_session(handle.session_id))
            with (
                use_engine(engine),
                engine_gateway(handle.session_id, handle.trial_dir, GatewayRequest()),
            ):
                if task.scheduled:
                    engine.schedule_operation(handle, "start")
                    engine.schedule_operation(handle, "agent-ready")
                config = MCPServerConfig(session_id=handle.session_id).load_http_config(
                    ["kathara_sdn_mcp_server"]
                )

                async def inspect():
                    client = MultiServerMCPClient(
                        connections=config, handle_tool_errors=False
                    )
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
                    invalid = {"path": "/onos/v1/nonexistent-nika-test-endpoint"}
                    if current_engine:
                        with pytest.raises(ToolException, match="HTTP 404") as error:
                            await tool.ainvoke(invalid)
                        failure = str(error.value)
                    else:
                        # The published ONOS tool returns the controller's JSON body.
                        raw = await tool.ainvoke(invalid)
                        reply = json.loads("\n".join(tool_text_list(raw)))
                        assert reply["path"] == invalid["path"]
                        failure = reply["body"]
                        assert failure == {"code": 404, "message": "HTTP 404 Not Found"}
                    return {
                        "inventory": inventory,
                        "filtered": filtered,
                        "error": failure,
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
