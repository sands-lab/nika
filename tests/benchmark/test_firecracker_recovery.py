"""Firecracker startup failure and resolver resource limits."""

import json
import socket
import subprocess
import threading
from unittest.mock import MagicMock, Mock, patch

import pytest

from nika.firecracker import trial, vmm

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


@pytest.mark.parametrize("module", [vmm, trial])
@pytest.mark.parametrize("log_failure", [False, True])
def test_startup_unconfirmed_exit_preserves_identity(module, tmp_path, log_failure):
    from pathlib import Path

    proc = Mock(pid=42)
    proc.poll.return_value = None
    proc.wait.side_effect = subprocess.TimeoutExpired("child", 5)
    vm = vmm.Firecracker(tmp_path, "fake")
    pid = vm.pid_file if module is vmm else tmp_path / "uffd.pid"
    stream = MagicMock()
    if log_failure:
        stream.__exit__.side_effect = OSError("flush failed")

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


@pytest.mark.parametrize("module", [vmm, trial])
@pytest.mark.parametrize("failure", ["publish", "log", "timeout"])
def test_unconfirmed_child_prevents_trial_removal(module, tmp_path, failure):
    lab = trial.TrialLab({}, trial_key="x", owner="test")
    lab.dir = tmp_path
    (tmp_path / trial.TRIAL_META).write_text(json.dumps({"generation": lab.generation}))
    stream = MagicMock()
    if failure == "log":
        stream.__exit__.side_effect = OSError("log failed")
    proc = Mock(pid=42)
    proc.poll.return_value = None
    proc.wait.side_effect = subprocess.TimeoutExpired("child", 5)
    with (
        patch.object(module, "open", create=True, return_value=stream),
        patch.object(module.subprocess, "Popen", return_value=proc),
        patch.object(
            module,
            "write_pid_file",
            side_effect=None if failure == "timeout" else OSError("disk full"),
        ),
        patch.object(module.time, "monotonic", side_effect=[0, 11]),
        pytest.raises(vmm.VmmError if failure == "timeout" else OSError) as raised,
    ):
        if module is vmm:
            vmm.Firecracker(tmp_path, "fake").start()
        else:
            trial._start_page_server(tmp_path, tmp_path / "sock", tmp_path / "mem")
    assert not list(tmp_path.glob("*.pid"))
    error = raised.value
    if failure != "timeout":
        assert any("Could not preserve PID" in note for note in error.__notes__)
    with patch.object(trial.shutil, "rmtree") as remove:
        if failure != "timeout":
            with pytest.raises(vmm.VmmError, match="Could not confirm VM removal"):
                trial._release_dir(tmp_path, generation=lab.generation)
            (tmp_path / "unconfirmed-child").unlink()
        lab.__exit__(type(error), error, None)
        assert "Could not confirm VM removal" in error.__notes__[-1]
        with pytest.raises(vmm.VmmError, match="Could not confirm VM removal"):
            trial._release_dir(
                tmp_path, generation=lab.generation, unconfirmed_children=True
            )
        remove.assert_not_called()


def test_dns_saturation_starts_no_extra_threads(tmp_path):
    proxy = vmm.HostProxy(tmp_path, 9878)
    pending = []
    try:
        with (
            patch.object(
                threading.Thread, "start", autospec=True, side_effect=pending.append
            ),
            patch.object(proxy._closed, "is_set", return_value=True),
            patch.object(vmm.socket, "getaddrinfo", side_effect=OSError),
        ):
            for _ in range(20):
                assert proxy._resolve("host", 443) == []
            assert len(pending) == proxy._MAX_DNS_LOOKUPS == 16
            pending.pop().run()
            assert proxy._resolve("host", 443) == []
            assert len(pending) == 16
            for thread in pending:
                thread.run()
    finally:
        proxy.close()


@pytest.mark.parametrize(
    "input_file", ["uv.lock", ".python-version", "scripts/install.sh"]
)
def test_guest_install_change_invalidates_warm_image(tmp_path, monkeypatch, input_file):
    from nika.firecracker import image

    path = tmp_path / input_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("first")
    monkeypatch.setattr(image, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(image, "_source_fingerprint", lambda: "unchanged")
    before = image.code_fingerprint()
    base = image._base_fingerprint("system")
    path.write_text("other")
    assert image.code_fingerprint() != before
    assert image._base_fingerprint("system") != base


def test_installer_change_rebuilds_base_image(tmp_path, monkeypatch):
    from nika.firecracker import base

    installer = tmp_path / "scripts/install.sh"
    installer.parent.mkdir()
    monkeypatch.setattr(base, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(base, "_host_plugins", lambda: [])
    monkeypatch.setattr(base, "_containerd_store", lambda: False)
    key = base.base_key.__wrapped__
    installer.write_text("CLAB_VERSION=1")
    before = key(system_only=True)
    assert key(system_only=True) == before
    installer.write_text("CLAB_VERSION=2")
    assert key(system_only=True) != before


def test_forwarder_close_joins_active_pipes(tmp_path, monkeypatch):
    import socket

    upstream, peer = socket.socketpair()
    monkeypatch.setattr(vmm, "connect_vsock", lambda *a, **kw: upstream)
    forwarder = vmm.VsockForwarder(tmp_path / "vsock", 8765)
    with peer, upstream:
        peer.settimeout(3)
        try:
            with socket.create_connection(
                ("127.0.0.1", forwarder.port), timeout=3
            ) as client:
                client.sendall(b"a")
                assert peer.recv(1) == b"a"
                peer.sendall(b"b")
                assert client.recv(1) == b"b"
                workers = list(forwarder._workers)
                forwarder.close(timeout=3)
                assert peer.recv(1) == client.recv(1) == b""
                assert workers and not any(t.is_alive() for t in workers)
                assert not forwarder._accept_thread.is_alive()
                assert upstream.fileno() == -1
        finally:
            forwarder.close()


@pytest.mark.parametrize(
    "state",
    [
        "uncertain",
        "cancelled",
        "cancel_during_stop",
        "cancel_during_disposal",
        "interrupt_disposal",
        "replaced",
        "lost",
        "disposed",
    ],
)
def test_timeout_requires_disposal_before_grading(tmp_path, monkeypatch, caplog, state):
    import multiprocessing

    from nika.engine_protocol import TrialHandle
    from nika.workflows.benchmark import (
        attempt,
        engine_lifecycle,
        trial_execution,
        trial_record,
        trials,
        worker_pool,
    )
    from tests.benchmark.trial_helpers import batch_trial

    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "results"
    task = batch_trial()
    slot = root / "trials" / task.trial_id
    slot.mkdir(parents=True)
    sid = attempt.store_session_id_for_trial(task.trial_id, root)
    vm = tmp_path / "copies" / sid
    vm.mkdir(parents=True)
    monkeypatch.setattr(trial, "trial_dir", lambda key: vm.parent / key)
    monkeypatch.setattr(trial_execution, "firecracker_enabled", lambda: True)
    monkeypatch.setattr(worker_pool, "firecracker_enabled", lambda: True)
    monkeypatch.setattr(
        engine_lifecycle, "recorded_engine", lambda _: {"firecracker": True}
    )
    cleanup = Mock()
    monkeypatch.setattr("nika.benchmark_engine.client.cleanup_sandbox", cleanup)
    proc = Mock(pid=42, exitcode=-9)
    proc.is_alive.side_effect = lambda: not proc.terminate.called

    def spawn(*, target, kwargs):
        generation = "newer" if state == "replaced" else kwargs["vm_generation"]
        (vm / trial.TRIAL_META).write_text(json.dumps({"generation": generation}))
        if state == "uncertain" or state.startswith("cancel"):
            (vm / "unconfirmed-child").touch()
        handle = TrialHandle(
            session_id=sid, trial_dir=str(slot), agent_session_id="agent"
        )
        row = trial_record._write_record(
            handle, {}, engine={}, ready=True, status="running"
        )
        attempt.publish_claim(kwargs["attempt_claim"], row)
        if state == "lost":
            kwargs["worker_state"].value = attempt.WorkerState.OWNERSHIP_LOST
        (slot / "submission.json").write_text('{"answer": 42}')
        return proc

    workers = worker_pool.TrialWorkers()

    def join(_):
        if state == "cancelled" or (
            state == "cancel_during_stop" and proc.terminate.called
        ):
            workers.cancelled = True

    def dispose(*args, **kwargs):
        if state == "interrupt_disposal":
            raise KeyboardInterrupt
        if state == "cancel_during_disposal":
            workers.cancelled = True
        return trial.release_trial(*args, **kwargs)

    proc.join.side_effect = join
    monkeypatch.setattr(worker_pool, "release_trial", dispose)
    error = RuntimeError if state == "disposed" else attempt.TrialChanged
    if state.startswith("cancel") or state == "interrupt_disposal":
        error = KeyboardInterrupt
    with (
        patch.object(
            multiprocessing.get_context("spawn"), "Process", side_effect=spawn
        ),
        patch.object(trial_execution, "score_trial") as grade,
        pytest.raises(error) as raised,
    ):
        worker_pool.run_trial_with_timeout(
            task,
            workers=workers,
            case_timeout=1,
            result_dir=str(root),
            agent_type="mock",
            llm_provider=None,
            model=None,
            max_steps=None,
            session_tag=None,
            release_meta=None,
        )
    row = attempt.verify_claim(slot, attempt.claimed(workers.claims[task.trial_id]))
    assert (slot / "submission.json").read_text() == '{"answer": 42}'
    if state == "disposed":
        assert not vm.exists() and row["outcome"] == "success"
        grade.assert_called_once()
    else:
        if state.startswith("cancel"):
            detail = f"Could not confirm VM removal in {vm}"
            assert any(detail in note for note in raised.value.__notes__)
            assert detail in caplog.text and task.trial_id in caplog.text
        elif state == "uncertain":
            assert isinstance(raised.value.__cause__, vmm.VmmError)
        assert not workers.cleanup_slots()
        # A later scan must not infer disposal from the absence of a local
        # registration, even when the user requests a fresh launch.
        for resume in (True, False):
            scan = trials.scan_trials(trials=[task], result_dir=root, resume=resume)
            assert scan.pending_count == 1 and not scan.runnable
            assert json.loads((slot / "run.json").read_text()) == row
            assert (slot / "submission.json").read_text() == '{"answer": 42}'
        assert vm.exists() and row["status"] == "running"
        assert not row.keys() & {"outcome", "score_status", "end_time"}
        cleanup.assert_not_called()
        grade.assert_not_called()


def test_hung_symptom_check_is_an_infrastructure_failure(monkeypatch):
    """The real client reports its own timeout type, so exercise it here."""
    from nika.remote.config import RemoteConfig, remote_override
    from nika.workflows.benchmark.outcomes import classify_trial_failure

    monkeypatch.setattr(trial, "CASE_SYMPTOM_READY_SEC", 0.5)
    case = Mock(key="img", session_id="case", has_symptom_baseline=True)
    with socket.create_server(("127.0.0.1", 0)) as server:  # accepts, never answers
        config = RemoteConfig(
            enabled=True,
            url=f"http://127.0.0.1:{server.getsockname()[1]}",
            artifact_root="",
            token="t",
        )
        with (
            remote_override(config),
            pytest.raises(vmm.VmmError, match="Symptom probe timed out") as raised,
        ):
            trial._wait_for_case_symptom("s", case)
    assert classify_trial_failure(raised.value) == "infra_failed"
