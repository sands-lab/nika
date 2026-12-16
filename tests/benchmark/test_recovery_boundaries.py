"""Offline resource failures and bounded cleanup."""

import json
import os
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from nika.agents.sandbox.manager import AgentTimeoutError, SandboxManager
from nika.agents.sandbox.workspace import TraceMirror
from nika.engine_protocol import EngineError, FaultCheck
from nika.evaluator.validity import as_dict
from nika.execution import presence, session_close
from nika.firecracker import trial, vmm
from nika.mcp.gateway import lifecycle
from nika.workflows.benchmark.engine_lifecycle import _BoundedLineReader, _send_frame
from nika.workflows.benchmark.run_settings import _normalize_pin_key

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("module", [vmm, trial])
def test_child_rollback_includes_log_exit(module, tmp_path):
    stream = MagicMock()
    stream.__exit__.side_effect = OSError("log flush")
    with (
        patch.object(module, "open", create=True, return_value=stream),
        patch.object(module.subprocess, "Popen") as popen,
        patch.object(module, "terminate_and_reap") as reap,
        pytest.raises(OSError, match="log flush"),
    ):
        if module is vmm:
            vmm.Firecracker(tmp_path, "fake").start()
        else:
            trial._start_page_server(tmp_path, tmp_path / "sock", tmp_path / "memory")
    reap.assert_called_once_with(popen.return_value)


def test_forwarders_and_diagnostics_cannot_skip_release(tmp_path):
    lab = trial.TrialLab({}, trial_key="x", owner="test")
    lab.dir = tmp_path
    first, second = Mock(), Mock()
    first.close.side_effect = OSError()
    lab._forwarders = [first, second]
    with (
        patch.object(trial, "_print_console_tail", side_effect=BrokenPipeError()),
        patch.object(trial, "_release_dir") as release,
    ):
        lab.__exit__(RuntimeError, RuntimeError("primary"), None)
    assert second.close.called and lab._released.is_set()
    release.assert_called_once()


def test_copied_pid_denied_pidfd_and_uncertain_vm(tmp_path, monkeypatch):
    record = {"run_dir": str(tmp_path / "b"), "pid": 42}
    monkeypatch.setattr(vmm, "_read_proc_cwd", lambda pid: tmp_path / "b")
    monkeypatch.setattr(vmm, "_read_proc_cmdline", lambda pid: ["firecracker"])
    assert not vmm._matches_pid_record(42, record, tmp_path / "a", "firecracker.pid")
    libc = Mock()
    libc.pidfd_open.return_value = -1
    with (
        patch.object(vmm.ctypes, "CDLL", return_value=libc),
        patch.object(vmm.os, "kill") as signal,
    ):
        assert not vmm._send_sigkill_verified(
            42, record, tmp_path / "b", "firecracker.pid"
        )
        signal.assert_not_called()
    path = tmp_path / "vm"
    path.mkdir()
    (path / "trial.json").write_text(
        json.dumps({"pid": os.getpid(), "generation": "new"})
    )
    with pytest.raises(FileExistsError):
        trial._release_dir(path)
    trial._release_dir(path, generation="old")
    with (
        patch.object(trial, "kill_pid_file", return_value="uncertain"),
        pytest.raises(vmm.VmmError),
    ):
        trial._release_dir(path, generation="new")
    assert (path / "trial.json").exists()


@pytest.mark.parametrize("killed", ["gone", "uncertain"])
def test_truncated_trial_record_does_not_block_release(tmp_path, killed):
    path = tmp_path / "vm"
    path.mkdir()
    (path / "trial.json").touch()
    with patch.object(trial, "kill_pid_file", return_value=killed) as kill:
        if killed == "uncertain":
            with pytest.raises(vmm.VmmError):
                trial._release_dir(path)
        else:
            assert trial._release_dir(path)
    assert kill.call_count == 2
    assert path.exists() is (killed == "uncertain")


def test_guest_rebind_metadata_failure_rolls_back(tmp_path):
    lab = trial.TrialLab({}, trial_key="x", owner="test")
    lab.image = SimpleNamespace(session_id="source")
    with (
        patch("nika.remote.workflows.remote_rebind_session", return_value="x"),
        patch(
            "nika.utils.session_store.SessionStore.get_session",
            side_effect=PermissionError,
        ),
        patch.object(session_close, "close_session") as close,
        pytest.raises(PermissionError),
    ):
        lab.attach(session_id="x", session_dir=str(tmp_path))
    close.assert_called_once()


def test_proxy_close_cancels_connect_before_tunnel(tmp_path):
    proxy = vmm.HostProxy(tmp_path, 9876)
    entered, closed = threading.Event(), threading.Event()
    upstream = Mock()

    def connect(*_):
        entered.set()
        assert closed.wait(2)
        raise OSError()

    upstream.connect.side_effect = connect
    upstream.shutdown.side_effect = lambda *_: closed.set()
    client = Mock()
    client.recv.return_value = b"CONNECT host:443 HTTP/1.1\r\n\r\n"
    worker = threading.Thread(target=proxy._tunnel, args=(client,))
    proxy._workers.add(worker)
    with (
        patch.object(
            vmm.socket, "getaddrinfo", return_value=[(2, 1, 0, "", ("127.0.0.1", 443))]
        ),
        patch.object(vmm.socket, "socket", return_value=upstream),
    ):
        worker.start()
        try:
            assert entered.wait(2)
        finally:
            proxy.close()
    assert closed.is_set() and not worker.is_alive()


def test_finish_deadline_includes_publisher_and_last_cancel(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def block(*args):
        entered.set()
        release.wait(3)

    log = Mock(side_effect=block)
    monkeypatch.setattr(presence, "log_presence_check", log)
    check = Mock(return_value=FaultCheck(result="present"))
    watch = presence.PresenceWatch("id", tmp_path, delay_sec=0, check=check)
    watch.start()
    try:
        assert entered.wait(2)
        done = threading.Thread(target=watch.finish, kwargs={"timeout_sec": 0.04})
        done.start()
        done.join(1)
        assert not done.is_alive()
    finally:
        release.set()
        watch._thread.join(1)
    other = presence.PresenceWatch("id", tmp_path, check=check)
    monkeypatch.setattr(other, "_owns_slot", lambda: other.cancel() or True)
    other._publish({})
    assert log.call_count == 1
    check.reset_mock()
    other.finish(timeout_sec=0)
    check.assert_not_called()


def test_gateway_failed_start_and_sibling_reset(monkeypatch):
    monkeypatch.setattr(lifecycle, "_live_managers", set())
    monkeypatch.setattr(lifecycle, "_active_manager", None)
    clear = Mock()
    monkeypatch.setattr(lifecycle, "clear_sessions", clear)
    monkeypatch.setattr(lifecycle, "reset_gateway_mcp_state", Mock())
    with (
        patch.object(lifecycle, "create_gateway_app"),
        patch("threading.Thread.start", side_effect=RuntimeError("exhausted")),
        pytest.raises(RuntimeError),
    ):
        lifecycle.start_gateway(host="127.0.0.1", port=9001)
    assert not lifecycle._live_managers
    first, second = Mock(), Mock()
    lifecycle._live_managers.add(first)
    first.stop.side_effect = lambda: lifecycle._live_managers.add(second)
    lifecycle._shutdown_manager(first, clear_registry=True)
    clear.assert_not_called()
    lifecycle._shutdown_manager(second, clear_registry=True)
    clear.assert_called_once()
    assert lifecycle._manager_lock.acquire(blocking=False)
    lifecycle._manager_lock.release()


def test_silent_stream_failed_kill_has_deadline():
    stop = threading.Event()
    backend = Mock()
    backend.workspace_path.return_value = "/sandbox"
    proc = backend.exec_stream.return_value

    def silent():
        stop.wait(3)
        yield ""

    proc.stdout = silent()
    proc.kill.side_effect = OSError()
    manager = SandboxManager(Mock(), backend)
    session = SimpleNamespace(
        sandbox_name="box", workspace_dir="/tmp", python_prefix="", call_log=None
    )
    with patch.object(
        manager, "_kill_runner_tree", side_effect=lambda *_: stop.set()
    ) as escalate:
        try:
            with pytest.raises(AgentTimeoutError):
                manager._run_step(
                    sandbox_session=session,
                    phase="diagnosis",
                    stream_output=False,
                    timeout_sec=0.01,
                    budget_sec=1,
                )
            escalate.assert_called_once()
        finally:
            stop.set()


def test_mirror_stop_skips_undrained_refresh(tmp_path):
    entered, release = threading.Event(), threading.Event()
    mirror = TraceMirror(tmp_path / "source", tmp_path / "dest")
    mirror.POLL_SECONDS = 0.001
    mirror.refresh = Mock(side_effect=lambda: entered.set() and None or release.wait(3))
    mirror.start()
    try:
        assert entered.wait(1)
        assert mirror._lock.acquire(timeout=0.1)
        mirror._lock.release()
        with patch.object(mirror._thread, "join"):
            mirror.stop()
        mirror.refresh.assert_called_once()
    finally:
        release.set()
        mirror._thread.join(1)
    mirror.refresh.assert_called_once()

    source, dest = tmp_path / "idle", tmp_path / "trace"
    idle = TraceMirror(source, dest)
    idle.POLL_SECONDS = 60
    row = '{"phase":"diagnosis","event":"model_call"}\n'
    idle.refresh = lambda: source.write_text(row)
    idle.start()
    idle.stop()
    assert dest.read_text() == row


def test_oracle_stalled_request_and_oversized_reply():
    r, w = os.pipe()
    with os.fdopen(r, "rb") as reader, os.fdopen(w, "wb") as writer:
        with pytest.raises(EngineError, match="Timed out"):
            _send_frame(writer, b"x" * 500000, 0.02)
        frames = _BoundedLineReader(reader)
        frames._buf.extend(b"x" * (8 * 1024 * 1024 + 1))
        with pytest.raises(EngineError, match="too large"):
            frames.readline(0.1, phase="reply")


def test_nested_json_integer_limit():
    assert as_dict('{"n":' + "8" * 4500 + "}") == {}
    assert as_dict('{"n":18}') == {"n": 18}


def test_kathara_root_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path))
    path = session_close._resolve_runtime_workdir(
        {"backend": "kathara", "lab_name": "testlab"}
    )
    assert path == tmp_path / "runtime/kathara/testlab"
    path.mkdir(parents=True)
    assert session_close._lab_roots()["kathara"] == path.parent


def test_pin_recognition_requires_exact_commit():
    assert _normalize_pin_key("custom:489acb5e74e4-custom") is None
    assert (
        _normalize_pin_key("489acb5e74e4607f5c1bde180dd3431485a17509") == "489acb5e74e4"
    )


def test_grading_cold_import():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, nika.execution.grading\nassert not {'nika.evaluator.result_log','nika.agents.sandbox.model_calls'} & sys.modules.keys()",
        ],
        check=True,
    )


def test_failed_heartbeat_still_stops_hosted_engine(tmp_path):
    from nika.benchmark_engine.lab_host import lab_host_engine

    remote = Mock()
    remote.config.base_url = "http://unused"
    remote.start_engine.return_value = SimpleNamespace(
        engine_id="engine", token="secret", lease_sec=60, image_id="id"
    )
    with (
        patch("threading.Thread.start", side_effect=RuntimeError("no threads")),
        pytest.raises(RuntimeError, match="no threads"),
        lab_host_engine({}, release="dev", results_root=tmp_path, remote=remote),
    ):
        pytest.fail("heartbeat was not started")
    remote.stop_engine.assert_called_once_with("engine")


def test_scheduler_dispatcher_failure_leaves_close_usable(tmp_path):
    from nika.execution import schedule
    from nika.schedule import Schedule

    with patch.object(
        schedule.Session,
        "load_running_session",
        return_value=SimpleNamespace(session_dir=str(tmp_path)),
    ):
        scheduler = schedule.SessionScheduler("dispatch", Schedule())
    with (
        patch.object(scheduler, "_record"),
        patch("threading.Thread.start", side_effect=RuntimeError("no threads")),
    ):
        with pytest.raises(RuntimeError, match="no threads"):
            scheduler.start()
        scheduler.close()
    assert schedule.scheduler_for("dispatch") is None


def test_vm_surviving_wait_is_uncertain(tmp_path):
    pid = tmp_path / "firecracker.pid"
    pid.write_text('{"pid":42}')
    with (
        patch.object(vmm, "_pid_reused", return_value=False),
        patch.object(vmm, "_send_sigkill_verified", return_value=True),
        patch.object(vmm, "pid_alive", return_value=True),
        patch.object(vmm.os, "waitpid", side_effect=ChildProcessError),
        patch.object(vmm.time, "sleep"),
    ):
        assert vmm.kill_pid_file(pid) == "uncertain"
    assert pid.exists()


def test_image_commit_accessor_and_remote_missing_label():
    from nika.benchmark_engine import container
    from nika.remote import engines

    with (
        patch.object(container, "image_label", return_value=None) as lookup,
        patch.object(engines, "resolve_engine_image", return_value="image"),
        pytest.raises(container.EngineContainerError, match="commit label"),
    ):
        engines.engine_image({})
    lookup.assert_called_once_with("image", container.COMMIT_LABEL)


def test_presence_append_keeps_original_destination(tmp_path, monkeypatch):
    directory = tmp_path / "slot"
    directory.mkdir()
    watch = presence.PresenceWatch("id", directory, check=Mock())
    original = presence.log_presence_check

    def replace_before_append(row):
        directory.rename(tmp_path / "old")
        directory.mkdir()
        (directory / "run.json").write_text('{"agent_session_id":"b"}')
        original(row)

    monkeypatch.setattr(presence, "log_presence_check", replace_before_append)
    watch._publish({"phase": "before_cleanup", "result": "present"})
    assert not (directory / "nika.jsonl").exists()
    assert "fault_presence_recheck" in (tmp_path / "old" / "nika.jsonl").read_text()


def test_proxy_worker_start_failure_releases_client(tmp_path):
    server, client = Mock(), Mock()
    server.accept.side_effect = [(client, None), OSError()]
    with (
        patch.object(vmm.socket, "socket", return_value=server),
        patch.object(threading.Thread, "start", side_effect=RuntimeError("no threads")),
        pytest.raises(RuntimeError),
    ):
        vmm.HostProxy(tmp_path, 9001)
    server.close.assert_called_once()

    with (
        patch.object(vmm.socket, "socket", return_value=server),
        patch.object(
            threading.Thread, "start", side_effect=[None, RuntimeError("no threads")]
        ),
        patch.object(threading.Thread, "join") as join,
    ):
        proxy = vmm.HostProxy(tmp_path, 9001)
        proxy._serve()
        proxy.close()
        join.assert_called_once()
    client.close.assert_called_once()
    assert not proxy._workers and not proxy._sockets


@pytest.mark.parametrize("module", [vmm, trial])
@pytest.mark.parametrize("log_failure", [False, True])
def test_startup_unconfirmed_exit_preserves_identity(module, tmp_path, log_failure):
    proc = Mock(pid=42)
    proc.poll.return_value = None
    proc.wait.side_effect = subprocess.TimeoutExpired("child", 5)
    vm = vmm.Firecracker(tmp_path, "fake")
    pid = vm.pid_file if module is vmm else tmp_path / "uffd.pid"
    stream = MagicMock()
    if log_failure:
        stream.__exit__.side_effect = OSError("flush failed")
    from pathlib import Path

    with (
        patch.object(module, "open", create=True, return_value=stream),
        patch.object(module.subprocess, "Popen", return_value=proc),
        patch.object(vmm, "_process_start", return_value="birth"),
        patch.object(module.time, "monotonic", side_effect=[0, 11]),
        patch.object(Path, "unlink", autospec=True) as unlink,
        pytest.raises(
            OSError if log_failure else vmm.VmmError,
            match="flush failed" if log_failure else "did not start",
        ) as raised,
    ):
        if module is vmm:
            vm.start()
        else:
            trial._start_page_server(tmp_path, tmp_path / "sock", tmp_path / "mem")
    assert [c.kwargs["timeout"] for c in proc.wait.call_args_list] == [1, 5]
    assert all(c.args[0] != pid for c in unlink.call_args_list)
    assert json.loads(pid.read_text())["pid"] == 42
    assert "unconfirmed" in raised.value.__notes__[0]


def test_proxy_shutdown_discards_stalled_dns(tmp_path):
    proxy = vmm.HostProxy(tmp_path, 9877)
    entered, release, done = threading.Event(), threading.Event(), threading.Event()

    def resolve(*args, **kwargs):
        entered.set()
        release.wait(3)
        done.set()
        return [(2, 1, 0, "", ("127.0.0.1", 443))]

    client = Mock()
    client.recv.return_value = b"CONNECT host:443 HTTP/1.1\r\n\r\n"
    worker = threading.Thread(target=proxy._tunnel, args=(client,))
    proxy._workers.add(worker)
    with (
        patch.object(vmm.socket, "getaddrinfo", resolve),
        patch.object(vmm.socket, "socket") as upstream,
    ):
        worker.start()
        try:
            assert entered.wait(2)
            proxy.close(timeout=0.5)
            assert not worker.is_alive() and not done.is_set()
        finally:
            release.set()
            assert done.wait(2)
        upstream.assert_not_called()


@pytest.mark.parametrize(
    "scenario", ["isp_abilene", "isp_abilene_ebgp_rpki", "dc_clos"]
)
def test_start_restore_topology_parity(scenario):
    from nika.execution import env_start

    options = env_start.resolve_isp_kwargs(
        scenario,
        topo=None,
        igp=None,
        metric_strategy=None,
        constant_metric=None,
        bgp_mode=None,
        backend="kathara",
    )
    params = {**options, **env_start.recorded_topology(scenario, "s", "abilene")}
    if scenario == "isp_abilene":
        # The base constructor defaults to disabled RPKI. Only named IDs enable it.
        assert options.pop("rpki") is False
    session = SimpleNamespace(
        scenario_name=scenario, scenario_topo_size="s", scenario_params=params
    )
    with patch.object(session_close, "get_net_env_instance") as build:
        session_close.session_net_env({"backend": "kathara"}, session=session)
    expected = {} if scenario.startswith("isp_") else {"topo_size": "s"}
    assert env_start.topology_kwargs(scenario, "s") == expected
    build.assert_called_once_with(scenario, backend="kathara", **options, **expected)


def test_journal_offsets_and_unicode():
    from nika.execution.schedule_journal import journal_event
    from nika.schedule import ScheduledAction

    action = ScheduledAction(at=2, priority=0, event_index=1, occurrence_index=3)
    record, line = journal_event(
        "sid", "done", action, "故障", "stamp", 2.25, {"ok": True}
    )
    assert (
        json.loads(line)
        == record
        == dict(
            session_id="sid",
            status="done",
            summary="故障",
            timestamp="stamp",
            elapsed=2.25,
            ok=True,
            event_index=1,
            occurrence_index=3,
            operation="stop",
            planned_offset=2,
            lateness_sec=0.25,
        )
    )
    assert "故障" in line and line.endswith("\n")
