"""Console output for ``nika benchmark run``.

Two modes (``--output-mode``):

- **human** (default): Inspect-style Live dashboard on the alternate screen —
  fixed job panel + per-session trajectory boxes, painter thread, resize
  redraw, final frame on the main screen.
- **agent**: plain line-oriented key logs (start / phase / done / fail /
  scores). No alt-screen, no Rich chrome. Also used automatically when
  stdout is not a TTY.
"""

from __future__ import annotations

import io
import json
import logging
import os
import stat
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Self, TextIO, cast

import typer
from rich.color import ColorSystem
from rich.console import COLOR_SYSTEMS, Console, RenderableType
from rich.layout import Layout
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
)
from rich.segment import Segment
from rich.style import Style
from rich.table import Table
from rich.text import Text

from agent.runtime.contract import MESSAGES_FILENAME
from nika.inspect.models import ScheduleProgress
from nika.inspect.schedule import format_schedule_event, read_schedule_progress
from nika.utils.trace_events import decode_jsonl_bytes, event_name, tool_name
from nika.utils.warning_capture import (
    apply_worker_warning_env as apply_worker_warning_env,
)
from nika.utils.warning_capture import (
    install_warning_capture as install_warning_capture,
)
from nika.workflows.benchmark.display_stats import RollingStats as _RollingStats
from nika.workflows.leaderboard.schema import PRIMARY_METRIC

OutputMode = Literal["human", "agent"]

_console = Console()

_RECENT_KEEP = 4
_TRAJ_KEEP = 8
# Spinner / elapsed-time refresh interval.
_TICK_S = 0.5
# Painter wake-up interval for terminal-size polling and event coalescing.
_POLL_S = 0.1
# Redraw only after the size stays unchanged this long (window drag-resize).
_RESIZE_SETTLE_S = 0.2
# Rewrite every row periodically to heal output that bypassed the dashboard
# (e.g. spawn workers writing straight to the tty).
_FULL_REDRAW_S = 5.0
# DEC private mode 2026: the terminal presents the frame atomically.
# Terminals without support ignore it.
_SYNC_BEGIN = "\x1b[?2026h"
_SYNC_END = "\x1b[?2026l"
# Default preflight list length (Done + Pending). ``-v`` uses a large cap.
_DEFAULT_PLAN_LABELS = 24
_TRAJ_TRUNCATE = 72
_LOG_TRUNCATE = 96
# Fixed dashboard chrome (rows). Session boxes share the remainder.
# job = borders(2) + subtitle/progress/stats/tokens(4) + recent log lines.
_JOB_LAYOUT_ROWS = 8 + _RECENT_KEEP
_SESSION_MIN_ROWS = 7


def _read_terminal_size() -> tuple[int, int] | None:
    """Return current ``(columns, lines)`` or None if unavailable."""
    for fd in (1, 0, 2):
        try:
            size = os.get_terminal_size(fd)
        except OSError:
            continue
        if size.columns > 0 and size.lines > 0:
            return (size.columns, size.lines)
    return None


def quiet_third_party_logging() -> None:
    """Silence noisy loggers / library warnings for Live-safe runs."""
    from nika.utils.warning_capture import (
        ignore_known_library_warnings,
        quiet_noisy_loggers,
        warning_capture_installed,
    )

    quiet_noisy_loggers()
    if not warning_capture_installed():
        ignore_known_library_warnings()


def print_deferred_warnings(*, output_mode: OutputMode = "human") -> None:
    from nika.utils.warning_capture import print_deferred_warnings as _print

    _print(plain=output_mode == "agent")


@dataclass(frozen=True)
class RunPlan:
    """Preflight summary shown before a batch/release run starts."""

    total_trials: int
    pending_count: int
    skipped_count: int
    agent_type: str
    model: str | None
    result_dir: str
    pending_labels: Sequence[str]
    skipped_labels: Sequence[str] = ()
    header: str | None = None
    batch_size: int = 1
    heavy_batch_size: int = 1
    case_count: int | None = None
    n_trials: int = 1


def format_run_plan(plan: RunPlan, *, max_labels: int = _DEFAULT_PLAN_LABELS) -> str:
    """Return a multi-line plan string (no trailing newline)."""
    lines: list[str] = []
    if plan.header:
        lines.append(plan.header)
    n_trials = max(1, int(plan.n_trials))
    case_count = plan.case_count
    if case_count is None:
        case_count = max(1, plan.total_trials // n_trials)
    full_grid = case_count * n_trials
    scope = (
        f"{case_count} case(s), {plan.total_trials} of {full_grid} trial(s) selected"
        if plan.total_trials < full_grid
        else f"{case_count} case(s) × {n_trials} trial(s)/case"
    )
    lines.append(
        f"Plan: {plan.pending_count}/{plan.total_trials} run(s) remaining "
        f"({plan.skipped_count} already complete), "
        f"{scope}, "
        f"batch_size={plan.batch_size}, "
        f"heavy_batch_size={plan.heavy_batch_size}"
    )
    lines.append(
        f"Agent: {plan.agent_type}" + (f"  model={plan.model}" if plan.model else "")
    )
    lines.append(f"Results: {plan.result_dir}")
    limit = max(0, int(max_labels))
    for title, labels, count in (
        ("Done", plan.skipped_labels, plan.skipped_count),
        ("Pending", plan.pending_labels, plan.pending_count),
    ):
        shown = labels[:limit]
        if count <= 0 and not labels:
            lines.append(f"{title}: (none)")
        elif not shown and count > 0:
            lines.append(f"{title}: {count} (use -v to list)")
        else:
            lines.append(f"{title} ({count}):")
            lines.extend(f"  - {label}" for label in shown)
            if count > len(shown):
                lines.append(f"  … and {count - len(shown)} more")
    return "\n".join(lines)


def print_run_plan(
    plan: RunPlan,
    *,
    max_labels: int = _DEFAULT_PLAN_LABELS,
    output_mode: OutputMode = "human",
) -> None:
    text = format_run_plan(plan, max_labels=max_labels)
    if output_mode == "agent":
        print(text)
    else:
        _console.print(text, markup=False)


def confirm_run(*, yes: bool) -> bool:
    """Return True if the run should proceed.

    Skips the prompt when ``yes`` is set or stdin is not a TTY (CI / pipes).
    """
    if yes or not sys.stdin.isatty():
        return True
    return bool(typer.confirm("Proceed with this benchmark run?", default=True))


def confirm_release_drift(warning: str, *, yes: bool) -> bool:
    """Print a release drift warning; ask to continue (default No) on a TTY.

    With ``yes`` or without a TTY the run continues after the warning.
    """
    _console.print(Text(f"⚠ {warning}", style="yellow"))
    if yes or not sys.stdin.isatty():
        return True
    return bool(typer.confirm("Continue anyway?", default=False))


def print_inspect_hint(
    result_dir: str | Path,
    *,
    url: str | None = None,
    output_mode: OutputMode = "human",
) -> None:
    if url and output_mode == "human":
        hint = Text("Browse trajectories: ", style="dim")
        hint.append(url, style=Style(link=url, color="cyan"))
        _console.print(hint)
        return
    target = url or f"nika inspect --result-dir {result_dir}"
    text = f"Browse trajectories: {target}"
    if output_mode == "agent":
        print(text)
    else:
        _console.print(text, markup=False)


def _expiry_text(expires_at: str | None) -> str:
    if not expires_at:
        return ""
    try:
        when = datetime.fromisoformat(expires_at).astimezone()
    except (ValueError, TypeError, OSError, OverflowError):
        return ""
    return f"expires {when:%Y-%m-%d %H:%M %Z}"


def print_dashboard_link(
    record: dict[str, Any], *, output_mode: OutputMode = "human"
) -> None:
    """Print the run's shared Grafana dashboard link (``nika.metrics.share``)."""
    url = str(record["url"])
    expiry = _expiry_text(record.get("expires_at"))
    name = record.get("run_name")
    if output_mode == "agent":
        label = f"Dashboard ({name})" if name else "Dashboard"
        print(f"{label}: {url}" + (f" ({expiry})" if expiry else ""))
        return
    hint = Text("📊 Live dashboard", style="bold")
    if name:
        hint.append(f" · {name}", style="bold cyan")
    hint.append(": ", style="bold")
    hint.append(url, style=Style(link=url, color="cyan"))
    if expiry:
        hint.append(f"  ({expiry})", style="dim")
    # One line, so the link copies intact.
    _console.print(hint, soft_wrap=True)


def vprint(verbose: bool, message: str) -> None:
    """Print only in verbose mode."""
    if verbose:
        print(message)


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_trajectory_event(event: dict[str, Any]) -> str | None:
    """Compact one ``messages.jsonl`` event for the session panel."""
    kind = event_name(event)
    if kind == "tool_start":
        name = tool_name(event)
        data = event.get("input") or ""
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False, default=str)
        detail = _truncate(" ".join(str(data).split()), _TRAJ_TRUNCATE)
        return f"tool  {name or 'tool'}" + (
            f"  {detail}" if detail and detail != "{}" else ""
        )
    if kind == "llm_start":
        return "llm  start"
    if kind == "llm_end":
        text = event.get("text") or event.get("content") or ""
        if not text:
            return "llm  end"
        return "assistant  " + _truncate(" ".join(str(text).split()), _TRAJ_TRUNCATE)
    if kind == "diagnosis_frozen":
        return "event  diagnosis_frozen"
    return None


@dataclass
class _MessagesTail:
    """Byte-offset tail of ``messages.jsonl`` for one trial session."""

    path: Path
    formatter: Callable[[dict[str, Any]], str | None] = format_trajectory_event
    offset: int = 0
    pending: bytes = b""
    identity: tuple[int, int, int] | None = None
    suffix: bytes = b""

    def poll(self) -> list[str]:
        """Decode complete records only. Appends can split a UTF-8 character."""
        try:
            current = self.path.stat(follow_symlinks=False)
            if not stat.S_ISREG(current.st_mode):
                return []
            identity = (current.st_dev, current.st_ino, current.st_mtime_ns)
            if current.st_size == self.offset and identity == self.identity:
                return []
            with self.path.open("rb") as fh:
                # An unlink followed by recreation can reuse the inode. Check
                # the bytes at the old boundary before treating growth as append.
                if (
                    self.identity
                    and identity[:2] == self.identity[:2]
                    and current.st_size >= self.offset
                ):
                    fh.seek(self.offset - len(self.suffix))
                    if fh.read(len(self.suffix)) != self.suffix:
                        fh.seek(0)
                if fh.tell() == 0:
                    self.pending = self.suffix = b""
                data = fh.read()
                self.offset = fh.tell()
                self.identity = identity
                self.suffix = (self.suffix + data[-64:])[-64:]
                *records, self.pending = (self.pending + data).split(b"\n")
        except OSError:
            return []
        lines = []
        for raw in records:
            try:
                event = decode_jsonl_bytes(raw)
                if event is not None and (line := self.formatter(event)):
                    lines.append(line)
            except (ValueError, TypeError, OverflowError, RecursionError):
                # A malformed event must not abort a trial or hide later records.
                continue
        return lines


@dataclass
class _SessionState:
    label: str
    session_dir: Path
    schedule_tail: _MessagesTail
    tail: _MessagesTail | None
    phase: str = "running"
    started: float = field(default_factory=time.monotonic)
    schedule: ScheduleProgress | None = None
    feed: deque[str] = field(default_factory=lambda: deque(maxlen=_TRAJ_KEEP))


def _fmt_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _line_to_ansi(line: list[Segment], color_system: ColorSystem | None) -> str:
    return "".join(
        segment.style.render(segment.text, color_system=color_system)
        if segment.style and color_system is not None
        else segment.text
        for segment in line
        if not segment.control
    )


class _LineSink(io.TextIOBase):
    """Line-buffered stand-in for stdout/stderr while the dashboard is up."""

    def __init__(self, emit: Callable[[str], None]) -> None:
        self._emit = emit
        self._buf = ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self._buf += text
        *lines, self._buf = self._buf.split("\n")
        for line in lines:
            if line.strip():
                self._emit(line.rstrip())
        return len(text)


class _StreamRedirector:
    """Scoped terminal stream and logging-handler redirector for Live display."""

    def __init__(self, emit: Callable[[str], None]) -> None:
        self._emit = emit
        self._saved_streams: tuple[TextIO, TextIO] | None = None
        self._saved_handlers: list[tuple[logging.StreamHandler, TextIO]] = []

    def enter(self) -> None:
        if self._saved_streams is not None:
            return
        stdout, stderr = self._saved_streams = (sys.stdout, sys.stderr)
        sink = cast(TextIO, _LineSink(self._emit))
        sys.stdout = sys.stderr = sink
        # FileHandler also subclasses StreamHandler. Redirect only handlers
        # still bound to the terminal, leaving files and custom sinks alone.
        for logger in (
            logging.getLogger(),
            *logging.Logger.manager.loggerDict.values(),
        ):
            if not isinstance(logger, logging.Logger):
                continue
            for handler in logger.handlers:
                if not isinstance(handler, logging.StreamHandler):
                    continue
                stream = handler.stream
                if stream is stdout or stream is stderr:
                    handler.stream = sink
                    self._saved_handlers.append((handler, stream))

    def exit(self) -> None:
        if self._saved_streams is not None:
            sys.stdout, sys.stderr = self._saved_streams
            self._saved_streams = None
        for handler, stream in self._saved_handlers:
            # A handler may have closed while the dashboard was active.
            with suppress(Exception):
                handler.stream = stream
        self._saved_handlers.clear()


class BenchmarkProgress:
    """Progress reporter for batch runs.

    ``output_mode="human"`` on a TTY opens the Live dashboard; ``"agent"``
    (or a non-TTY) prints plain start/phase/done lines.
    """

    def __init__(
        self,
        total: int,
        *,
        initial_completed: int = 0,
        primary_metric: str = PRIMARY_METRIC,
        agent_type: str | None = None,
        model: str | None = None,
        case_count: int | None = None,
        n_trials: int = 1,
        inspect_url: str | None = None,
        dashboard_url: str | None = None,
        output_mode: OutputMode = "human",
    ) -> None:
        self.total = max(0, int(total))
        self.completed = max(0, int(initial_completed))
        self._agent_type = agent_type
        self._model = model
        self._case_count = case_count
        self._n_trials = max(1, int(n_trials))
        self._inspect_url = inspect_url
        self._dashboard_url = dashboard_url
        self._stats = _RollingStats(primary_metric)
        self._started = time.monotonic()
        self._sessions: dict[str, _SessionState] = {}
        self._recent: deque[str] = deque(maxlen=_RECENT_KEEP)
        self._progress: Progress | None = None
        self._task_id: TaskID | None = None
        # Pytest captures/closes stdio; Live redirect then breaks Kathara/logging.
        under_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        self._use_live = (
            output_mode == "human"
            and _console.is_terminal
            and self.total > 0
            and not under_pytest
        )
        # RLock: stray prints captured during Live re-enter via ``log``.
        self._lock = threading.RLock()
        self._term_size: tuple[int, int] | None = None
        # Painter state. Trial threads only set ``_wake``; all terminal I/O
        # happens on the painter thread so a blocked tty never stalls a trial.
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._io_lock = threading.Lock()
        self._painter: threading.Thread | None = None
        self._frame: list[str] | None = None
        self._frame_size: tuple[int, int] | None = None
        self._last_full = 0.0
        self._out: TextIO | None = None
        self._redirector = _StreamRedirector(self._capture_line)
        self._captured: list[str] = []

    def __enter__(self) -> Self:
        quiet_third_party_logging()
        if not self.total:
            return self
        if self._use_live:
            self._progress = Progress(
                SpinnerColumn(),
                TextColumn("{task.description}"),
                # bar_width=None → flex with terminal width on resize
                BarColumn(bar_width=None),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                console=_console,
                transient=True,
                expand=True,
            )
            self._task_id = self._progress.add_task(
                "runs", total=self.total, completed=self.completed
            )
            target, name = self._paint_loop, "paint"
        else:
            print(
                f"Progress: {self.completed}/{self.total} complete "
                f"({self.total - self.completed} remaining)"
            )
            print(self._stats.score_line())
            if self._inspect_url:
                print(f"Inspect: {self._inspect_url}")
            target, name = self._plain_poll_loop, "poll"

        self._stop.clear()
        painter = threading.Thread(
            target=target, name=f"nika-benchmark-progress-{name}", daemon=True
        )
        try:
            if self._use_live:
                self._out = sys.stdout
                _console.set_alt_screen(True)
                _console.show_cursor(False)
                self._redirect_streams()
            painter.start()
            self._painter = painter
        except BaseException:
            # A failed __enter__ receives no __exit__ from the caller.
            self._close(interrupted=True)
            raise
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._close(interrupted=isinstance(exc, KeyboardInterrupt))

    def _close(self, *, interrupted: bool) -> None:
        self._stop.set()
        self._wake.set()
        if self._painter is not None:
            self._painter.join(timeout=1.0)
            self._painter = None
        if self._out is None:
            with self._lock:
                self._poll_trajectories()
            return
        self._restore_streams()
        # A painter stuck on a blocked tty still holds the lock; do not wait
        # on it forever during Ctrl+C.
        acquired = self._io_lock.acquire(timeout=1.0)
        try:
            _console.show_cursor(True)
            _console.set_alt_screen(False)
            if not interrupted:
                _console.print(self._snapshot())
            for line in self._captured:
                print(line)
        except Exception:  # noqa: BLE001 - teardown must not block Ctrl+C
            pass
        finally:
            if acquired:
                self._io_lock.release()
            self._out = None
            self._progress = None
            self._task_id = None

    def _redirect_streams(self) -> None:
        self._redirector.enter()

    def _restore_streams(self) -> None:
        self._redirector.exit()

    def _capture_line(self, line: str) -> None:
        with self._lock:
            self._captured.append(line)
        self.log(line)

    def _paint_loop(self) -> None:
        """Poll terminal size to coalesce drag events without SIGWINCH lock re-entry."""
        seen = _read_terminal_size() or (80, 24)
        seen_at = time.monotonic() - _RESIZE_SETTLE_S
        pending = True
        last_paint = 0.0
        while not self._stop.is_set():
            if self._wake.wait(timeout=_POLL_S):
                self._wake.clear()
                pending = True
            if self._stop.is_set():
                break
            now = time.monotonic()
            size = _read_terminal_size() or seen
            if size != seen:
                seen, seen_at = size, now
            resized = size != self._frame_size
            if resized and now - seen_at < _RESIZE_SETTLE_S:
                continue  # still dragging
            if not (pending or resized or now - last_paint >= _TICK_S):
                continue
            pending = False
            last_paint = now
            try:
                self._paint(size)
            except Exception:  # noqa: BLE001 - next paint does a full redraw
                self._frame = None

    def _snapshot(self) -> RenderableType:
        with self._lock:
            assert self._progress is not None and self._task_id is not None
            self._poll_trajectories()
            self._progress.update(self._task_id, completed=self.completed)
            return self._render()

    def _paint(self, size: tuple[int, int]) -> None:
        if self._out is None:
            return
        width, height = self._term_size = size
        renderable = self._snapshot()
        options = _console.options.update_dimensions(width, height)
        lines = Segment.set_shape(
            _console.render_lines(renderable, options, pad=True), width, height
        )
        color_system = COLOR_SYSTEMS.get(_console.color_system or "")
        frame = [_line_to_ansi(line, color_system) for line in lines]

        now = time.monotonic()
        resized = self._frame is None or self._frame_size != size
        full = resized or now - self._last_full >= _FULL_REDRAW_S
        chunks = [_SYNC_BEGIN]
        if resized:
            # Reflow after a resize leaves wrapped junk; clear once, then draw.
            chunks.append("\x1b[H\x1b[2J")
        prev = self._frame or []
        for row, text in enumerate(frame):
            if full or row >= len(prev) or prev[row] != text:
                chunks.append(f"\x1b[{row + 1};1H{text}")
        chunks.append(_SYNC_END)
        if len(chunks) == 2:
            return
        with self._io_lock:
            if self._stop.is_set():
                return
            self._out.write("".join(chunks))
            self._out.flush()
        self._frame = frame
        self._frame_size = size
        if full:
            self._last_full = now

    def start_trial(self, trial_id: str, label: str, session_dir: Path) -> None:
        """Attach each trial's streams once. Display labels need not be unique."""
        with self._lock:
            self._sessions[trial_id] = _SessionState(
                label,
                session_dir,
                schedule_tail=_MessagesTail(
                    session_dir / "schedule-events.jsonl",
                    formatter=format_schedule_event,
                ),
                tail=_MessagesTail(session_dir / MESSAGES_FILENAME)
                if self._use_live
                else None,
            )
            if not self._use_live:
                print(f"→ start  {label}")
        self._wake.set()

    def set_phase(self, trial_id: str, phase: str) -> None:
        with self._lock:
            state = self._sessions[trial_id]
            state.phase = phase
            if not self._use_live:
                print(f"  phase  {phase}  {state.label}")
        self._wake.set()

    def abandon_trial(self, trial_id: str) -> None:
        """Drop an incomplete trial without advancing the counter."""
        with self._lock:
            self._sessions.pop(trial_id, None)
        self._wake.set()

    def set_completed(self, completed: int) -> None:
        """Resync the progress counter from on-disk counted trials (e.g. retries)."""
        with self._lock:
            self.completed = min(self.total, max(0, int(completed)))
        self._wake.set()

    def finish_trial(
        self,
        trial_id: str,
        *,
        metrics: dict[str, Any] | None = None,
        failed: bool = False,
    ) -> None:
        with self._lock:
            state = self._sessions.pop(trial_id, None)
            if state is None:
                return
            self._poll_session(state)
            suffix = self._stats.observe(metrics, failed=failed)
            self.completed = min(self.total, self.completed + 1)
            mark = "✗ fail" if failed else "✓ done"
            line = f"{mark}  {self.completed}/{self.total}  {state.label}" + suffix
            self._recent.append(line)
            if not self._use_live:
                print(line)
                print(f"  {self._stats.score_line()}")
                print(f"  {self._throughput()}")
                print(f"  {self._stats.token_line()}")
        self._wake.set()

    def log(self, message: str) -> None:
        with self._lock:
            self._recent.append(message)
            if not self._use_live:
                print(message)
        self._wake.set()

    def _poll_trajectories(self) -> None:
        for state in self._sessions.values():
            self._poll_session(state)

    def _poll_session(self, state: _SessionState) -> None:
        events = state.schedule_tail.poll()
        if not self._use_live:
            for line in events:
                print(f"  {state.label} | {line}", flush=True)
            return
        state.feed.extend(events)
        if state.tail is not None:
            state.feed.extend(state.tail.poll())
        try:
            state.schedule = read_schedule_progress(state.session_dir)
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            # A concurrently written schedule can still be incomplete.
            state.schedule = None

    def _plain_poll_loop(self) -> None:
        while not self._stop.wait(_TICK_S):
            with self._lock:
                self._poll_trajectories()

    def _throughput(self) -> str:
        return self._stats.throughput_line(
            completed=self.completed, elapsed_s=time.monotonic() - self._started
        )

    def _job_panel(self) -> Panel:
        assert self._progress is not None

        def pair(left: Text, right: Text) -> Table:
            row = Table.grid(expand=True)
            row.add_column()
            row.add_column(justify="right", no_wrap=True, overflow="ellipsis")
            row.add_row(left, right)
            return row

        label = f"agent={self._agent_type}" if self._agent_type else "benchmark"
        if self._agent_type and self._model:
            label += f"  model={self._model}"
        cases = self._case_count
        if cases is None:
            cases = max(1, self.total // self._n_trials) if self.total else 0
        label += f"  {cases} case(s)×{self._n_trials} trial(s)"
        links = Text()
        for title, url in (
            ("📊 dashboard", self._dashboard_url),
            ("inspect", self._inspect_url),
        ):
            if url:
                if links:
                    links.append("  ")
                links.append(title, style=Style(link=url, color="cyan", underline=True))
        if self._inspect_url:
            links.append(f"  {self._inspect_url}", style="dim")
        throughput = self._throughput()
        body = Table.grid(expand=True)
        body.add_column()
        body.add_row(pair(Text(label), links or Text(throughput)))
        body.add_row(self._progress)
        body.add_row(
            pair(
                Text(self._stats.score_line()),
                Text(throughput if links else "", style="dim"),
            )
        )
        body.add_row(Text(self._stats.token_line(), style="dim"))
        for _ in range(_RECENT_KEEP - len(self._recent)):
            body.add_row(Text(" "))
        for line in self._recent:
            body.add_row(Text(_truncate(line, _LOG_TRUNCATE), style="dim"))

        title = f"{self.completed}/{self.total} runs complete"
        return Panel(
            body,
            title=Text(title, style="bold"),
            title_align="left",
            expand=True,
            border_style="blue",
        )

    def _session_scroll_panel(self, state: _SessionState, *, box_rows: int) -> Panel:
        """Keep the newest events at the bottom of the fixed-height session box."""
        label, phase, schedule = state.label, state.phase, state.schedule
        if schedule and schedule.agent_actual_start is None and phase == "agent":
            phase = "schedule: waiting for agent"
        header = f"phase  {phase} · {_fmt_elapsed(time.monotonic() - state.started)}"
        # Borders and phase occupy three rows. Reserve a row for the schedule.
        rows = min(_TRAJ_KEEP, box_rows - 3) - int(schedule is not None)
        shown = list(state.feed)[-rows:]
        scroll_lines = [""] * (rows - len(shown)) + shown

        body = Table.grid(expand=True)
        body.add_column(no_wrap=True, overflow="ellipsis")
        body.add_row(Text(header, style="bold"))
        if schedule:
            summary = (
                f"schedule {schedule.state} · +{schedule.elapsed_sec:.1f}s · "
                f"{schedule.completed_operations}/{schedule.total_operations} operations · "
                f"{schedule.active_occurrences} active"
            )
            if schedule.next_label:
                summary += f" · next +{schedule.next_at:g}s: {schedule.next_label}"
            body.add_row(Text(summary, style="cyan"))
        for line in scroll_lines:
            body.add_row(
                Text(f"  {line}" if line else " ", style="dim" if not line else "")
            )

        title = _truncate(label, 64)
        return Panel(
            body,
            title=Text(title, style="bold"),
            title_align="left",
            expand=True,
            border_style="cyan",
            height=box_rows,
        )

    def _sessions_layout(self) -> Layout:
        size = self._term_size or _read_terminal_size() or (80, 28)
        available = max(16, size[1] - 1) - _JOB_LAYOUT_ROWS
        box_rows = max(_SESSION_MIN_ROWS, available // max(1, len(self._sessions)))
        if not self._sessions:
            idle = Panel(
                Text("— idle —", style="dim"),
                title="[bold]Sessions[/bold]",
                title_align="left",
                border_style="cyan",
                height=box_rows,
            )
            return Layout(idle, name="sessions")
        region = Layout(name="sessions")
        region.split_column(
            *(
                Layout(
                    self._session_scroll_panel(state, box_rows=box_rows),
                    name=f"session-{index}",
                    size=box_rows,
                )
                for index, state in enumerate(self._sessions.values())
            )
        )
        return region

    def _render(self) -> RenderableType:
        assert self._progress is not None
        root = Layout(name="root")
        root.split_column(
            Layout(self._job_panel(), name="job", size=_JOB_LAYOUT_ROWS),
            self._sessions_layout(),
        )
        return root


def read_trial_metrics(session_dir: str | Path) -> dict[str, Any] | None:
    """Best-effort load of ``eval_metrics.json`` from a trial directory."""
    path = Path(session_dir) / "eval_metrics.json"
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None
