"""Resource limits for package setup, worker diagnostics and trace shutdown."""

import asyncio
import os
import signal
import subprocess
import sys
import threading
from unittest.mock import Mock, patch

import pytest

from agent.cli.worker_common import run_cli
from nika.agents.sandbox import npm, wheels
from nika.agents.sandbox.workspace import TraceMirror, write_workspace_bytes

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("step", ["probe", "download", "npm"])
def test_package_deadlines_and_cache(step, tmp_path, monkeypatch):
    monkeypatch.setattr(wheels, "cache_dir", lambda: tmp_path)
    monkeypatch.setattr(wheels.shutil, "which", lambda name: sys.executable)
    with patch.object(subprocess, "Popen") as spawn, patch.object(os, "killpg") as kill:
        child = spawn.return_value.__enter__.return_value
        child.communicate.side_effect = subprocess.TimeoutExpired("package", 1)
        with pytest.raises(RuntimeError, match="timed out"):
            if step == "probe":
                wheels._host_pip()
            elif step == "download":
                monkeypatch.setattr(wheels, "_host_pip", lambda: ["pip"])
                wheels._pip_download(tmp_path, "runtime", [])
            else:
                npm._npm_install(tmp_path, ["example@1"])
        assert 0 < child.communicate.call_args.kwargs["timeout"] <= 900
        args = spawn.call_args.kwargs
        assert args["start_new_session"]
        for key in ("PIP_CACHE_DIR", "UV_CACHE_DIR", "npm_config_cache"):
            assert args["env"][key].startswith(str(tmp_path) + "/")
        kill.assert_called_once_with(child.pid, signal.SIGKILL)


def test_cli_drains_stderr_while_reading_stdout(tmp_path):
    lines = []
    command = [
        sys.executable,
        "-c",
        "import sys; sys.stderr.write('x'*1000000+'last'); print('done')",
    ]
    code, tail = asyncio.run(
        asyncio.wait_for(
            run_cli(
                command, env=dict(os.environ), cwd=tmp_path, handle_line=lines.append
            ),
            timeout=10,
        )
    )
    assert code == 0 and lines == ["done"]
    assert len(tail) <= 256 * 1024
    assert tail.startswith("[stderr truncated]") and tail.endswith("last")


def test_e2b_fragments_and_cancellation():
    from nika.agents.sandbox.e2b.backend import _CommandProcess, _LineSplitter

    rows = []
    splitter = _LineSplitter(rows.append)
    data = "a" * (3 * splitter.LIMIT) + "end\nlast"
    splitter.feed(data)
    splitter.flush()
    assert "".join(rows) == data
    assert max(map(len, rows)) <= splitter.LIMIT

    sandbox = Mock()
    entered = threading.Event()

    def stream(*, on_stdout, on_stderr):
        on_stdout("line\n" * 64)
        entered.set()
        on_stderr("error\n")
        return Mock(exit_code=1)

    sandbox.commands.run.return_value.wait.side_effect = stream
    proc = _CommandProcess(sandbox, "run")
    try:
        assert entered.wait(3)
        assert proc._lines.full()
    finally:
        proc.kill()
        proc._thread.join(2)
    assert not proc._thread.is_alive()
    assert list(proc.stdout) == []


def test_final_refresh_failure_keeps_local_batch(tmp_path, caplog):
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.write_text('{"phase":"diagnosis","event":"tool_end"}\n')
    mirror = TraceMirror(source, dest)
    mirror.refresh = Mock(side_effect=OSError("lost connection"))
    mirror.stop()
    assert mirror.incomplete and "lost connection" in caplog.text
    assert dest.read_text() == source.read_text()


def test_stalled_refresh_cannot_write_after_stop(tmp_path):
    source, dest = tmp_path / "source", tmp_path / "dest"
    entered, release = threading.Event(), threading.Event()

    def refresh():
        entered.set()
        release.wait(5)
        write_workspace_bytes(source, b'{"phase":"diagnosis","event":"tool_end"}\n')

    mirror = TraceMirror(source, dest)
    mirror.refresh = refresh
    mirror.POLL_SECONDS = 0.001
    mirror.STOP_TIMEOUT = 0.05
    mirror.start()
    try:
        assert entered.wait(1)
        mirror.stop()
        assert mirror.incomplete
        source.write_text("new owner")
    finally:
        release.set()
        mirror._thread.join(1)
    assert source.read_text() == "new owner"
    assert not dest.exists()


def test_stalled_append_and_refresh_preserve_reused_paths(tmp_path, monkeypatch):
    import shutil
    import time
    from pathlib import Path

    # 1. Stall inside destination open during append_jsonl_lines and replace dest dir + file.
    ws_dir = tmp_path / "ws1"
    dest_dir = tmp_path / "dest1"
    ws_dir.mkdir()
    dest_dir.mkdir()
    source, dest = ws_dir / "messages.jsonl", dest_dir / "messages.jsonl"
    source.write_text('{"phase":"diagnosis","event":"tool_end"}\n')
    entered, release = threading.Event(), threading.Event()
    orig_open = os.open

    def stalled_dest_open(path, flags, *args, **kwargs):
        if Path(path).name == dest.name and kwargs.get("dir_fd") is not None:
            entered.set()
            release.wait(5)
        return orig_open(path, flags, *args, **kwargs)

    mirror = TraceMirror(source, dest)
    mirror.POLL_SECONDS = 0.001
    mirror.STOP_TIMEOUT = 0.04
    with monkeypatch.context() as mp:
        mp.setattr(os, "open", stalled_dest_open)
        mirror.start()
        try:
            assert entered.wait(2)
            started = time.monotonic()
            mirror.stop()
            assert time.monotonic() - started < 0.5
            assert mirror.incomplete and mirror._released.is_set()
            shutil.rmtree(dest_dir)
            dest_dir.mkdir()
            dest.write_text("new-owner-trace\n")
        finally:
            release.set()
            mirror._thread.join(2)
    assert dest.read_text() == "new-owner-trace\n"

    # 2. Stall inside write_refresh and replace ONLY the workspace file in the same dir.
    ws_dir2 = tmp_path / "ws2"
    dest_dir2 = tmp_path / "dest2"
    ws_dir2.mkdir()
    dest_dir2.mkdir()
    source2, dest2 = ws_dir2 / "messages.jsonl", dest_dir2 / "messages.jsonl"
    entered2, release2 = threading.Event(), threading.Event()
    mirror2 = TraceMirror(source2, dest2)
    orig_write_refresh = mirror2.write_refresh

    def stalled_write_refresh(path, data):
        entered2.set()
        release2.wait(5)
        orig_write_refresh(path, data)

    mirror2.write_refresh = stalled_write_refresh
    mirror2.refresh = lambda: write_workspace_bytes(
        source2, b'{"phase":"diagnosis","event":"tool_end"}\n'
    )
    mirror2.POLL_SECONDS = 0.001
    mirror2.STOP_TIMEOUT = 0.04
    mirror2.start()
    try:
        assert entered2.wait(2)
        started = time.monotonic()
        mirror2.stop()
        assert time.monotonic() - started < 0.5
        assert mirror2.incomplete and mirror2._released.is_set()
        source2.write_text("new-owner-same-dir\n")
        dest2.write_text("new-owner-trace-same-dir\n")
    finally:
        release2.set()
        mirror2._thread.join(2)
    assert source2.read_text() == "new-owner-same-dir\n"
    assert dest2.read_text() == "new-owner-trace-same-dir\n"

    # 3. Active refresh buffers trace in memory and mirrors it to dest without writing source.
    ws_dir3 = tmp_path / "ws3"
    dest_dir3 = tmp_path / "dest3"
    ws_dir3.mkdir()
    dest_dir3.mkdir()
    source3, dest3 = ws_dir3 / "messages.jsonl", dest_dir3 / "messages.jsonl"
    mirror3 = TraceMirror(source3, dest3)
    mirror3.refresh = lambda: write_workspace_bytes(
        source3, b'{"phase":"diagnosis","event":"tool_end"}\n'
    )
    mirror3.sync()
    assert not source3.exists()
    assert dest3.read_text() == '{"phase":"diagnosis","event":"tool_end"}\n'
