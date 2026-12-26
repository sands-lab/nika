"""Unit tests for the session viewer."""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from nika.inspect import serve
from nika.inspect.catalog import (
    delete_session_result,
    discover_sessions,
    list_sessions,
)
from nika.inspect.server import create_inspect_app
from nika.inspect.store import summarize_session_dir
from tests.nika.inspect.artifacts import (
    claude_reply,
    trace_row,
    write_json,
    write_jsonl,
)

pytestmark = pytest.mark.unit


def _session(
    path: Path, session_id: str | None = None, *, status: str = "finished", **fields
) -> Path:
    path.mkdir(parents=True)
    write_json(
        path / "run.json",
        {"session_id": session_id or path.name, "status": status, **fields},
    )
    return path


@pytest.fixture
def client(tmp_path):
    with TestClient(create_inspect_app(results_root=tmp_path)) as api:
        yield api


@pytest.fixture
def results_with_sessions(tmp_path: Path) -> Path:
    finished = _session(
        tmp_path / "20260101-120000-abc123",
        scenario_name="dc_clos",
        scenario_topo_size="s",
        agent_type="byo.langgraph",
        model="gpt-test",
        start_time="2026-01-01T12:00:00",
        end_time="2026-01-01T12:05:00",
        problem_names=["link_down"],
        failure_domain="link",
        outcome="success",
    )
    write_jsonl(
        finished / "nika.jsonl",
        [
            trace_row(5, "env_start", message="Lab deployed"),
            trace_row(8, "failure_injected", message="Injected link_down"),
            trace_row(9, "agent_start", message="Agent started"),
            trace_row(35, "eval_metrics_saved", message="Metrics written"),
        ],
    )
    ping = {
        "phase": "diagnosis",
        "tool": {"name": "ping"},
        "input": '{"host": "pc2"}',
        "tool_call_id": "call_1",
    }
    write_jsonl(
        finished / "messages.jsonl",
        [
            trace_row(10, "agent_start", phase="diagnosis"),
            trace_row(12, "tool_start", **ping),
            trace_row(14, "tool_end", **ping, output="100% packet loss"),
            trace_row(
                34, "diagnosis_frozen", phase="submission", report={"root_causes": []}
            ),
        ],
    )
    answer = {
        "is_anomaly": True,
        "root_causes": [{"resource_id": "link/s1/eth1", "fault_type": "link_down"}],
    }
    for name in ("ground_truth.json", "submission.json"):
        write_json(finished / name, answer)
    write_json(
        finished / "eval_metrics.json",
        {
            "detection_score": 1.0,
            "rca_f1": 1.0,
            "localization_f1": 1.0,
            "steps": 3,
            "tool_calls": 1,
        },
    )

    running = _session(
        tmp_path / "20260101-130000-run999",
        status="running",
        scenario_name="campus",
        agent_type="cli.codex",
        start_time="2026-01-01T13:00:00",
    )
    write_jsonl(
        running / "nika.jsonl",
        [dict(timestamp="2026-01-01T13:00:01", event="env_start", message="deploying")],
    )
    return tmp_path


class TestCatalog:
    def test_list_filters_status_and_scenario(
        self, results_with_sessions: Path
    ) -> None:
        all_sessions = list_sessions(results_root=results_with_sessions, status="all")
        assert len(all_sessions) == 2

        finished = list_sessions(results_root=results_with_sessions, status="finished")
        assert len(finished) == 1
        assert finished[0].session_id == "20260101-120000-abc123"
        assert finished[0].rca_f1 == 1.0
        assert finished[0].artifacts.messages is True

        filtered = list_sessions(
            results_root=results_with_sessions, status="all", scenario="campus"
        )
        [running] = filtered
        assert running.status == "running"
        assert running.is_benchmark is False
        assert running.rca_match is None

    def test_discover_skips_session_with_invalid_metrics(
        self, client, tmp_path: Path
    ) -> None:
        _session(tmp_path / "good", status="running")
        for index, value in enumerate(({"nested": True}, "NaN", "-Infinity")):
            bad = _session(tmp_path / f"bad-{index}")
            write_json(bad / "eval_metrics.json", {"rca_f1": value})
        items = discover_sessions(results_root=tmp_path)
        assert [s.session_id for s in items] == ["good"]
        assert client.get("/api/sessions/bad-1").status_code == 404

    def test_steps_count_diagnosis_model_replies(self, tmp_path: Path) -> None:
        thinking = {"type": "thinking", "thinking": ""}
        text = {"type": "text", "text": "Checking r1."}
        ping = {"type": "tool_use", "id": "t1", "name": "ping", "input": {}}
        write_json(tmp_path / "run.json", {"session_id": "s", "status": "finished"})
        # Claude Code logs each block of a reply as its own row.
        write_jsonl(
            tmp_path / "messages.jsonl",
            [
                claude_reply(0, "m1", thinking),
                claude_reply(0, "m1", text),
                claude_reply(0, "m1", ping, {**ping, "id": "t2"}),
                claude_reply(0, "m2", text),
                # A sub-agent's reply is outside the agent's step budget.
                claude_reply(0, "s1", ping, parent="t1"),
                {"phase": "diagnosis", "event": "result", "claude_event": {}},
                claude_reply(0, "m3", text, phase="submission"),
            ],
        )
        assert summarize_session_dir(tmp_path).steps == 2

        # Other agents log a start and an end per model call.
        write_jsonl(
            tmp_path / "messages.jsonl",
            [
                {"phase": "diagnosis", "event": "llm_start"},
                {"phase": "diagnosis", "event": "llm_retry"},
                {"phase": "diagnosis", "event": "llm_end"},
                {"phase": "diagnosis", "event": "llm_start"},
                {"phase": "diagnosis", "event": "llm_end"},
                {"phase": "submission", "event": "llm_start"},
                {"phase": "submission", "event": "llm_end"},
            ],
        )
        assert summarize_session_dir(tmp_path).steps == 2

        model_calls = tmp_path / "model_calls.jsonl"
        model_calls.touch()
        assert summarize_session_dir(tmp_path).steps == 0
        write_jsonl(
            model_calls,
            [
                {"phase": "diagnosis", "status": 200, "llm_request": True}
                for _ in range(3)
            ]
            + [{"phase": "submission", "status": 200, "llm_request": True}],
        )
        assert summarize_session_dir(tmp_path).steps == 3
        with model_calls.open("ab") as handle:
            handle.write(b'{"response":"\xe2')
        assert summarize_session_dir(tmp_path).steps == 3
        with model_calls.open("ab") as handle:
            handle.write(b"\n")
        assert summarize_session_dir(tmp_path).steps is None

    def test_rca_match_counts_found_expected_and_wrong_pairs(
        self, tmp_path: Path
    ) -> None:
        def rc(resource_id: str, fault_type: str) -> dict:
            return {"resource_id": resource_id, "fault_type": fault_type}

        write_json(tmp_path / "run.json", {"session_id": "s", "status": "finished"})
        write_json(
            tmp_path / "ground_truth.json",
            {
                "root_causes": [
                    rc("link/s1/eth1", "link_down"),
                    rc("node/r1", "cpu_hog"),
                ]
            },
        )
        # Right resource with the wrong fault type is a wrong guess, not a match.
        write_json(
            tmp_path / "submission.json",
            {
                "root_causes": [
                    rc("link/s1/eth1", "link_down"),
                    rc("node/r1", "mem_leak"),
                    rc("node/r2", "cpu_hog"),
                ]
            },
        )
        write_json(tmp_path / "eval_metrics.json", {"rca_f1": 0.4})

        match = summarize_session_dir(tmp_path).rca_match

        assert (match.found, match.expected, match.wrong) == (1, 2, 2)

    def test_summarize_aborted_and_error_status(self, tmp_path: Path) -> None:
        for sid, status, expected in [
            ("aborted", "aborted", "aborted"),
            ("errored", "error", "error"),
            ("interrupted", "interrupted", "aborted"),
        ]:
            folder = _session(
                tmp_path / sid, status=status, end_time="2026-01-01T12:00:00"
            )
            assert summarize_session_dir(folder).status == expected
        assert {
            s.session_id for s in list_sessions(results_root=tmp_path, status="aborted")
        } == {
            "aborted",
            "interrupted",
        }
        assert [
            s.session_id for s in list_sessions(results_root=tmp_path, status="error")
        ] == ["errored"]

    def test_running_session_stage_follows_pipeline(self, tmp_path: Path) -> None:
        session = _session(tmp_path / "live", status="running")
        nika: list[dict] = [{"event": "env_verify_progress"}]
        agent: list[dict] = []

        def stage() -> str | None:
            write_jsonl(session / "nika.jsonl", nika)
            if agent:
                write_jsonl(session / "messages.jsonl", agent)
            return summarize_session_dir(session).stage

        assert stage() == "deploy"
        nika += [{"event": "env_start"}, {"event": "failure_injected"}]
        assert stage() == "inject"
        nika.append({"event": "agent_start"})
        assert stage() == "agent: starting"
        agent += [
            {"event": "agent_start", "phase": "diagnosis"},
            {"event": "subprocess_start", "phase": "diagnosis"},
        ]
        assert stage() == "agent: diagnosis (starting)"
        agent.append({"event": ["bad"]})
        assert stage() == "agent: diagnosis (starting)"
        agent.append({"event": "assistant", "phase": "diagnosis", "text": "a\u2028b"})
        assert stage() == "agent: diagnosis"
        nika += [{"event": "agent_end"}, {"event": "env_stop"}]
        assert stage() == "teardown"

        write_json(
            session / "run.json", {"session_id": session.name, "status": "finished"}
        )
        assert summarize_session_dir(session).stage is None

    def test_deploy_failure_start_time_falls_back_to_created_at(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failed = _session(
            tmp_path / "deploy-failed",
            status="error",
            created_at="2026-01-01T12:00:00+00:00",
            end_time="2026-01-01T14:00:30",
        )

        # end_time is naive server-local; created_at is UTC. Both reach the
        # browser with the server offset so other time zones read them right.
        monkeypatch.setenv("TZ", "Europe/Helsinki")
        time.tzset()
        try:
            summary = summarize_session_dir(failed)
            assert summary.start_time == "2026-01-01T14:00:00+02:00"
            assert summary.end_time == "2026-01-01T14:00:30+02:00"
        finally:
            monkeypatch.undo()
            time.tzset()

    def test_benchmark_trial_enrichment(self, tmp_path: Path) -> None:
        run_root = tmp_path / "bench-demo-run"
        trial = run_root / "trials" / "dc_clos__link_down__s__t01"
        run_root.mkdir()
        write_json(
            run_root / "run.json",
            {
                "run_id": "job-abc",
                "benchmark_id": "nika-pilot",
                "version": "0.2.0",
                "split": "dev",
                "official": False,
                "n_trials": 2,
                "agent_type": "byo.langgraph",
                "model": "gpt-test",
                "scoring": {"id": "rca_f1"},
            },
        )
        inject = {"host_name": "leaf0", "intf_name": "eth1"}
        _session(
            trial,
            case_key="dc_clos__link_down__s",
            trial_id=trial.name,
            trial_index=1,
            scenario_name="dc_clos",
            agent_type="byo.langgraph",
            model="gpt-test",
            start_time="2026-01-01T12:00:00",
            end_time="2026-01-01T12:05:00",
            problem_names=["link_down"],
            benchmark_fingerprint=json.dumps(
                {"scenario": "dc_clos", "problem": "link_down", "inject": inject}
            ),
        )
        summary = summarize_session_dir(trial)
        assert summary is not None
        assert summary.is_benchmark is True
        assert summary.inject_params == inject
        assert summary.benchmark_id == "nika-pilot"
        assert summary.benchmark_version == "0.2.0"
        assert summary.benchmark_split == "dev"
        assert summary.benchmark_run_id == "job-abc"
        assert summary.benchmark_label == "nika-pilot@0.2.0"
        assert summary.trial_index == 1

        from nika.inspect.catalog import aggregate_benchmark_runs

        runs = aggregate_benchmark_runs([summary])
        assert len(runs) == 1
        assert runs[0].label == "nika-pilot@0.2.0"
        assert runs[0].session_count == 1

    def test_healthy_baseline_uses_shared_failure_label(self, tmp_path: Path) -> None:
        trial = _session(
            tmp_path / "bench-run" / "trials" / "dc_clos__healthy__s__t01",
            case_key="dc_clos__healthy__s",
            trial_index=1,
            scenario_name="dc_clos",
            scenario_topo_size="s",
            problem_names=["healthy"],
            start_time="2026-01-01T12:00:00",
            end_time="2026-01-01T12:05:00",
        )
        summary = summarize_session_dir(trial)
        assert summary is not None
        assert summary.failure_names == ["healthy"]
        assert summary.scenario_name == "dc_clos"


def test_progress_filters_corrupt_runs_status_and_paths(tmp_path, monkeypatch):
    from nika.inspect.live_progress import list_benchmark_progress
    from nika.metrics.run_progress import write_progress

    runs_dir = tmp_path / "benchmark_runs"
    job = tmp_path / "results" / "job-a"
    job.mkdir(parents=True)
    write_progress(
        "run-live",
        result_dir=job,
        status="running",
        total_trials=10,
        completed_trials=2,
        pending_trials=8,
        benchmark_id="nika-bench",
        version="0.2.0",
        agent_type="byo.langgraph",
        model="test-model",
        runs_dir=runs_dir,
    )
    write_progress(
        "run-done",
        result_dir=tmp_path / "results" / "job-b",
        status="finished",
        total_trials=3,
        completed_trials=3,
        pending_trials=0,
        runs_dir=runs_dir,
    )
    (runs_dir / "broken.json").write_text("{not-json", encoding="utf-8")
    (runs_dir / "empty.json").write_text("{}\n", encoding="utf-8")

    running = list_benchmark_progress(runs_dir=runs_dir, status="running")
    assert len(running) == 1
    assert running[0].run_id == "run-live"
    assert running[0].completed_trials == 2
    assert running[0].benchmark_id == "nika-bench"

    all_runs = list_benchmark_progress(runs_dir=runs_dir, status=None)
    assert {r.run_id for r in all_runs} == {"run-live", "run-done"}

    monkeypatch.setattr(
        "nika.inspect.live_progress.benchmark_runs_dir", lambda: runs_dir
    )

    client = TestClient(create_inspect_app(results_root=job))
    resp = client.get("/api/benchmark-progress")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert body["runs"][0]["run_id"] == "run-live"
    assert body["runs"][0]["completed_trials"] == 2

    for under in (job, job / "trials", job.parent):
        result = client.get("/api/benchmark-progress", params={"under": str(under)})
        assert result.json()["total"] == 1

    # Unrelated under path → empty
    other = tmp_path / "other"
    other.mkdir()
    empty = client.get(
        "/api/benchmark-progress", params={"under": str(other.resolve())}
    )
    assert empty.status_code == 200
    assert empty.json()["total"] == 0


class TestDeleteSessionResult:
    def test_deletes_session(self, tmp_path: Path) -> None:
        root = tmp_path / "results"
        trial = _session(root / "trials" / "case__t01")
        (trial / "messages.jsonl").write_text("{}\n", encoding="utf-8")
        deleted = delete_session_result(trial, results_root=root)
        assert deleted == trial.resolve()
        assert not trial.exists()

    def test_refuses_running_sessions_and_paths_outside_results(self, tmp_path):
        root = tmp_path / "results"
        live = _session(root / "sess", status="running")
        outside = _session(tmp_path / "outside", "x")
        for path, reason in [(live, "running"), (outside, "outside")]:
            with pytest.raises(ValueError, match=reason):
                delete_session_result(path, results_root=root)
            assert path.is_dir()

    def test_api_delete(self, client, tmp_path: Path) -> None:
        trial = _session(
            tmp_path / "done",
            scenario_name="dc_clos",
            start_time="2026-01-01T12:00:00",
            end_time="2026-01-01T12:05:00",
        )
        resp = client.delete("/api/sessions/done")
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
        assert not trial.exists()
        missing = client.get("/api/sessions/done")
        assert missing.status_code == 404


def test_viewer_navigation_from_session_list_to_artifacts(
    results_with_sessions, client
):

    def get(path, **params):
        response = client.get(f"/api/{path}", params=params)
        assert response.status_code == 200, path
        return response.json()

    assert get("health")["status"] == "ok"
    roots = get("roots")
    assert roots["base_root"] == str(results_with_sessions.resolve())
    assert roots["selected_root"] == "."
    assert any(r["id"] == "." for r in roots["roots"])
    browse = get("browse")
    assert browse["path"] == str(results_with_sessions.resolve())
    assert isinstance(browse["entries"], list)
    listed = get("sessions")
    assert listed["total"] == 2
    assert listed["facets"]["problems"] == ["link_down"]
    [summary] = get("sessions", problem="link_down")["sessions"]
    assert summary["problem_names"] == ["link_down"]
    assert "failure_names" not in summary
    sid = "20260101-120000-abc123"
    session = f"sessions/{sid}"
    detail = get(session)
    assert detail["scenario_name"] == "dc_clos"
    assert detail["problem_names"] == summary["problem_names"]
    assert "failure_names" not in detail
    events = get(f"{session}/timeline")["events"]
    titles = [event["event"] for event in events]
    assert titles[0] == "env_start"
    assert titles.index("failure_injected") < titles.index("tool_start")
    for route, source in (("messages", "agent"), ("nika", "nika")):
        assert get(f"{session}/{route}", source="ignored")["events"] == [
            event for event in events if event["source"] == source
        ]
    # Search covers both full traces but excludes the answer key.
    for term, expected in [
        ("PC2", ["agent-1", "agent-2"]),
        ("lab deployed", ["nika-0"]),
        ("s1/eth1", []),
    ]:
        assert get(f"{session}/search", q=term)["event_ids"] == expected
    scores = get(f"{session}/scores")
    assert scores["eval_metrics"]["rca_f1"] == 1.0
    assert scores["ground_truth"]["is_anomaly"] is True
    assert scores["submission"]["is_anomaly"] is True
    assert get(f"{session}/raw/run.json")["data"]["session_id"] == sid
    assert client.get("/api/sessions/does-not-exist").status_code == 404


def test_truncated_event_loads_in_full(client, tmp_path: Path) -> None:
    session = _session(tmp_path / "20260101-120000-long01")
    long_text = "x" * 10_000
    write_jsonl(
        session / "messages.jsonl",
        [
            {"timestamp": "2026-01-01T12:00:00", "event": "llm_end", "text": "ok"},
            {
                "timestamp": "2026-01-01T12:00:01",
                "event": "llm_end",
                "text": long_text,
            },
        ],
    )

    events = client.get(f"/api/sessions/{session.name}/messages").json()["events"]
    assert [e["truncated"] for e in events] == [False, True]
    assert "chars total" in events[1]["raw"]["text"]

    full = client.get(f"/api/sessions/{session.name}/events/agent-1")
    assert full.status_code == 200
    assert full.json()["raw"]["text"] == long_text
    assert full.json()["truncated"] is False

    missing = client.get(f"/api/sessions/{session.name}/events/agent-9")
    assert missing.status_code == 404
    bad = client.get(f"/api/sessions/{session.name}/events/bogus")
    assert bad.status_code == 404


def test_bind_hosts():
    for host in ("127.0.0.1", "0.0.0.0", "::", "LocalHost"):
        assert serve.validate_bind_host(host) == host.lower()
    with pytest.raises(ValueError, match="not a specific interface IP"):
        serve.validate_bind_host("192.168.1.10")


def test_background_inspect_serves_once(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "_background_url", None)
    monkeypatch.setattr(serve, "_background_server", None)
    previous = set(threading.enumerate())
    try:
        url = serve.start_inspect_background(result_dir=tmp_path, port=0)
        assert url.startswith("http://127.0.0.1:") and url.endswith("/")
        assert serve.start_inspect_background(result_dir=tmp_path, port=0) == url
        with urllib.request.urlopen(url + "api/sessions", timeout=2) as resp:
            assert resp.status == 200
            assert "sessions" in json.load(resp)
        assert serve._background_server is not None
    finally:
        if serve._background_server is not None:
            serve._background_server.should_exit = True
            for thread in set(threading.enumerate()) - previous:
                if thread.name == "nika-inspect-background":
                    thread.join(timeout=3)
                    assert not thread.is_alive()


def test_default_dashboard_lock_ownership_and_port_conflicts(tmp_path, monkeypatch):
    monkeypatch.setattr(
        serve, "_singleton_lock_path", lambda: tmp_path / "inspect.lock"
    )
    held = serve._acquire_singleton_lock()
    try:
        serve._write_lock_info(
            held,
            host="127.0.0.1",
            port=7580,
            url="http://127.0.0.1:7580/",
            results_root=tmp_path,
        )
        with pytest.raises(
            ValueError, match=r"already running at http://127\.0\.0\.1:7580/"
        ):
            serve._acquire_singleton_lock()
        with pytest.raises(ValueError, match="Another nika inspect dashboard"):
            serve.serve_inspect(
                result_dir=tmp_path, port=serve.DEFAULT_PORT, open_browser=False
            )
        # Explicit ports bypass the default lock and must not fall back.
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            with pytest.raises(ValueError, match=f"Port {port} is already in use"):
                serve.serve_inspect(result_dir=tmp_path, port=port, open_browser=False)
    finally:
        serve._release_singleton_lock(held)
    serve._release_singleton_lock(serve._acquire_singleton_lock())


class TestCatalogSafety:
    def test_find_session_dir_rejects_path_escape(self, tmp_path: Path) -> None:
        from nika.inspect.catalog import find_session_dir

        root = tmp_path / "results"
        root.mkdir()
        outside = _session(tmp_path / "outside", "leak")

        assert find_session_dir("../outside", results_root=root) is None
        assert find_session_dir(str(outside), results_root=root) is None

    def test_resolve_results_selection_allows_symlink_child(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from nika.inspect.catalog import (
            list_selectable_roots,
            resolve_results_selection,
        )

        base = tmp_path / "results"
        base.mkdir()
        outside = tmp_path / "outside-run"
        _session(outside / "run1" / "sess")
        (base / "linked").symlink_to(outside)

        roots = list_selectable_roots(base)
        assert any(r["id"] == "linked" for r in roots)
        assert any(r["path"].endswith("/results/linked") for r in roots)

        selected = resolve_results_selection(base, "linked")
        assert selected == base / "linked"
        assert selected.is_dir()

        with pytest.raises(ValueError, match="Invalid results folder"):
            resolve_results_selection(base, "../outside-run")

        from nika.inspect import catalog

        def no_scan(_root):
            raise AssertionError("session key lookup must not scan the tree")

        monkeypatch.setattr(catalog, "iter_session_dirs", no_scan)
        key = "linked/run1/sess"
        assert catalog.find_session_dir(key, results_root=base) == base.absolute() / key

    def test_resolve_results_selection_nested_and_absolute(
        self, tmp_path: Path
    ) -> None:
        from nika.inspect.catalog import resolve_results_selection

        base = tmp_path / "results"
        nested = base / "run-a" / "trials"
        nested.mkdir(parents=True)
        other = tmp_path / "other-results"
        other.mkdir()

        assert resolve_results_selection(base, "run-a/trials") == nested
        assert resolve_results_selection(base, str(other)) == other.resolve()
        with pytest.raises(ValueError, match="not found"):
            resolve_results_selection(base, str(tmp_path / "missing"))


class TestAccessPolicy:
    def test_loopback_bind_rejects_foreign_host_header(self, tmp_path: Path) -> None:
        app = create_inspect_app(results_root=tmp_path, bind_host="127.0.0.1")
        client = TestClient(app, base_url="http://127.0.0.1:7580")
        assert client.get("/api/health").status_code == 200
        rebound = client.get("/api/health", headers={"host": "evil.example:7580"})
        assert rebound.status_code == 403

    def test_write_policy_applies_to_deletion_and_annotations(self, tmp_path):
        root = tmp_path / "results"
        done = _session(root / "done")
        live = _session(root / "live", status="running")
        outside = tmp_path / "outside"
        outside.mkdir()
        for host in ("0.0.0.0", "::", None):
            headers = {"origin": "http://evil.example"} if host is None else {}
            with TestClient(
                create_inspect_app(results_root=root, bind_host=host)
            ) as client:
                assert (
                    client.delete("/api/sessions/done", headers=headers).status_code
                    == 403
                )
                assert (
                    client.put(
                        "/api/sessions/done/annotations",
                        json={"tags": ["x"]},
                        headers=headers,
                    ).status_code
                    == 403
                )
                assert done.is_dir() and not (done / "annotations.json").exists()
                if host is None:
                    assert (
                        client.put(
                            "/api/sessions/live/annotations", json={"tags": ["x"]}
                        ).status_code
                        == 409
                    )
                    assert not (live / "annotations.json").exists()
                else:
                    for route, param in [("browse", "path"), ("sessions", "root")]:
                        assert (
                            client.get(
                                f"/api/{route}", params={param: str(outside)}
                            ).status_code
                            == 400
                        )

    def test_job_dir_is_not_a_session(self, client, tmp_path: Path) -> None:
        job = tmp_path / "job"
        _session(job / "trials" / "t1")
        write_json(job / "run.json", {"run_id": "job", "status": "finished"})
        assert client.get("/api/sessions/job").status_code == 404
        assert client.delete("/api/sessions/job").status_code == 404
        assert (job / "trials" / "t1").is_dir()

    def test_ambiguous_bare_id_conflicts(self, client, tmp_path: Path) -> None:
        _session(tmp_path / "a" / "x", "same")
        _session(tmp_path / "b" / "y", "same")
        assert client.delete("/api/sessions/same").status_code == 409
        assert (tmp_path / "a" / "x").is_dir() and (tmp_path / "b" / "y").is_dir()


def test_odd_fields_and_partial_writes_do_not_fail(client, tmp_path: Path) -> None:
    trial = _session(tmp_path / "live")
    rows = [
        {"event": "llm_start", "timestamp": 1756720800, "phase": {"n": 1}},
        {"event": "tool_error", "tool": {"name": "t"}, "error": {}},
        {"event": "diagnosis_frozen", "report": "a\u2028b"},
    ]
    broken = [
        '{"duration_ms":NaN}',
        '{"metric":1e999}',
        '{"n":' + "1" * 5000 + "}",
        '{"nested":' + "[" * 20_000 + "]" * 20_000 + "}",
    ]
    # A provider error includes a lone surrogate, an emoji, and a literal escape.
    final = {"event": "agent_error", "error": "failed \ud800 🐈 \\ud800"}
    lines = [json.dumps(row, ensure_ascii=False) for row in rows]
    body = (
        "\n".join([*lines, *broken, json.dumps(final)]).encode()
        + b'\n{"event": "x\xe2\x82'
    )
    trace = trial / "messages.jsonl"
    trace.write_bytes(body)
    (trial / "eval_metrics.json").write_text('{"a":', encoding="utf-8")
    timeline = client.get("/api/sessions/live/timeline")
    assert timeline.status_code == 200
    events = timeline.json()["events"]
    first = events[0]
    assert [event["event"] for event in events] == [row["event"] for row in rows] + [
        "agent_error"
    ]
    expected = {"event": "agent_error", "error": "failed \ufffd 🐈 \\ud800"}
    assert events[-1]["raw"] == expected
    assert first["timestamp"].startswith("2025-09-01T10:00:00")
    assert first["phase"] is None
    raw = client.get("/api/sessions/live/raw/messages.jsonl")
    assert raw.status_code == 200
    assert raw.json()["data"] == [
        *rows,
        *({"_raw": line} for line in broken),
        expected,
        {"_raw": '{"event": "x\ufffd'},
    ]
    assert trace.read_bytes() == body
    assert client.get("/api/sessions/live/raw/eval_metrics.json").status_code == 200


def test_ground_truth_and_scores_visible_while_running(client, tmp_path: Path) -> None:
    trial = _session(tmp_path / "live", status="running")
    write_json(trial / "ground_truth.json", {"root_causes": ["secret"]})
    write_json(trial / "eval_metrics.json", {"rca_f1": 1.0})

    raw = client.get("/api/sessions/live/raw/ground_truth.json")
    assert raw.json()["data"] == {"root_causes": ["secret"]}
    scores = client.get("/api/sessions/live/scores").json()
    assert scores["ground_truth"] == {"root_causes": ["secret"]}
    assert scores["eval_metrics"] == {"rca_f1": 1.0}
    assert client.get("/api/sessions/live").json()["rca_f1"] == 1.0


class TestRawFiles:
    def test_lists_text_files_from_disk_known_first(
        self, client, tmp_path: Path
    ) -> None:
        trial = _session(tmp_path / "s")
        write_json(trial / "sandbox_manifest.json", {"image": "x"})
        write_jsonl(trial / "messages.jsonl", [{"event": "llm_end"}])
        (trial / "notes.md").write_text("# hi\n", encoding="utf-8")
        (trial / "capture.pcap").write_bytes(b"\x00")
        (trial / ".hidden.json").write_text("{}", encoding="utf-8")
        (trial / "sub").mkdir()
        write_json(trial / "sub" / "inner.json", {})
        outside = tmp_path / "secret.json"
        write_json(outside, {"k": 1})
        (trial / "escape.json").symlink_to(outside)

        files = client.get("/api/sessions/s/files").json()["files"]
        names = [f["name"] for f in files]
        assert names == [
            "run.json",
            "messages.jsonl",
            "notes.md",
            "sandbox_manifest.json",
        ]
        assert all(f["size"] > 0 for f in files)

        md = client.get("/api/sessions/s/raw/notes.md").json()
        assert md["data"] == "# hi\n" and md["truncated"] is False
        for name in ("escape.json", "capture.pcap", ".hidden.json", "missing.json"):
            assert client.get(f"/api/sessions/s/raw/{name}").status_code == 404

    def test_large_jsonl_cut_on_a_line_boundary(
        self, client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nika.inspect import catalog

        trial = _session(tmp_path / "s")
        write_jsonl(trial / "messages.jsonl", [{"i": i} for i in range(100)])
        monkeypatch.setattr(catalog, "RAW_MAX_BYTES", 50)

        body = client.get("/api/sessions/s/raw/messages.jsonl").json()
        assert body["truncated"] is True
        assert body["data"] == [{"i": i} for i in range(len(body["data"]))]
        assert 0 < len(body["data"]) < 100


def test_round_trip_tags_feed_summary_facets_and_filter(client, tmp_path: Path) -> None:
    trial = _session(tmp_path / "done")
    _session(tmp_path / "other")
    assert client.get("/api/sessions/done/annotations").json() == {"tags": []}

    # Legacy files may still carry ``comments``; they are dropped on save.
    doc = {
        "tags": [" wrong-localization ", "wrong-localization", ""],
        "comments": [{"id": "c1", "event_id": "agent-3", "text": "missed BGP"}],
    }
    saved = client.put("/api/sessions/done/annotations", json=doc)
    assert saved.status_code == 200
    assert saved.json()["tags"] == ["wrong-localization"]
    on_disk = json.loads((trial / "annotations.json").read_text(encoding="utf-8"))
    assert on_disk == {"tags": ["wrong-localization"]}

    listed = client.get("/api/sessions").json()
    assert listed["facets"]["tags"] == ["wrong-localization"]
    for query in ({"tag": "wrong-localization"}, {"q": "wrong-local"}):
        found = client.get("/api/sessions", params=query)
        assert [s["session_id"] for s in found.json()["sessions"]] == ["done"]

    bad = client.put("/api/sessions/done/annotations", json={"tags": "x"})
    assert bad.status_code == 400


def test_endpoint_returns_stats_per_key(client, tmp_path: Path):
    session = _session(tmp_path / "s1")
    write_jsonl(
        session / "messages.jsonl",
        [
            trace_row(0, "llm_start", phase="diagnosis", run_id="a"),
            trace_row(10, "llm_end", phase="diagnosis", run_id="a"),
            trace_row(10, "llm_start", phase="diagnosis", run_id="b"),
            trace_row(12, "llm_end", phase="diagnosis", run_id="b"),
        ],
    )
    _session(tmp_path / "job" / "trial", "bare")
    _session(tmp_path / "a" / "x", "duplicate")
    _session(tmp_path / "b" / "x", "duplicate")
    long_id = "x" * 256
    _session(tmp_path / "short", long_id)
    keys = ["s1", "missing", "bare", "duplicate", "../s1", "s1", long_id]
    res = client.post("/api/llm-stats", json={"keys": keys})
    assert res.status_code == 200
    assert res.json() == {
        "stats": {
            long_id: {"n": 0, "sum_ms": 0, "min_ms": None, "max_ms": None},
            "bare": {"n": 0, "sum_ms": 0, "min_ms": None, "max_ms": None},
            "s1": {
                "n": 2,
                "sum_ms": 12_000.0,
                "min_ms": 2_000.0,
                "max_ms": 10_000.0,
            },
        }
    }
    assert client.post("/api/llm-stats", json={"keys": "s1"}).status_code == 400
