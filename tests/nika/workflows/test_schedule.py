"""Contracts for scheduled task identity, validation, and final diagnosis."""

from __future__ import annotations

import json
import threading
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from nika.release.load_config import (
    load_benchmark_yaml,
    normalize_benchmark_row,
)
from nika.schedule import Schedule, normalize_schedule, schedule_for_task
from nika.task_identity import (
    benchmark_row_fingerprint,
    task_id_for_row,
)
from nika.workflows.benchmark.trials import has_valid_submission

pytestmark = pytest.mark.contract


@pytest.mark.parametrize(
    "failures", [["healthy"], ["link_down"], ["link_down", "dns_record_error"]]
)
def test_runtime_defaults_keep_authored_task_identity(failures):
    inject = {
        "link_down": {"host_name": "client_1_1", "intf_name": "eth0"},
        "dns_record_error": {
            "host_name": "web_1",
            "target_domain": "pod0",
            "target_website": "web0",
        },
    }
    row = normalize_benchmark_row(
        {
            "scenario": "dc_clos",
            "topo_size": "s",
            "failures": failures,
            "inject": inject.get(failures[0], {}) if len(failures) == 1 else inject,
        }
    )
    original = deepcopy(row)
    identity = benchmark_row_fingerprint(row)
    plan = schedule_for_task(row)
    assert plan.agent_start is None
    assert plan.static
    assert [e.failure for e in plan.events] == [p for p in failures if p != "healthy"]
    assert all(
        e.at == 0 and e.duration is None and e.repeat is None for e in plan.events
    )
    assert row == original and "schedule" not in row
    assert benchmark_row_fingerprint(row) == identity


@pytest.mark.parametrize("agent_start, waits", [(None, True), (0, False)])
def test_default_agent_start_waits_for_verified_initial_events(
    tmp_path, monkeypatch, agent_start, waits
):
    from nika.execution import schedule as runtime

    session = SimpleNamespace(session_dir=str(tmp_path))
    monkeypatch.setattr(
        runtime,
        "Session",
        lambda: SimpleNamespace(load_running_session=lambda **kw: session),
    )
    plan = Schedule(agent_start=agent_start, events=[{"failure": "link_down", "at": 0}])
    scheduler = runtime.SessionScheduler(f"defaults-{waits}", plan)
    applying, verified, released = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    records, errors = [], []
    monkeypatch.setattr(
        scheduler, "_record", lambda status, *args, **kw: records.append(status)
    )

    def inject(*args):
        applying.set()
        assert verified.wait(5)
        records.append("verified")

    def release():
        try:
            scheduler.wait_agent_start()
            released.set()
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(scheduler, "_execute", inject)
    waiter = threading.Thread(target=release)
    scheduler.start()
    try:
        assert applying.wait(5)
        waiter.start()
        if waits:
            assert not released.wait(0.1)
        else:
            assert released.wait(5)
        verified.set()
        waiter.join(timeout=5)
        assert released.is_set() and not errors
        if waits:
            assert records.index("verified") < records.index("agent_released")
            assert scheduler.complete.is_set()
    finally:
        verified.set()
        waiter.join(timeout=5)
        scheduler.close()


def task():
    return {
        "scenario": "dc_clos",
        "topo_size": "s",
        "schedule": {
            "agent_start": "0s",
            "events": [
                {
                    "failure": "link_down",
                    "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
                    "at": "1m",
                    "duration": "5s",
                    "repeat": {"every": "30s", "count": 2},
                },
                {
                    "failure": "link_down",
                    "inject": {"host_name": "web_1", "intf_name": "eth0"},
                    "at": "0s",
                    "duration": "10s",
                },
            ],
        },
    }


def test_repeated_failure_types_preserve_targets_and_identity(tmp_path):
    raw = task()
    row = normalize_benchmark_row(raw)
    assert row["failures"] == ["link_down"]
    assert [e["inject"]["host_name"] for e in row["schedule"]["events"]] == [
        "client_1_1",
        "web_1",
    ]
    equivalent = deepcopy(raw)
    equivalent["schedule"]["events"][0]["at"] = "60s"
    assert benchmark_row_fingerprint(row) == benchmark_row_fingerprint(
        normalize_benchmark_row(equivalent)
    )
    changed = deepcopy(raw)
    changed["schedule"]["events"][0]["at"] = "61s"
    other = normalize_benchmark_row(changed)
    assert benchmark_row_fingerprint(row) != benchmark_row_fingerprint(other)
    assert task_id_for_row(row) != task_id_for_row(other)
    path = tmp_path / "tasks.yaml"
    path.write_text(json.dumps({"cases": [raw]}))
    assert load_benchmark_yaml(path) == [row]


def test_time_sorting_keeps_authored_instance_indices():
    plan = normalize_schedule(task()["schedule"])
    actions = plan.actions()
    assert [(a.at, a.event_index, a.occurrence_index, a.stopping) for a in actions] == [
        (0, 1, 0, False),
        (10, 1, 0, True),
        (60, 0, 0, False),
        (65, 0, 0, True),
        (90, 0, 1, False),
        (95, 0, 1, True),
    ]
    event = task()["schedule"]["events"][0]
    event.update(at="0s", duration="30s")
    actions = Schedule(agent_start=0, events=[event]).actions()
    assert actions[1].stopping and not actions[2].stopping
    assert actions[1].at == actions[2].at == 30


@pytest.mark.parametrize(
    "patch",
    [
        {"at": True},
        {"at": float("inf")},
        {"at": "-1s"},
        {"duration": "0s"},
        {"id": "manual"},
        {"repeat": {"every": "1s", "count": 2}},
        {"repeat": {"every": "10s"}},
        {"repeat": {"every": "10s", "count": True}},
        {"traffic": "background"},
    ],
)
def test_reject_ambiguous_or_unbounded_schedule(patch):
    raw = task()["schedule"]
    raw["events"][0].update(patch)
    with pytest.raises(ValueError):
        normalize_schedule(raw)


def test_reject_mixed_failure_sources(tmp_path):
    raw = task()
    raw["failure"] = "link_down"
    path = tmp_path / "tasks.yaml"
    path.write_text(json.dumps({"cases": [raw]}))
    with pytest.raises(ValueError, match="inside schedule.events"):
        load_benchmark_yaml(path)


def test_dns_recovery_allows_timed_repetition():
    raw = {
        "agent_start": 0,
        "events": [
            {
                "failure": "dns_record_error",
                "inject": {
                    "host_name": "web_1",
                    "target_domain": "pod0",
                    "target_website": "web0",
                },
                "at": 0,
                "duration": 1,
                "repeat": {"every": 5, "count": 2},
            }
        ],
    }
    plan = normalize_schedule(raw)
    assert [action.at for action in plan.actions()] == [0, 1, 5, 6]


def test_disposable_failure_cannot_be_scheduled_to_recover(monkeypatch):
    from nika.failures import registry
    from nika.failures.base import Failure

    class DisposableFailure(Failure):
        Params = registry.get_failure_class("link_down").Params

    monkeypatch.setattr(registry, "get_failure_class", lambda *_: DisposableFailure)
    raw = task()["schedule"]
    with pytest.raises(ValueError, match="scheduled recovery"):
        normalize_schedule(raw)

    event = raw["events"][1]
    del event["duration"]
    plan = normalize_schedule({"events": [event]})
    assert len(plan.actions()) == 1


@pytest.mark.parametrize("fail_recovery", [False, True])
def test_cleanup_restores_snapshots_in_reverse_injection_order(
    tmp_path, monkeypatch, fail_recovery
):
    from nika.execution import schedule as runtime

    session = SimpleNamespace(session_dir=str(tmp_path))
    monkeypatch.setattr(
        runtime,
        "Session",
        lambda: SimpleNamespace(load_running_session=lambda **kw: session),
    )
    scheduler = runtime.SessionScheduler("cleanup-order", Schedule())
    monkeypatch.setattr(scheduler, "_record", lambda *args, **kw: None)
    state = {"value": "healthy"}
    saved, restored = {}, []
    for key in [(2, 0), (0, 0), (1, 0)]:
        saved[key] = state["value"]
        state["value"] = key
        scheduler._active[key] = None

    def stop(key):
        restored.append(key)
        if fail_recovery and key == (0, 0):
            raise RuntimeError("Restore failed")
        state["value"] = saved[key]
        scheduler._active.pop(key)

    monkeypatch.setattr(scheduler, "_stop", stop)
    if fail_recovery:
        with pytest.raises(runtime.ScheduleError, match="Restore failed"):
            scheduler.close()
        assert restored == [(1, 0), (0, 0)]
        assert state["value"] == (0, 0)
        assert list(scheduler._active) == [(2, 0), (0, 0)]
    else:
        scheduler.close()
        assert restored == [(1, 0), (0, 0), (2, 0)]
        assert state["value"] == "healthy"
        assert not scheduler._active


@pytest.mark.parametrize("fail_pods", [False, True])
def test_scheduled_workloads_share_launch_and_clean_only_task_traffic(
    tmp_path, monkeypatch, fail_pods
):
    from nika.execution import schedule as runtime
    from nika.net_env.base import NetworkEnvBase
    from nika.net_env.utils.k8s_traffic_pods import K8sTrafficPods
    from nika.traffic.profiles import Endpoint, TrafficProfile
    from nika.traffic.workload import BusinessWorkload, WorkloadProcess

    class Environment(K8sTrafficPods, NetworkEnvBase):
        TRAFFIC_POD_IMAGE = "cached"

    env = Environment()
    env.hosts = ["client", "worker"]
    env.kubernetes_nodes = ["worker"]
    env.runtime = Mock()
    env.runtime.exec.return_value = "up"
    env.get_info = Mock(return_value="test")
    business = BusinessWorkload((WorkloadProcess("client", "browser", "browser"),))
    env.business_workload = Mock(side_effect=[business])
    profile = TrafficProfile(pattern="uniform")
    pods = Mock(side_effect=RuntimeError("pod failure") if fail_pods else None)
    monkeypatch.setattr("nika.net_env.utils.k8s_traffic_pods.start_pod_programs", pods)
    monkeypatch.setattr(
        "nika.traffic.profiles.discover_endpoints",
        lambda *a, **kw: [
            Endpoint("client", "10.0.0.1"),
            Endpoint("worker", "10.0.0.2"),
        ],
    )
    session = Mock(session_dir=str(tmp_path), scenario_params={})
    monkeypatch.setattr(
        runtime, "Session", lambda: Mock(load_running_session=lambda **kw: session)
    )
    monkeypatch.setattr("nika.remote.config.is_remote_enabled", lambda: False)
    monkeypatch.setattr(
        "nika.failures.context.init_failure", lambda *_: (env, env.runtime)
    )
    plan = Schedule(events=[{"traffic": "business"}, {"traffic": "background"}])
    scheduler = runtime.SessionScheduler(
        "workloads", plan, traffic=profile.case_value()
    )
    try:
        scheduler.prepare()
        assert not env.runtime.exec.called and not pods.called
        scheduler.start()
        if fail_pods:
            with pytest.raises(runtime.ScheduleError, match="pod failure"):
                scheduler.wait_agent_start()
        else:
            scheduler.wait_agent_start()
    finally:
        scheduler.close()
    scheduler.close()
    assert pods.call_count == 1
    assert {p.node for p in pods.call_args.args[2]} == {"worker"}
    commands = [call.args[1] for call in env.runtime.exec.call_args_list]
    assert sum("kubectl delete namespace backup" in cmd for cmd in commands) == 1
    stops = [cmd for cmd in commands if "pkill" in cmd]
    assert len(stops) == 1 and "backup-agent" in stops[0] and "browser" not in stops[0]
    if not fail_pods:
        records = [
            json.loads(row)
            for row in (tmp_path / "schedule-events.jsonl").read_text().splitlines()
        ]
        applied = {
            row["event_index"]: row for row in records if row["status"] == "applied"
        }
        assert applied[0]["process_count"] == 1
        assert applied[1]["traffic_effective"] == profile.case_value()


def test_incomplete_or_failed_timeline_cannot_score_a_submission(tmp_path):
    (tmp_path / "submission.json").write_text("{}")
    assert has_valid_submission(tmp_path)
    path = tmp_path / "schedule-status.json"
    for state in ({"completed": False}, {"completed": True, "error": "inject failed"}):
        path.write_text(json.dumps(state))
        assert not has_valid_submission(tmp_path)
    path.write_text(json.dumps({"completed": True, "error": None}))
    assert has_valid_submission(tmp_path)


@pytest.mark.parametrize("finish_during_diagnosis", [False, True])
def test_early_report_continues_observation_before_freezing(
    monkeypatch, finish_during_diagnosis
):
    from nika.agents.registry import run_agent

    ready = threading.Event()
    state = SimpleNamespace(complete=ready, revision=0)
    state.observation_revision = lambda: state.revision
    state.raise_if_failed = lambda: None

    def progress(*args):
        state.revision += 1
        ready.set()

    state.wait_for_progress = progress
    host_session_id = "unit-trial"
    monkeypatch.setattr(
        "nika.execution.schedule.scheduler_for", {host_session_id: state}.get
    )
    frozen = []
    monkeypatch.setattr(
        "nika.agents.mcp_config.begin_submission_mcp_phase",
        lambda sid, report: frozen.append((sid, report)) or {},
    )
    prompts = []

    async def diagnose(prompt):
        prompts.append(prompt)
        if finish_during_diagnosis and len(prompts) == 1:
            progress()
        return f"report {len(prompts)}"

    async def submit(report, context):
        assert report == "report 2"

    agent = SimpleNamespace(
        session_id="unit-session", run_diagnosis=diagnose, run_submission=submit
    )
    run_agent(
        agent, "Inspect this network", timeout_sec=10, host_session_id=host_session_id
    )
    assert len(prompts) == 2
    assert prompts[1].startswith("Inspect this network")
    assert "report 1" in prompts[1]
    assert frozen == [(agent.session_id, "report 2")]


def test_materialized_schedule_preserves_identity_and_per_event_truth(tmp_path):
    from nika.workflows.benchmark.migrate import materialize_case, write_cases_yaml

    raw = task()
    materialized = materialize_case(raw)
    assert "failure" not in materialized and "inject" not in materialized
    assert len(materialized["root_causes"]) == 2
    assert all(event["root_causes"] for event in materialized["schedule"]["events"])
    path = tmp_path / "release.yaml"
    write_cases_yaml(path, seed=42, cases=[materialized])
    loaded = load_benchmark_yaml(path)[0]
    assert benchmark_row_fingerprint(loaded) == benchmark_row_fingerprint(
        normalize_benchmark_row(raw)
    )


@pytest.mark.parametrize("finish_during_diagnosis", [False, True])
@pytest.mark.parametrize("budget_stop", [None, 1, 2])
def test_sandbox_keeps_diagnosis_phase_and_budget_during_continuation(
    monkeypatch, tmp_path, finish_during_diagnosis, budget_stop
):
    from agent.runtime.contract import REPORT_FILENAME, TASK_FILENAME
    from nika.agents.sandbox.manager import SandboxManager, SandboxSession

    ready = threading.Event()
    state = SimpleNamespace(complete=ready, revision=0)
    state.observation_revision = lambda: state.revision
    state.raise_if_failed = lambda: None

    def progress(*args):
        state.revision += 1
        ready.set()

    state.wait_for_progress = progress
    monkeypatch.setattr("nika.execution.schedule.scheduler_for", {"unit": state}.get)
    frozen = []
    monkeypatch.setattr(
        "nika.agents.mcp_config.begin_submission_mcp_phase",
        lambda sid, report: frozen.append(report) or {},
    )
    (tmp_path / TASK_FILENAME).write_text(
        json.dumps({"task_description": "Inspect the network"})
    )
    manager = SandboxManager.__new__(SandboxManager)
    manager.backend = SimpleNamespace(
        pull_files=lambda *args: None, push_files=lambda *args: None
    )
    phases, prompts = [], []

    def run_step(**kwargs):
        phases.append(kwargs["phase"])
        if finish_during_diagnosis and len(phases) == 1:
            progress()
        prompts.append(
            json.loads((tmp_path / TASK_FILENAME).read_text())["task_description"]
        )
        (tmp_path / REPORT_FILENAME).write_text(
            json.dumps({"report": f"report {len(phases)}"})
        )
        return len(phases) == budget_stop

    manager._run_step = run_step
    mapper = SimpleNamespace(run=AsyncMock())
    phase_changes = []
    calls = SimpleNamespace(
        set_phase=phase_changes.append,
        max_requests=2,
        last_text=lambda phase: " budget report ",
    )
    sandbox = SandboxSession(
        "unit-sandbox", tmp_path, 0, agent_session_id="opaque", call_log=calls
    )
    run = dict(
        sandbox_session=sandbox,
        stream_output=False,
        timeout_sec=10,
        session=SimpleNamespace(
            session_id="unit",
            session_dir=str(tmp_path),
            task_description="Original session description",
            scenario_name="dc_clos",
        ),
        report_mapper=mapper,
    )
    if budget_stop == 1:
        with pytest.raises(RuntimeError, match="budget exhausted before observation"):
            manager._run_in_sandbox(**run)
        assert phases == ["diagnosis"]
        assert not frozen and not phase_changes
        mapper.run.assert_not_awaited()
        return

    manager._run_in_sandbox(**run)
    assert phases == ["diagnosis", "diagnosis"]
    assert prompts[0] == "Inspect the network"
    assert prompts[1].startswith("Original session description")
    assert "report 1" in prompts[1]
    assert phase_changes == ["submission"]
    expected = "budget report" if budget_stop == 2 else "report 2"
    assert json.loads((tmp_path / REPORT_FILENAME).read_text()) == {"report": expected}
    assert frozen == [expected]
    mapper.run.assert_awaited_once_with(
        expected,
        {},
        session_id="opaque",
        scenario_name="dc_clos",
        trace_dir=str(tmp_path),
        stream_output=False,
    )


def test_cancel_before_start_records_no_elapsed_time(tmp_path, monkeypatch):
    from nika.execution import schedule as runtime

    session = SimpleNamespace(session_dir=str(tmp_path))
    monkeypatch.setattr(
        runtime,
        "Session",
        lambda: SimpleNamespace(load_running_session=lambda **kw: session),
    )
    scheduler = runtime.SessionScheduler(
        "cancel-before-start", Schedule(events=[{"failure": "link_down", "at": 10}])
    )
    scheduler.close()
    rows = [
        json.loads(line)
        for line in (tmp_path / "schedule-events.jsonl").read_text().splitlines()
    ]
    cancelled = [row for row in rows if row["status"] == "cancelled"]
    assert len(cancelled) == 1
    assert cancelled[0]["planned_offset"] == 10
    assert cancelled[0]["elapsed"] is None
    assert cancelled[0]["lateness_sec"] is None
    assert rows[-1]["status"] == "closed" and not rows[-1]["cleanup_errors"]


@pytest.mark.parametrize("repeat", [None, {"every": 10, "count": 2}])
def test_schedule_rejects_faults_that_finish_before_agent_dispatch(repeat):
    event = {"failure": "link_down", "at": 0, "duration": 5}
    if repeat:
        event["repeat"] = repeat
    with pytest.raises(ValueError, match="observable"):
        Schedule(agent_start=20, events=[event])
    assert Schedule(agent_start=0, events=[event])


@pytest.mark.parametrize("timed", [False, True])
def test_scheduled_fault_freezes_healthy_latency_before_mutation(
    tmp_path, monkeypatch, timed
):
    from nika.execution import schedule as runtime
    from nika.execution.fault_inject import PreparedFailure
    from nika.failures.rca import FailureGroundTruth, RootCause, interface_resource
    from nika.service.lab import host_api
    from nika.service.pingmesh import baseline

    now = [100.0]
    mutated = [False]
    monkeypatch.setattr(baseline.time, "time", lambda: now[0])
    baseline.initialize_latency_baseline(str(tmp_path))
    now[0] = 104.0

    def query(_api, *, query, limit):
        assert not mutated[0], "Fault samples must not enter the healthy baseline"
        if query.startswith("pingmesh_endpoint_supported"):
            return [{"node": "a"}, {"node": "b"}]
        return [
            {
                "metric": {"source": "a", "target": "b"},
                "values": [[101, 0.01], [102, 0.02], [103, 0.03]],
            }
        ]

    monkeypatch.setattr(baseline, "prometheus_query_for", query)
    monkeypatch.setattr(host_api, "create_host_api", lambda **_: None)
    meta = {
        "session_dir": str(tmp_path),
        "lab_name": "latency-contract",
        "backend": "kathara",
        "scenario_params": {"telemetry": ["pingmesh"]},
    }
    injection = {}
    session = SimpleNamespace(
        **meta,
        store=SimpleNamespace(
            get_session=lambda _: meta,
            update_failure_injection=lambda sid, index, values: injection.update(
                values
            ),
        ),
    )
    monkeypatch.setattr(
        runtime,
        "Session",
        lambda: SimpleNamespace(load_running_session=lambda **_: session),
    )
    inject_params = {"host_name": "client_1_1", "intf_name": "eth0"}
    row = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "failure": "link_down",
        "inject": inject_params,
    }
    if timed:
        row.pop("failure")
        row.pop("inject")
        row["schedule"] = {
            "agent_start": 0,
            "events": [{"failure": "link_down", "at": 0.01, "inject": inject_params}],
        }
    scheduler = runtime.SessionScheduler(
        "latency-contract", schedule_for_task(normalize_benchmark_row(row))
    )
    env = SimpleNamespace(align_saved_configs=lambda: None)

    def inject():
        window = json.loads((tmp_path / baseline.WINDOW_FILE).read_text())
        assert window["frozen_at"] == 104.0
        assert baseline.read_latency_baseline(str(tmp_path)) == {
            ("a", "b"): 0.02,
            ("b", "a"): None,
        }
        failure.faulty_intf = "eth0"
        mutated[0] = True
        now[0] = 1000.0

    truth = FailureGroundTruth(
        is_anomaly=True,
        root_causes=[
            RootCause(resource=interface_resource("a", "eth0"), fault_type="link_down")
        ],
    )
    failure = SimpleNamespace(
        RECORDED_ATTRS=("faulty_intf",),
        inject_fault=inject,
        verify_fault=lambda: {"verified": True},
        get_ground_truth=lambda: truth,
        recover_fault=lambda: {"verified": True},
        check_runtime_compatible=lambda **_: None,
        net_env=env,
    )
    scheduler.net_env = env
    scheduler._prepared = {(0, 0): PreparedFailure(failure, None)}
    scheduler._failure_ids = {(0, 0): 0}
    monkeypatch.setattr(scheduler, "_write_truth", lambda: None)
    scheduler.start()
    try:
        assert scheduler.complete.wait(5), scheduler.status()
        scheduler.raise_if_failed()
        assert mutated[0]
        assert injection["injection_params"]["faulty_intf"] == "eth0"
        saved = (tmp_path / baseline.BASELINE_FILE).read_bytes()
        assert baseline.capture_latency_baseline(None, str(tmp_path), None) == {
            ("a", "b"): 0.02,
            ("b", "a"): None,
        }
        assert (tmp_path / baseline.BASELINE_FILE).read_bytes() == saved
    finally:
        scheduler.close()


def test_schedule_close_recovers_and_deregisters_despite_journal_oserror(
    tmp_path, monkeypatch
):
    """P0.10: journal OSError during cancellation/close never skips recovery or leaks runner."""
    from nika.execution import schedule as runtime

    session = SimpleNamespace(session_dir=str(tmp_path))
    monkeypatch.setattr(
        runtime,
        "Session",
        lambda: SimpleNamespace(load_running_session=lambda **kw: session),
    )
    sid = "journal-oserror-session"
    plan = Schedule(events=[{"failure": "link_down", "at": 10}])
    scheduler = runtime.SessionScheduler(sid, plan)
    runtime.claim_runner(sid, scheduler)

    recovered: list[tuple[int, int]] = []
    burst = Mock()
    scheduler._active[(0, 0)] = None
    scheduler._bursts[(1, 0)] = burst

    def fake_stop(key):
        recovered.append(key)
        scheduler._active.pop(key)
        return {"verified": True}

    monkeypatch.setattr(scheduler, "_stop", fake_stop)
    monkeypatch.setattr(scheduler, "_record", Mock(side_effect=OSError("disk full")))

    try:
        with pytest.raises(runtime.ScheduleError, match="disk full"):
            scheduler.close()
        assert recovered == [(0, 0)]
        assert not scheduler._active
        burst.stop.assert_called_once()
        assert sid not in runtime._RUNNERS
        assert scheduler._closed is True
    finally:
        runtime.release_runner(sid, scheduler)


def test_schedule_failed_recovery_retains_retryable_state_and_deregisters(
    tmp_path, monkeypatch
):
    """P0.10: failed recovery deregisters runner yet keeps close() retryable."""
    from nika.execution import schedule as runtime

    session = SimpleNamespace(session_dir=str(tmp_path))
    monkeypatch.setattr(
        runtime,
        "Session",
        lambda: SimpleNamespace(load_running_session=lambda **kw: session),
    )
    sid = "retry-recovery-session"
    scheduler = runtime.SessionScheduler(sid, Schedule())
    monkeypatch.setattr(scheduler, "_record", lambda *a, **kw: None)
    runtime.claim_runner(sid, scheduler)
    scheduler._active[(0, 0)] = None
    scheduler._error = runtime.ScheduleError("injection failed")

    attempts = [0]

    def flaky_stop(key):
        attempts[0] += 1
        if attempts[0] == 1:
            raise RuntimeError("transient recover failure")
        scheduler._active.pop(key)
        return {"verified": True}

    monkeypatch.setattr(scheduler, "_stop", flaky_stop)
    try:
        # The cleanup error keeps the reason the schedule failed first.
        with pytest.raises(
            runtime.ScheduleError, match="transient recover failure.*injection failed"
        ):
            scheduler.close()
        # Runner is deregistered even on failure, while unrecovered state stays retryable.
        assert sid not in runtime._RUNNERS
        assert (0, 0) in scheduler._active
        assert scheduler._closed is False

        # Explicit retry recovers the remaining active mutation.
        scheduler.close()
        assert not scheduler._active
        assert scheduler._closed is True
        assert attempts[0] == 2
    finally:
        runtime.release_runner(sid, scheduler)


def test_start_on_cancelled_scheduler_raises_without_registering(tmp_path, monkeypatch):
    """P0.10: start() validates state before registering in _RUNNERS."""
    from nika.execution import schedule as runtime

    session = SimpleNamespace(session_dir=str(tmp_path))
    monkeypatch.setattr(
        runtime,
        "Session",
        lambda: SimpleNamespace(load_running_session=lambda **kw: session),
    )
    sid = "cancelled-start-session"
    scheduler = runtime.SessionScheduler(sid, Schedule())
    scheduler.cancelled.set()
    try:
        with pytest.raises(ValueError, match="already started or closed"):
            scheduler.start()
        assert sid not in runtime._RUNNERS
    finally:
        runtime.release_runner(sid, scheduler)


def test_failed_recovery_journal_continues_reverse_order(tmp_path, monkeypatch):
    from nika.execution import schedule as runtime

    store = Mock()
    store.update_failure_injection.side_effect = [OSError("disk"), None]
    session = SimpleNamespace(session_dir=str(tmp_path), store=store)
    monkeypatch.setattr(
        runtime.Session, "load_running_session", lambda *a, **kw: session
    )
    scheduler = runtime.SessionScheduler("journal", Schedule())
    order = []
    for key in ((0, 0), (1, 0)):
        scheduler._active[key] = None
        scheduler._failure_ids[key] = key[0]
        scheduler._prepared[key] = Mock(recover=lambda key=key: order.append(key))
    monkeypatch.setattr(scheduler, "_record", Mock())
    with pytest.raises(runtime.ScheduleError, match="disk"):
        scheduler.close()
    assert order == [(1, 0), (0, 0)] and not scheduler._active
    scheduler._error = None
    scheduler.cancelled.clear()
    scheduler._record.side_effect = OSError("diagnostic")
    with pytest.raises(OSError):
        scheduler._fail(RuntimeError())
    assert scheduler.cancelled.is_set()


def test_strict_scheduler_factory_checks_before_construction(monkeypatch):
    from nika.execution import schedule_owner as owners

    factory = Mock()
    monkeypatch.setattr(owners, "_SESSION_ID_RESOLVER", lambda _: "real")
    runner = owners.register_runner("real", factory)
    try:
        with pytest.raises(ValueError):
            owners.register_runner("real", factory)
        assert (
            owners.exact_runner("opaque") is None
            and owners.scheduler_for("opaque") is runner
        )
        owners.release_runner("real", Mock())
        assert owners.exact_runner("real") is runner
        factory.assert_called_once()
    finally:
        owners.release_runner("real", runner)
