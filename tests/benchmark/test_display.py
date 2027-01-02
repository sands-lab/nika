"""Unit tests for benchmark run console helpers (Issue #53)."""

from __future__ import annotations

import json
import logging
import sys
import time
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console

from nika.workflows.benchmark import display
from nika.workflows.benchmark.display import (
    BenchmarkProgress,
    RunPlan,
    confirm_run,
    format_run_plan,
    quiet_third_party_logging,
    read_trial_metrics,
)
from nika.workflows.benchmark.trials import expand_trials, scan_trials, trial_dir
from tests.benchmark.trial_helpers import write_valid_trial

pytestmark = pytest.mark.unit


def test_run_plan_shows_all_groups_and_literal_paths(capsys):
    plan = RunPlan(
        5,
        2,
        3,
        "mock",
        "mock-v1",
        "/tmp/results",
        ["simple_bgp/link_down s src=r1 dst=r2 t01", "dc_clos/link_flap m t01"],
        [
            "dc_clos/link_down m t01",
            "dc_clos/link_down m t02",
            "dc_clos/mtu_mismatch m t01",
        ],
        header="Release demo",
        batch_size=2,
        case_count=2,
    )
    assert format_run_plan(plan).splitlines() == [
        "Release demo",
        "Plan: 2/5 run(s) remaining (3 already complete), 2 case(s) × 1 trial(s)/case, batch_size=2, heavy_batch_size=1",
        "Agent: mock  model=mock-v1",
        "Results: /tmp/results",
        "Done (3):",
        *(f"  - {label}" for label in plan.skipped_labels),
        "Pending (2):",
        *(f"  - {label}" for label in plan.pending_labels),
    ]
    display.print_run_plan(replace(plan, result_dir="/tmp/results[/x]"))
    assert "/tmp/results[/x]" in capsys.readouterr().out


def test_format_run_plan_lists_by_default_and_truncates():
    labels = [f"dc_clos/p{i} s t01" for i in range(1, 9)]
    plan = RunPlan(8, 8, 0, "mock", "mock", "/tmp/r", labels)
    text = format_run_plan(plan)
    assert "8/8 run(s) remaining" in text
    assert "8 case(s) × 1 trial(s)/case" in text
    assert "Done: (none)" in text
    assert "Pending (8):" in text
    assert labels[0] in text
    multi = format_run_plan(
        RunPlan(15, 15, 0, "mock", "mock", "/tmp/r", [], case_count=3, n_trials=5)
    )
    assert "3 case(s) × 5 trial(s)/case" in multi
    assert "15/15 run(s) remaining" in multi
    assert "Pending: 15 (use -v to list)" in multi
    sample = format_run_plan(plan, max_labels=3)
    assert "Pending (8):" in sample
    assert "… and 5 more" in sample
    assert labels[0] in sample
    assert labels[3] not in sample
    full = format_run_plan(plan, max_labels=10_000)
    assert "… and" not in full
    assert labels[-1] in full


def test_messages_tail_polls_jsonl(tmp_path):
    path = tmp_path / "messages.jsonl"
    tail = display._MessagesTail(path=path)
    assert tail.poll() == []
    path.write_bytes(
        b'\xef\xbb\xbf{"event":"tool_start","tool":{"name":"exec_shell"},"input":"{}"}\n'
    )
    assert tail.poll() == ["tool  exec_shell"]
    # A writer may split a multibyte character, even between two valid records.
    message = '{"event":"llm_end","text":"done 诊断"}\n'.encode()
    split = message.index("诊".encode()) + 1
    with path.open("ab") as fh:
        fh.write(message[:split])
        fh.flush()
        assert tail.poll() == []
        fh.write(message[split:] + b"\xff\n")
        fh.write(b"[" * 10_000 + b"]" * 10_000 + b'\n{"event":"llm_start"')
    assert tail.poll() == ["assistant  done 诊断"]
    with path.open("ab") as fh:
        fh.write(b"}\n")
    assert tail.poll() == ["llm  start"]
    assert tail.poll() == []
    # A worker may replace a log with a new file of the same size.
    other = tmp_path / "other"
    other.write_bytes(b'{"event":"llm_end"  }'.ljust(path.stat().st_size - 1) + b"\n")
    other.replace(path)
    assert tail.poll() == ["llm  end"]
    # A log rewritten in place can grow past the last byte we read.
    path.write_bytes(b'{"event":"llm_end"}\n')
    assert tail.poll() == ["llm  end"]
    path.write_bytes(b'{"event":"llm_start"}\n')
    assert tail.poll() == ["llm  start"]
    assert tail.poll() == []
    path.write_text(
        "".join(
            json.dumps(row) + "\n"
            for row in (
                {
                    "event": "tool_start",
                    "tool": {"name": "ping_pair"},
                    "input": '{"host_a": "client_0"}',
                },
                {"event": "tool_end"},
                {"event": "llm_end", "text": "Anomaly detected on eth0. " * 20},
            )
        )
    )
    tool, answer = tail.poll()
    assert tool == 'tool  ping_pair  {"host_a": "client_0"}'
    assert answer.startswith("assistant  ") and answer.endswith("…")


def test_dashboard_start_failure_restores_terminal(monkeypatch):
    stdout, stderr, screen = sys.stdout, sys.stderr, StringIO()
    handler = logging.StreamHandler(stderr)
    monkeypatch.setattr(logging.getLogger("terminal"), "handlers", [handler])
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    with (
        patch.object(display, "_console", Console(file=screen, force_terminal=True)),
        patch("threading.Thread.start", side_effect=RuntimeError("thread limit")),
        pytest.raises(RuntimeError, match="thread limit"),
        BenchmarkProgress(1),
    ):
        pytest.fail("dashboard unexpectedly started")
    assert sys.stdout is stdout and sys.stderr is handler.stream is stderr
    assert "\x1b[?25h" in screen.getvalue() and "\x1b[?1049l" in screen.getvalue()


def test_dashboard_shows_active_trials_and_inspect_link(tmp_path) -> None:
    from rich.progress import Progress

    url = "http://127.0.0.1:7580/"
    progress = BenchmarkProgress(
        2,
        agent_type="byo.langgraph",
        model="qwen[blue]",
        case_count=85,
        n_trials=3,
        inspect_url=url,
    )
    progress._use_live = True
    progress._term_size = (120, 36)
    progress._progress = Progress()
    progress._task_id = progress._progress.add_task("trials", total=2)
    first, second = "dc_clos/link_down m t01", "dc_clos/link_flap m t02 [/x]"
    progress.start_trial("a", first, tmp_path / "a")
    progress.start_trial("b", second, tmp_path / "b")
    progress.set_phase("a", "agent")
    dashboard = progress._render()
    console = Console(
        file=StringIO(), record=True, width=120, height=36, force_terminal=True
    )
    console.print(dashboard)
    out = console.export_text()
    assert "runs complete" in out and "phase  agent" in out
    assert out.index(first) < out.index(second)
    assert "agent=byo.langgraph  model=qwen[blue]  85 case(s)×3 trial(s)" in out
    assert "inspect" in out and url in out
    assert any(
        seg.text == "inspect" and seg.style and seg.style.link == url
        for seg in console.render(dashboard)
    )
    progress.finish_trial("a")
    console.print(progress._sessions_layout())
    active = console.export_text()
    assert first not in active and second in active


_RESIZE_CHILD = """
import json, logging, os, sys, time
from pathlib import Path
from nika.workflows.benchmark.display import BenchmarkProgress
root = Path(sys.argv[1])
logger = logging.getLogger("display-test")
logger.propagate = False
logger.addHandler(logging.FileHandler(root / "worker.log"))
with BenchmarkProgress(2, agent_type="mock") as progress:
    logger.warning("file only")
    progress.start_trial("a", "dc_clos/link_down m t01", root)
    progress.set_phase("a", "agent")
    while os.get_terminal_size() != (120, 36):
        with (root / "messages.jsonl").open("a") as fh:
            fh.write(json.dumps({"event": "tool_start", "tool": {"name": "exec"}}) + "\\n")
        time.sleep(0.01)
    time.sleep(0.4)  # Allow a settled frame before the final update.
    progress.finish_trial("a")
print("CHILD_DONE")
"""


def test_dashboard_survives_drag_resize(tmp_path: Path) -> None:
    """A burst of window resizes must not hang the run (real pty)."""
    pty = pytest.importorskip("pty")
    import fcntl
    import os
    import select
    import struct
    import termios

    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - child process
        # Live progress is disabled under pytest; the child is a real terminal run.
        env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
        os.execve(
            sys.executable, [sys.executable, "-c", _RESIZE_CHILD, str(tmp_path)], env
        )

    def set_size(cols: int, rows: int) -> None:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    output = bytearray()
    steps = 0
    try:
        set_size(100, 30)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            # Wait for the actual dashboard. Import time can exceed the entire
            # drag window on CI. The last size tells the child to finish.
            if steps < 200 and (tmp_path / "messages.jsonl").exists():
                set_size(70 + steps % 50, 20 + steps % 15)
                steps += 1
                if steps == 200:
                    set_size(120, 36)
            ready, _, _ = select.select([fd], [], [], 0.003)
            if not ready:
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            output += chunk
    finally:
        os.close(fd)
        if os.waitpid(pid, os.WNOHANG) == (0, 0):
            os.kill(pid, 9)
            os.waitpid(pid, 0)
    assert steps == 200, output[-500:]
    assert b"CHILD_DONE" in output
    assert b"file only" not in output
    assert (tmp_path / "worker.log").read_text().strip() == "file only"
    assert b"1/2 runs complete" in output


@pytest.mark.parametrize(("yes", "tty"), [(True, True), (False, False)])
def test_noninteractive_run_never_prompts(yes, tty):
    with (
        patch.object(sys.stdin, "isatty", return_value=tty),
        patch.object(display.typer, "confirm") as confirm,
    ):
        assert confirm_run(yes=yes)
        confirm.assert_not_called()


def test_rolling_stats_req_rate_and_token_minmax():
    stats = display._RollingStats()
    for steps, source, target, tools in [(10, 100, 20, 3), (30, 300, 40, 5)]:
        stats.observe(
            dict(steps=steps, in_tokens=source, out_tokens=target, tool_calls=tools),
            failed=False,
        )
    stats.observe(
        {"steps": 10**400, "in_tokens": True, "tool_calls": float("inf")}, failed=True
    )
    assert (
        stats.throughput_line(completed=2, elapsed_s=10)
        == "0.20 trials/s  4.00 req/s  avg tools=4.0"
    )
    assert (
        stats.token_line()
        == "in_tok min/avg/max=100/200/300  out_tok min/avg/max=20/30/40"
    )


@pytest.mark.parametrize(
    ("tty", "options", "total"),
    [(False, {}, 2), (True, {"output_mode": "agent"}, 1)],
    ids=["non-tty", "agent-on-tty"],
)
def test_plain_progress_reports_steps_without_alt_screen(
    tmp_path, capsys, tty, options, total, monkeypatch
):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    label = "dc_clos/link_down m t01"
    with (
        patch.object(display, "_console", Console(force_terminal=tty)),
        BenchmarkProgress(total, **options) as progress,
    ):
        assert progress._use_live is False
        progress.start_trial(label, label, tmp_path)
        progress.set_phase(label, "agent")
        (tmp_path / "schedule-events.jsonl").write_bytes(
            b'{"status":"started","summary":"\\ud800"}\n{"status":"completed"}\n'
        )
        assert read_trial_metrics(tmp_path) is None
        (tmp_path / "eval_metrics.json").write_text(
            json.dumps(
                {
                    "in_tokens": 10,
                    "out_tokens": 4,
                    "tool_calls": 2,
                    "steps": 3,
                    "rca_f1": 1.0,
                    "localization_f1": 0.8,
                    "detection_score": 1.0,
                }
            )
        )
        progress.finish_trial(label, metrics=read_trial_metrics(tmp_path))
    out = capsys.readouterr().out
    assert f"→ start  {label}" in out
    assert f"phase  agent  {label}" in out
    assert (
        f"{label} | schedule started �" in out
        and out.count(f"{label} | schedule completed") == 1
    )
    assert "avg tools=2.0" in out
    assert f"✓ done  1/{total}  {label}" in out
    assert "rca=1.000" in out
    assert "avg rca_f1=1.000" in out
    assert "in_tok min/avg/max=10/10/10" in out
    assert f"Progress: 0/{total} complete ({total} remaining)" in out
    assert "\x1b[?1049h" not in out


def test_abandon_keeps_the_other_trial_with_the_same_label(tmp_path, capsys):
    label = "isp_dfn-bwin/healthy s t01"
    with BenchmarkProgress(3, initial_completed=1, output_mode="agent") as progress:
        progress.start_trial("a", label, tmp_path / "a")
        progress.start_trial("b", label, tmp_path / "b")
        progress.abandon_trial("a")
        (tmp_path / "b").mkdir()
        (tmp_path / "b/schedule-events.jsonl").write_text('{"status":"completed"}\n')
        assert progress.completed == 1
        progress.set_completed(2)
        assert progress.completed == 2
        progress.finish_trial("b", failed=True)
        assert progress.completed == 3
    out = capsys.readouterr().out
    assert out.count(f"{label} | schedule completed") == 1
    assert f"✗ fail  3/3  {label}" in out


def test_quiet_third_party_logging_raises_noisy_levels() -> None:
    noisy = logging.getLogger("httpx")
    noisy.setLevel(logging.INFO)
    quiet_third_party_logging()
    assert noisy.level == logging.ERROR
    assert logging.getLogger().level >= logging.WARNING
    assert logging.getLogger("nika.run_config.loader").level == logging.ERROR
    assert logging.getLogger("langchain_core.callbacks.manager").level == logging.ERROR
    assert logging.getLogger("urllib3.connectionpool").level == logging.ERROR


def test_deferred_warnings_panel(capsys, monkeypatch) -> None:
    import warnings

    from nika.utils import warning_capture as wc

    # Reset capture state for isolation.
    monkeypatch.setattr(wc, "_installed", False)
    monkeypatch.setattr(wc, "_counts", {})
    monkeypatch.setattr(wc, "_original_showwarning", None)
    with warnings.catch_warnings():
        wc.install_warning_capture()
        showwarning = warnings.showwarning
    # Bypass the default "once" registry so duplicates are counted.
    for index, message in enumerate(
        ["lifespan incomplete definition demo", "some other actionable warning"]
    ):
        showwarning(UserWarning(message), UserWarning, __file__, index + 1)
    try:
        from pydantic_settings.exceptions import IncompleteFieldDefinitionWarning
    except ImportError:
        pass
    else:
        warning = IncompleteFieldDefinitionWarning(
            "Field 'lifespan' has an incomplete definition"
        )
        showwarning(warning, type(warning), __file__, 3)
    wc.print_deferred_warnings()
    captured = capsys.readouterr()
    assert captured.out == ""
    err = captured.err
    assert "Warnings" in err
    assert "some other actionable warning" in err
    assert "IncompleteFieldDefinitionWarning" not in err
    # Lifespan demo UserWarning also filtered by message heuristic.
    assert "lifespan incomplete definition demo" not in err
    # Second flush is a no-op.
    wc.print_deferred_warnings()
    assert capsys.readouterr().err == ""


def test_ensure_fastmcp_settings_ready_avoids_lifespan_warning() -> None:
    import warnings

    from nika.utils.fastmcp_settings import ensure_fastmcp_settings_ready

    ensure_fastmcp_settings_ready()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        from mcp.server.fastmcp import FastMCP

        FastMCP("nika_settings_ready_test")
    # Match by message: pydantic_settings only ships
    # ``IncompleteFieldDefinitionWarning`` in some releases.
    assert not any("incomplete definition" in str(w.message) for w in caught)


def test_scan_trials_quiet_collapses_skips(tmp_path: Path, capsys) -> None:
    base = dict(scenario="simple_bgp", topo_size="", inject={"src": "r1", "dst": "r2"})
    trials = expand_trials(
        [dict(base, failure=f) for f in ("link_down", "link_flap")], n_trials=1
    )
    write_valid_trial(
        trial_dir(tmp_path, trials[0].case_key, trials[0].trial_index),
        outcome="success",
        session_id=trials[0].trial_id,
    )

    for verbose in (False, True):
        _, pending = scan_trials(
            trials=trials, result_dir=tmp_path, resume=True, verbose=verbose
        )
        out = capsys.readouterr().out
        assert pending == [1]
        assert ("skip (already complete" in out) is verbose
        if not verbose:
            assert "Resuming run: 1/2" in out


def test_live_scores_use_the_release_metric_and_preserve_negative_values(
    tmp_path, capsys
):
    with BenchmarkProgress(
        2, primary_metric="utility", output_mode="agent"
    ) as progress:
        for label, score in [("a", -25), ("b", 5)]:
            progress.start_trial(label, label, tmp_path / label)
            progress.finish_trial(label, metrics={"utility": score})
    lines = capsys.readouterr().out
    assert "utility=-25.000" in lines
    assert "avg utility=-10.000" in lines
    assert "rca_f1" not in lines
