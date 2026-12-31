"""Shared helpers for benchmark trial tests."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from nika.utils.session_store import SessionStore
from nika.workflows.benchmark.trials import Trial

ROW_A = {
    "scenario": "dc_clos",
    "failure": "link_down",
    "topo_size": "s",
    "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
}
ROW_B = {
    "scenario": "dc_clos",
    "failure": "link_flap",
    "topo_size": "s",
    "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
}


def cleanup_benchmark_sessions(
    root: Path, *, trial_ids: set[str] | None = None
) -> None:
    """Close this test's trials, including workers interrupted before run.json."""
    from nika.workflows.benchmark.resume import (
        cleanup_benchmark_session,
        trial_slot_record,
    )
    from nika.workflows.benchmark.run import cleanup_benchmark_interrupt
    from nika.workflows.benchmark.trials import store_session_id_for_trial

    root = root.resolve()
    store = SessionStore()

    # A worker can die after writing its runtime file but before indexing it.
    slots = {}
    trials = root / "trials"
    if trials.is_dir() and not trials.is_symlink():
        for slot in trials.iterdir():
            if trial_ids is not None and slot.name not in trial_ids:
                continue
            if slot.is_symlink() or not slot.is_dir():
                continue
            sid = store_session_id_for_trial(slot.name, root)
            assert sid
            slots[sid] = slot
            if store.is_running(sid) and trial_slot_record(slot) == {}:
                # Resume verifies the launcher nonce under both leases.
                cleanup_benchmark_session(sid, slot, expected_record={})
    cleanup_benchmark_interrupt(root, trial_ids=trial_ids)
    remaining = {sid: slot for sid, slot in slots.items() if store.is_running(sid)}
    remaining.update(
        (row["session_id"], slot)
        for row in store.list_running_sessions()
        if (path := row.get("session_dir"))
        and (slot := Path(path).resolve()).is_relative_to(root)
    )
    assert not remaining, f"running sessions under {root} after cleanup: {remaining}"


def write_valid_trial(
    path: Path,
    *,
    outcome: str = "success",
    session_id: str | None = None,
    fingerprint: str | None = None,
) -> None:
    path.mkdir(parents=True, exist_ok=True)
    sid = session_id or path.name
    run_meta = {
        "session_id": sid,
        "status": "finished",
        "outcome": outcome,
        "benchmark_fingerprint": fingerprint or "fp",
    }
    (path / "run.json").write_text(json.dumps(run_meta), encoding="utf-8")
    (path / "ground_truth.json").write_text("{}", encoding="utf-8")
    (path / "messages.jsonl").write_text("", encoding="utf-8")
    (path / "eval_metrics.json").write_text("{}", encoding="utf-8")
    if outcome == "success":
        (path / "submission.json").write_text("{}", encoding="utf-8")


def write_agent_started(path: Path) -> None:
    """Session evidence that the agent got a turn (so failures are counted)."""
    path.mkdir(parents=True, exist_ok=True)
    ts = "2026-09-23T22:00:00+00:00"
    with (path / "nika.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"timestamp": ts, "event": "agent_start"}) + "\n")
    with (path / "messages.jsonl").open("a", encoding="utf-8") as handle:
        for event in ("llm_start", "llm_end"):
            handle.write(json.dumps({"timestamp": ts, "event": event}) + "\n")


def finalize_ready_timeout(
    trial,
    result_dir: Path,
    error: RuntimeError,
    *,
    agent_start: dict,
    message: dict,
    **session,
) -> Path:
    """Seed one agent turn and finalize through the parent after its worker died."""
    from nika.workflows.benchmark.trial_execution import finalize_timed_out_trial
    from nika.workflows.benchmark.trials import trial_dir

    path = trial_dir(result_dir, trial.case_key, trial.trial_index)
    path.mkdir(parents=True, exist_ok=True)
    run = dict(session_id=trial.trial_id, status="running", ready=True, **session)
    (path / "run.json").write_text(json.dumps(run), encoding="utf-8")
    (path / "ground_truth.json").write_text("{}", encoding="utf-8")
    (path / "nika.jsonl").write_text(json.dumps(agent_start) + "\n", encoding="utf-8")
    (path / "messages.jsonl").write_text(json.dumps(message) + "\n", encoding="utf-8")
    with (
        patch("nika.benchmark_engine.engine.close_session"),
        patch(
            "nika.benchmark_engine.engine.grade_trial",
            side_effect=RuntimeError("no closed session"),
        ),
        patch(
            "nika.workflows.benchmark.trial_execution.Session.load_closed_session",
            side_effect=FileNotFoundError("gone"),
        ),
    ):
        finalize_timed_out_trial(trial, result_dir=str(result_dir), error=error)
    return path


def kill_worker_during_tool(*, trial, result_dir, **_kwargs):
    """Spawn target for a real SIGKILL without importing the test runner."""
    import os
    import signal

    from nika.workflows.benchmark.trials import trial_dir

    path = trial_dir(Path(result_dir), trial.case_key, trial.trial_index)
    prior_crash = Path(result_dir) / "worker-crashes" / f"{path.name}.json"
    last_error = f"tool stream closed unexpectedly (retry={prior_crash.exists()})"
    path.mkdir(parents=True)
    (path / "run.json").write_text(
        json.dumps({"session_id": trial.trial_id, "status": "running", "ready": True}),
        encoding="utf-8",
    )
    (path / "ground_truth.json").write_text("{}", encoding="utf-8")
    from nika.workflows.benchmark.attempt import publish_claim

    publish_claim(_kwargs["attempt_claim"], {"session_id": trial.trial_id})
    stage = {"stage": "agent", "span_id": "s1", "trial_id": trial.trial_id}
    (path / "nika.jsonl").write_bytes(
        b'{"event":"agent_start"}\n'
        + json.dumps({"event": "stage_start", "data": stage}).encode()
        + b"\n"
        + json.dumps({"level": "ERROR", "message": last_error}).encode()
        + b'\n{"message":"\xe2'
    )
    (path / "messages.jsonl").write_text('{"event":"tool_start"}\n', encoding="utf-8")
    os.kill(os.getpid(), signal.SIGKILL)


def run_offline_trial(
    tmp_path: Path, agent: Callable[[Path], None]
) -> tuple[str, Path]:
    """Run the real trial lifecycle with a local session and a scripted agent."""
    from nika.benchmark_engine.protocol import AgentTask
    from nika.utils.session import Session
    from nika.workflows.benchmark.trial_execution import run_single_case
    from nika.workflows.benchmark.trials import expand_trials, trial_dir

    result_dir = tmp_path / "run"
    (trial,) = expand_trials([ROW_A], n_trials=1)
    path = trial_dir(result_dir, trial.case_key, trial.trial_index)
    store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")

    def start(scenario, size, *, session_id, session_dir, **kwargs):
        assert Path(session_dir) == path
        Session().init_session(
            session_id=session_id,
            session_dir=session_dir,
            scenario_name=scenario,
            lab_name="lab",
            scenario_topo_size=size,
        )
        return session_id

    def begin(handle):
        assert Path(store.get_session(handle.session_id)["session_dir"]) == path
        truth = {
            "is_anomaly": True,
            "root_causes": [
                {"resource_id": "node/pc1", "fault_type": ROW_A["failure"]}
            ],
            "failure_domain": "link_interface",
        }
        (path / "ground_truth.json").write_text(json.dumps(truth), encoding="utf-8")
        return AgentTask(task_description="Diagnose the network.")

    with (
        patch("nika.utils.session.SessionStore", return_value=store),
        patch("nika.benchmark_engine.engine.start_net_env", side_effect=start),
        patch("nika.benchmark_engine.engine.BenchmarkEngine.begin", side_effect=begin),
        patch(
            "nika.benchmark_engine.engine.close_session",
            side_effect=lambda session_id, status, **_: store.delete_session(
                session_id, status=status
            ),
        ),
        patch(
            "nika.workflows.benchmark.trial_execution.start_agent",
            side_effect=lambda **kwargs: agent(path),
        ),
    ):
        return run_single_case(
            row=ROW_A,
            agent_type="mock",
            llm_provider=None,
            model="mock-v1",
            max_steps=None,
            result_dir=str(result_dir),
            trial_id=trial.trial_id,
            trial_index=trial.trial_index,
            case_key=trial.case_key,
        )


def mini_cases_yaml(path: Path, rows: list[dict] | None = None) -> Path:
    payload = {"seed": 42, "cases": rows or [ROW_A, ROW_B]}
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return path


@contextmanager
def published_engine(release) -> Iterator[Mock]:
    """Serve the frozen catalog at the client boundary for offline frontend tests."""
    from nika.benchmark_engine.client import EngineClient
    from nika.benchmark_engine.protocol import EngineDescription, TaskList
    from nika.benchmark_engine.tasks import task_info

    fixture = Path(__file__).parents[1] / "fixtures/benchmark/release_tasks.json"
    frozen = json.loads(fixture.read_text())[f"{release.version}/{release.split}"]
    pin = release.manifest["engine"]
    client = Mock(spec=EngineClient)
    hashes = {
        meta["cases_file"]: hashlib.sha256(
            (release.root / meta["cases_file"]).read_bytes()
        ).hexdigest()
        for meta in release.splits.values()
    }
    client.describe.return_value = EngineDescription(
        api_versions=[pin["api"]["version"]],
        release_id=release.id,
        release_version=release.version,
        engine_commit=pin["tag"],
        task_file_sha256=hashes,
    )
    client.list_tasks.return_value = TaskList(
        release=release.version,
        split=release.split,
        task_file_sha256=hashes[release.splits[release.split]["cases_file"]],
        tasks=[
            task_info(row).model_copy(
                update={
                    "task_id": identity["task_id"],
                    "resource_class": identity["resource_class"],
                }
            )
            for row, identity in zip(release.cases, frozen, strict=True)
        ],
    )
    with patch(
        "nika.workflows.benchmark.engine_lifecycle.release_engine_client",
        return_value=nullcontext((client, "sha256:" + "a" * 64)),
    ) as connect:
        yield client
    assert connect.call_args.args == (pin,)
    client.describe.assert_called_with(release.version)
    client.list_tasks.assert_called_with(release.version, release.split)


def kathara_lab_resources(lab_name: str) -> set[str]:
    """Find the engine lab's Docker resources across Kathara user namespaces."""
    from Kathara.utils import generate_urlsafe_hash

    label = f"label=lab_hash={generate_urlsafe_hash(lab_name)}"
    return {
        item
        for command in (["docker", "ps", "-aq"], ["docker", "network", "ls", "-q"])
        for item in subprocess.check_output(
            [*command, "--filter", label], text=True
        ).splitlines()
    }


def batch_trial(
    *,
    scenario: str = "dc_clos",
    trial_index: int = 1,
    case_index: int = 0,
    case_key: str | None = None,
) -> Trial:
    row = {"scenario": scenario, "failure": "x", "inject": {}}
    key = case_key or f"{scenario}__x"
    return Trial(
        case_index=case_index,
        trial_index=trial_index,
        row=row,
        case_key=key,
        trial_id=f"{key}__t{trial_index:02d}",
    )


def run_batch(
    root,
    size=2,
    *,
    trials=None,
    workers=2,
    heavy_limit=1,
    continue_on_error=False,
    endpoint_guard=None,
    on_trial_finished=None,
):
    """Run the real scheduler with local trial slots and no worker timeout."""
    from nika.workflows.benchmark.batch_scheduler import run_trials_batch

    return run_trials_batch(
        trials
        if trials is not None
        else [batch_trial(trial_index=i + 1) for i in range(size)],
        continue_on_error=continue_on_error,
        case_timeout=0,
        agent_type="mock",
        llm_provider="custom",
        model="test",
        max_steps=None,
        result_dir=str(root),
        session_tag=None,
        release_meta=None,
        max_workers=workers,
        heavy_batch_size=heavy_limit,
        endpoint_guard=endpoint_guard,
        on_trial_finished=on_trial_finished,
    )
