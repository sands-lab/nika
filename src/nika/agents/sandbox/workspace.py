"""Ephemeral per-task workspace preparation and artifact collection."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO
from weakref import finalize

import agent
from agent.protocols import DIAGNOSIS, PHASES
from agent.runtime.contract import (
    MESSAGES_FILENAME,
    RUNTIME_ENV_FILENAME,
    SESSION_TOKEN_HEADER,
    SKILLS_DIRNAME,
    TASK_FILENAME,
    TEST_SKILL_NAME,
)
from nika.agents.sandbox.constants import MANIFEST_FILENAME
from nika.utils.session_artifacts import append_jsonl_lines, is_artifact_id

logger = logging.getLogger(__name__)
_OWNER_ATTR = "user.workspace.owner"

# Host-only live-test override. Never copied into the sandbox.
TEST_INCLUDE_SKILL_ENV = "NIKA_TEST_INCLUDE_SKILL"

_AGENT_PACKAGE_DIR = Path(agent.__file__).resolve().parent
# The agent package's skill library, copied into workspaces with skills enabled.
_SKILLS_ROOT = _AGENT_PACKAGE_DIR / "skills"
# The live-test skill sits under tests/, outside the skill library, so a
# workspace copy of the library never ships it.
_TEST_SKILL_DIR = (
    _AGENT_PACKAGE_DIR.parents[1]
    / "tests"
    / "agent"
    / "fixtures"
    / "skills"
    / TEST_SKILL_NAME
)

# Freeze events are host-written; a sandbox copy could replace the report that
# ``submit()`` and the evaluator read.
_HOST_ONLY_EVENTS = frozenset({"diagnosis_frozen"})
_BOOKEND_EVENTS = frozenset({"agent_done", "agent_error"})
# The manifest's MCP gateway token. It is dead once the session ends, but
# results are shared, so collected manifests carry a placeholder.
_SESSION_TOKEN_RE = re.compile(rf'("{SESSION_TOKEN_HEADER}":\s*")[^"]*"')


def open_workspace_file(path: Path) -> BinaryIO:
    """Open an agent-writable workspace file for reading on the host.

    The agent can replace any file in its workspace, including with a symlink
    to a host path or a FIFO. Refuse both, so host reads only ever see a
    regular file the sandbox wrote. *path* must sit directly in the workspace
    root (the mount point), which the agent cannot replace.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    handle = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        handle.close()
        raise OSError(f"Not a regular file: {path}")
    return handle


def read_workspace_text(path: Path) -> str:
    """Read an agent-writable workspace file (see :func:`open_workspace_file`)."""
    with open_workspace_file(path) as handle:
        return handle.read().decode("utf-8")


# A remote pull can return after teardown. Guard the actual file replacement,
# including the unlink, without holding a workspace lock over the network.
_refresh_owner: ContextVar[TraceMirror | None] = ContextVar(
    "trace_refresh_owner", default=None
)


def write_workspace_bytes(path: Path, data: bytes) -> None:
    owner = _refresh_owner.get()
    if owner is None:
        _replace_workspace_file(path, data)
    else:
        owner.write_refresh(path, data)


def _open_dir_fd(path: Path) -> int | None:
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None


def _replace_workspace_file(
    path: Path,
    data: bytes,
    *,
    dir_fd: int | None = None,
    is_active: Callable[[], bool] | None = None,
) -> None:
    """Write a host file into the workspace without following a planted symlink.

    Stages into a unique sibling inside the pinned directory descriptor (when
    available) and atomically replaces *path* without following a destination
    symlink, checking *is_active* before publication so a timed-out writer
    cannot overwrite a reused path.
    """
    if is_active is not None and not is_active():
        return
    tmp_name = f".{path.name}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    if dir_fd is not None:
        fd = os.open(tmp_name, flags, 0o644, dir_fd=dir_fd)
    else:
        fd = os.open(path.parent / tmp_name, flags, 0o644)
    published = False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if is_active is not None and not is_active():
            return
        if dir_fd is not None:
            os.replace(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            os.replace(path.parent / tmp_name, path)
        published = True
    finally:
        if not published:
            try:
                if dir_fd is not None:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                else:
                    os.unlink(path.parent / tmp_name)
            except OSError:
                pass


def write_workspace_text(path: Path, text: str) -> None:
    """UTF-8 variant of :func:`write_workspace_bytes`."""
    write_workspace_bytes(path, text.encode("utf-8"))


@dataclass
class SandboxWorkspace:
    session_dir: Path
    workspace_dir: Path
    manifest: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        # Hold the original directory open until cleanup. Even an unlink
        # followed by a fresh mkdir cannot reuse its inode while it is open.
        self._fd = os.open(self.workspace_dir, os.O_DIRECTORY | os.O_NOFOLLOW)
        self.close = finalize(self, os.close, self._fd)

    def claim(self) -> str | None:
        """Distinguish a recreated directory after SIGKILL releases the fd."""
        try:
            os.setxattr(self._fd, _OWNER_ATTR, secrets.token_bytes(16), os.XATTR_CREATE)
            return self.identity()
        except (AttributeError, OSError) as exc:
            logger.warning(
                "Cannot mark %s for parent cleanup: %s", self.workspace_dir, exc
            )
            return None

    def identity(self) -> str:
        info = os.fstat(self._fd)
        marker = os.getxattr(self._fd, _OWNER_ATTR)
        return f"{info.st_dev}:{info.st_ino}:{marker.hex()}"

    def owns_directory(self) -> bool:
        try:
            return self.close.alive and os.path.samestat(
                self.workspace_dir.lstat(), os.fstat(self._fd)
            )
        except FileNotFoundError:
            return False

    @property
    def task_path(self) -> Path:
        return self.workspace_dir / TASK_FILENAME


def agent_workspaces_root() -> Path:
    """Host directory that holds the agent workspaces.

    Sandboxes may see a workspace at its host path (sbx bind-mounts it), so
    the path must not name the host project or the trial.
    """
    return Path(tempfile.gettempdir()) / f"agent-workspaces-{os.getuid()}"


def opaque_agent_workspace_dir(agent_session_id: str) -> Path:
    """Workspace path that does not embed benchmark case_key / trial_id."""
    if not is_artifact_id(agent_session_id) or not agent_session_id.strip():
        raise ValueError("Expected a single agent session ID")
    root = agent_workspaces_root()
    if root.is_symlink():
        raise ValueError(f"Refusing linked workspace root: {root}")
    # Do not follow a link left at the workspace path, even during cleanup.
    return root / agent_session_id


class TraceMirror:
    """Copy an in-sandbox ``messages.jsonl`` into the host session trace.

    In-VM SDK agents write their trace inside the agent-writable workspace. The
    host keeps its own ``messages.jsonl`` and appends the workspace lines as
    they arrive (so inspect can tail it live), dropping host-only events and
    events tagged with a phase other than the one the host is running. Lines
    are read by byte offset, so rewriting already mirrored lines has no effect.
    """

    POLL_SECONDS = 1.0
    STOP_TIMEOUT = 6.0

    def __init__(
        self, source: Path, dest: Path, *, workspace: SandboxWorkspace | None = None
    ) -> None:
        self._workspace = workspace
        self._source = source
        self._dest = dest
        self._source_dir_fd = _open_dir_fd(source.parent)
        if self._source_dir_fd is not None:
            finalize(self, os.close, self._source_dir_fd)
        self._dest_dir_fd = _open_dir_fd(dest.parent)
        if self._dest_dir_fd is not None:
            finalize(self, os.close, self._dest_dir_fd)
        self.refresh: Callable[[], None] | None = None
        self._buffered_source: bytes | None = None
        self.incomplete = False
        self._final_error: Exception | None = None
        self._released = threading.Event()
        self._offset = 0
        self._phase = DIAGNOSIS
        # Phases whose bookends the host wrote itself (stopped at the budget).
        self._host_closed: set[str] = set()
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _keep(self, line: str) -> bool:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return False
        if not isinstance(event, dict) or event.get("phase") != self._phase:
            return False
        name = event.get("event")
        return (
            isinstance(name, str)
            and name not in _HOST_ONLY_EVENTS
            and not (self._phase in self._host_closed and name in _BOOKEND_EVENTS)
        )

    def _active(self) -> bool:
        return not self._released.is_set() and (
            self._workspace is None or self._workspace.owns_directory()
        )

    def write_refresh(self, path: Path, data: bytes) -> None:
        """Buffer a remote trace fetch in memory; never overwrite a reused path."""
        if not self._active():
            return
        if path == self._source:
            with self._lock:
                if self._active():
                    self._buffered_source = bytes(data)
            return
        if self._workspace is None or not self._workspace.owns_directory():
            return
        dir_fd = (
            self._source_dir_fd
            if self._source_dir_fd is not None and path.parent == self._source.parent
            else None
        )
        with self._lock:
            if self._active():
                _replace_workspace_file(
                    path, data, dir_fd=dir_fd, is_active=self._active
                )

    def _refresh(self, *, final: bool) -> None:
        if self.refresh is None or not self._refresh_lock.acquire(blocking=final):
            return
        token = _refresh_owner.set(self)
        try:
            if self._active():
                self.refresh()
        except Exception as exc:  # noqa: BLE001 - keep the last local batch
            if final:
                self.incomplete = True
                logger.warning(
                    "Incomplete trace for %s: final refresh failed: %s", self._dest, exc
                )
            else:
                logger.debug("Trace refresh failed: %s", exc)
        finally:
            _refresh_owner.reset(token)
            self._refresh_lock.release()

    def sync(self) -> None:
        """Append complete new workspace lines to the host trace."""
        if not self._stop.is_set():
            self._refresh(final=False)
            self._append()

    def _append(self) -> None:
        with self._lock:
            if not self._active():
                return
            if self._buffered_source is not None:
                size = len(self._buffered_source)
                if size < self._offset:
                    self._offset = size
                    return
                chunk = self._buffered_source[self._offset :]
            else:
                try:
                    handle = open_workspace_file(self._source)
                except FileNotFoundError:
                    return
                except OSError:
                    if self._stop.is_set():
                        raise
                    return
                with handle:
                    handle.seek(0, 2)
                    size = handle.tell()
                    if size < self._offset:
                        # Truncated in the sandbox: mirror only what comes next.
                        self._offset = size
                        return
                    handle.seek(self._offset)
                    chunk = handle.read(size - self._offset)
            end = chunk.rfind(b"\n")
            if end < 0:
                return
            lines = chunk[:end].decode("utf-8", errors="replace").split("\n")
            kept = [line for line in lines if line.strip() and self._keep(line)]
            if not self._active():
                return
            append_jsonl_lines(
                self._dest,
                kept,
                dir_fd=self._dest_dir_fd,
                is_active=self._active,
            )
            if self._active():
                self._offset += end + 1

    def close_phase_on_host(self, phase: str) -> None:
        """Keep the agent's own end of *phase* out; the host records it."""
        with self._lock:
            self._host_closed.add(phase)
        self.sync()

    def set_phase(self, phase: str) -> None:
        """Finish mirroring the current phase, then accept *phase* events."""
        if phase not in PHASES:
            raise ValueError(f"phase must be one of {PHASES}, got {phase!r}")
        self.sync()
        with self._lock:
            self._phase = phase

    def _loop(self) -> None:
        while not self._stop.wait(self.POLL_SECONDS):
            try:
                self.sync()
            except Exception as exc:  # noqa: BLE001 - retry on the final sync
                logger.debug("Trace sync failed: %s", exc)
        try:
            self._refresh(final=True)
            self._append()
        except Exception as exc:
            self.incomplete = True
            self._final_error = exc
            logger.exception("Incomplete trace for %s: final append failed", self._dest)

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._loop, name="trace-mirror", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Fetch one last batch and revoke all writes before workspace cleanup."""
        if self._released.is_set():
            return
        self._stop.set()
        if self._thread is None or self._thread.ident is None:
            self.start()
        assert self._thread is not None
        self._thread.join(timeout=self.STOP_TIMEOUT)
        timed_out = self._thread.is_alive()
        if timed_out or not self._active():
            self.incomplete = True
            logger.warning(
                "Incomplete trace for %s: final sync timed out or workspace lost",
                self._dest,
            )
        self._released.set()
        if not timed_out and self._final_error is not None:
            raise self._final_error


def prepare_workspace(
    *,
    session_dir: str | Path,
    task_json: str,
    runtime_env: dict[str, str],
    agent_session_id: str,
    enable_skills: bool,
    workspace_dir: str | Path | None = None,
    register: Callable[[str | None], None] | None = None,
) -> SandboxWorkspace:
    """Create an isolated workspace with the task, skills, and runtime env.

    The workspace defaults to :func:`opaque_agent_workspace_dir` so the
    bind-mount path names neither the host project nor the trial.

    The host keeps writing ``messages.jsonl`` in *session_dir*; the agent's
    trace reaches it through :class:`TraceMirror`.
    """
    workspace = (
        Path(workspace_dir).absolute()
        if workspace_dir is not None
        else opaque_agent_workspace_dir(agent_session_id)
    )
    manifest = _SESSION_TOKEN_RE.sub(r'\1***REDACTED***"', task_json)
    session_path = Path(session_dir).resolve()
    # Only the caller that created the directory can roll it back.
    workspace.mkdir(parents=True)
    try:
        prepared = SandboxWorkspace(session_path, workspace, manifest)
    except BaseException:
        # A failure to open the directory can only leave an empty workspace.
        with suppress(OSError):
            workspace.rmdir()
        raise
    try:
        if register is not None:
            register(prepared.claim())
        prepared.task_path.write_text(task_json, encoding="utf-8")
        (workspace / RUNTIME_ENV_FILENAME).write_text(
            json.dumps(runtime_env, indent=2), encoding="utf-8"
        )
        if enable_skills and _SKILLS_ROOT.is_dir():
            shutil.copytree(_SKILLS_ROOT, workspace / SKILLS_DIRNAME)
            _stage_test_skill(workspace / SKILLS_DIRNAME)
        return prepared
    except BaseException:
        cleanup_workspace(prepared)
        raise


def _include_test_skill() -> bool:
    return os.environ.get(TEST_INCLUDE_SKILL_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _stage_test_skill(skills_root: Path) -> None:
    """Plant the integration-test skill into a host-staged skills tree.

    Live sandbox tests for agents that load the shared library set
    :data:`TEST_INCLUDE_SKILL_ENV`. ``copytree`` follows ``.claude/skills``
    (a symlink in the package), so plant into both the canonical tree and
    that copied Claude discovery path.
    """
    if not _include_test_skill() or not _TEST_SKILL_DIR.is_dir():
        return
    dests = [skills_root / "skills" / TEST_SKILL_NAME]
    claude_skills = skills_root / ".claude" / "skills"
    if claude_skills.is_dir() and not claude_skills.is_symlink():
        dests.append(claude_skills / TEST_SKILL_NAME)
    for dest in dests:
        if dest.exists():
            continue
        shutil.copytree(_TEST_SKILL_DIR, dest)


def trace_mirror(workspace: SandboxWorkspace) -> TraceMirror:
    """Mirror for the workspace trace of the sandboxed agent."""
    return TraceMirror(
        workspace.workspace_dir / MESSAGES_FILENAME,
        workspace.session_dir / MESSAGES_FILENAME,
        workspace=workspace,
    )


def collect_artifacts(workspace: SandboxWorkspace) -> None:
    """Publish the original redacted task, never a worker's modified copy."""
    if workspace.manifest is not None:
        (workspace.session_dir / MANIFEST_FILENAME).write_text(
            workspace.manifest, encoding="utf-8"
        )


def cleanup_workspace(workspace: SandboxWorkspace) -> None:
    """Remove the ephemeral workspace directory."""
    try:
        if workspace.owns_directory():
            shutil.rmtree(workspace.workspace_dir, ignore_errors=True)
    finally:
        workspace.close()
