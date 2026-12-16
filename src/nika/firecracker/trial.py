"""One benchmark trial on a disposable copy of a lab image.

The copy runs in ``<root>/trials/<digest>/`` with a copy-on-write clone of the
lab image disk and, through the relative paths the image was built with, its own
vsock socket. Memory loads on first access from a private mapping of the lab
image. Huge pages and case images use the ``nika.firecracker.uffd`` page server,
which overlays any case diff before serving faults. The host
reaches the copy only through vsock forwarders for the NIKA remote daemon and
the MCP gateway, which ``remote_override`` routes this process's lab
operations to.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from nika.execution.trial_lab import (
    active_trial_lab as active_trial_lab,
)
from nika.execution.trial_lab import (
    set_active_trial_lab,
)
from nika.firecracker.base import guest_remote_token
from nika.firecracker.case import ZDIFF, CaseImage, ensure_case
from nika.firecracker.config import firecracker_settings
from nika.firecracker.fib import (
    capture_guest_fib,
    compare_fib,
    fib_verification_enabled,
)
from nika.firecracker.image import (
    DAEMON_PORT,
    GATEWAY_PORT,
    MEMORY,
    STATE,
    LabImage,
    _clone,
    ensure_image,
    root,
)
from nika.firecracker.vmm import (
    DISK,
    VSOCK,
    Firecracker,
    VmmError,
    VsockForwarder,
    _process_start,
    firecracker_binary,
    guest_exec,
    kill_pid_file,
    pid_alive,
    rollback_child,
    terminate_and_reap,
    wait_http_ok,
    write_pid_file,
)
from nika.remote.config import RemoteConfig, remote_override
from nika.utils.locks import host_file_lock
from nika.utils.session_artifacts import write_json_atomic

TRIAL_META = "trial.json"
CASE_SYMPTOM_READY_SEC = 600.0
LAB_RESTORE_VERIFY_SEC = 2100.0


def _wait_for_case_symptom(session_id: str, case: CaseImage) -> None:
    """Wait for the existing combined symptom and artifact check."""
    from nika.remote.client import RemoteClient, RemoteTimeoutError

    if not case.has_symptom_baseline:
        raise VmmError(f"Case image {case.key} has no healthy symptom baseline")
    deadline = time.monotonic() + CASE_SYMPTOM_READY_SEC
    client = RemoteClient()
    result = {"error": "Symptom probe returned no result"}
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            result = client.symptom(
                session_id, baseline_session=case.session_id, timeout=remaining
            )
        except RemoteTimeoutError as exc:
            result = {"error": f"Symptom probe timed out: {exc}"}
            break
        if result.get("ok"):
            return
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(2.0, remaining))
    raise VmmError(
        f"Case image {case.key} failed symptom and artifact verification "
        f"within {CASE_SYMPTOM_READY_SEC:g}s of restore. Last result: {result}"
    )


def trials_dir() -> Path:
    return root() / "trials"


def trial_dir(trial_key: str) -> Path:
    """Run directory of a trial (stable across retries)."""
    return trials_dir() / hashlib.sha256(trial_key.encode()).hexdigest()[:16]


class TrialLab:
    """Context manager: restore a lab image copy and route lab operations to it."""

    def __init__(
        self,
        params: dict[str, Any],
        *,
        trial_key: str,
        generation: str | None = None,
        owner: str,  # results root of the run, for finding its orphaned copies
        sandbox_backend: str | None = None,
        # Restore this row's case image (already injected) instead of the lab image.
        case_row: dict[str, Any] | None = None,
    ) -> None:
        self.params = params
        self.trial_key = trial_key
        self.owner = owner
        self.generation = generation or os.urandom(16).hex()
        self._lease = ExitStack()
        # Sandbox runtime of the trial's agent ("sbx", "e2b"), None when unsandboxed.
        self.sandbox_backend = sandbox_backend
        self.dir = trial_dir(trial_key)
        self.image: LabImage | None = None
        self.case_row = case_row
        self.case: CaseImage | None = None
        self.timings: dict[str, float] = {}
        self._forwarders: list[VsockForwarder] = []
        self._released = threading.Event()
        self._stack = ExitStack()

    def __enter__(self) -> TrialLab:
        started = time.monotonic()
        if self.case_row is not None:
            self.case = ensure_case(self.case_row)
            self.image = self.case.image
        else:
            self.image = ensure_image(self.params)
        self.timings["image_sec"] = round(time.monotonic() - started, 2)
        self._lease = ExitStack()
        self._lease.enter_context(_trial_lock(self.dir))
        try:
            _release_dir(self.dir)
        except BaseException:
            self._lease.close()
            raise
        try:
            self._restore()
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise
        set_active_trial_lab(self)
        return self

    def _restore(self) -> None:
        assert self.image is not None
        settings = firecracker_settings()
        started = time.monotonic()
        self.dir.mkdir(parents=True)
        write_json_atomic(
            self.dir / TRIAL_META,
            {
                "trial": self.trial_key,
                "owner": self.owner,
                "image": self.image.key,
                "case": self.case.key if self.case else None,
                "pid": os.getpid(),
                "birth": _process_start(os.getpid()),
                "generation": getattr(self, "generation", None),
                "host": socket.gethostname(),
            },
        )
        source = self.case.path if self.case else self.image.path
        _clone(source / DISK, self.dir / DISK)
        vm = Firecracker(self.dir, firecracker_binary())
        vm.start()
        uffd = server = None
        if settings.huge_pages or self.case:
            uffd = self.dir / "uffd.sock"
            server = _start_page_server(
                self.dir,
                uffd,
                self.image.path / MEMORY,
                self.case.path / ZDIFF if self.case else None,
            )
        vm.load(
            state=source / STATE,
            memory=self.image.path / MEMORY,
            uffd_socket=uffd,
        )
        self.timings["restore_sec"] = round(time.monotonic() - started, 2)
        uds = self.dir / VSOCK
        try:
            # A VM or page server that died (e.g. ENOMEM: the huge-page pool ran
            # dry) leaves nothing to wait for: fail now.
            wait_http_ok(
                uds,
                DAEMON_PORT,
                alive=lambda: (
                    (server is None or server.poll() is None) and vm.is_alive()
                ),
            )
        except VmmError as err:
            if server is None:  # no page server, so no uffd.log
                raise
            log = (self.dir / "uffd.log").read_text(errors="replace").strip()
            raise VmmError(f"{err}; page server log: {log.splitlines()[-1:]}") from err
        # Stepping guest time makes live service PID files appear older than boot.
        self.timings["ready_sec"] = round(time.monotonic() - started, 2)
        if server is not None:
            _watch_page_server(server, vm, self.trial_key, self._released)
        bind_host, agent_host = gateway_route(self.sandbox_backend)
        self._forwarders.append(VsockForwarder(uds, DAEMON_PORT))
        engine = self.params.get("engine")
        ports = {}
        if engine is None:
            gateway = VsockForwarder(uds, GATEWAY_PORT, host=bind_host)
            self._forwarders.append(gateway)
            ports[GATEWAY_PORT] = gateway.port
        config = RemoteConfig(
            enabled=True,
            url=f"http://127.0.0.1:{self._forwarders[0].port}",
            artifact_root="",
            gateway_ports=ports,
            gateway_host=agent_host,
            disposable_lab=True,
            token=guest_remote_token(uds),
            forward_gateway=self._forward_gateway if engine else None,
        )
        self._stack.enter_context(remote_override(config))
        if engine:
            from nika.benchmark_engine import use_engine
            from nika.benchmark_engine.lab_host import lab_host_engine

            client, actual = self._stack.enter_context(
                lab_host_engine(
                    {"image": engine["image"]},
                    release=engine["release"],
                    results_root=Path(self.owner),
                )
            )
            if actual != engine["image"]:
                raise VmmError(
                    f"Guest loaded engine {actual}, expected {engine['image']}"
                )
            self._stack.enter_context(use_engine(client))

    def _forward_gateway(self, port: int) -> int:
        """Bridge the engine's ephemeral MCP port on the guest's loopback."""
        if not 0 < port <= 65535:
            raise VmmError(f"Invalid engine gateway port {port}")
        uds = self.dir / VSOCK
        if port != GATEWAY_PORT:  # The base already forwards this fixed port.
            guest_exec(
                uds,
                f"systemd-run --unit=nika-mcp-{port} --property=Type=exec "
                f"socat VSOCK-LISTEN:{port},fork,reuseaddr TCP:127.0.0.1:{port}",
            )
        bind_host, _ = gateway_route(self.sandbox_backend)
        gateway = VsockForwarder(uds, port, host=bind_host)
        self._forwarders.append(gateway)
        return gateway.port

    def attach(
        self,
        *,
        session_id: str,
        result_dir: str | None = None,
        session_dir: str | None = None,
    ) -> str:
        """Give the restored lab session the trial's identity; return its id."""
        from nika.execution.session_close import close_session
        from nika.remote.client import RemoteClient, RemoteTimeoutError
        from nika.remote.workflows import remote_rebind_session
        from nika.utils.session_store import SessionStore

        assert self.image is not None
        started = time.monotonic()
        from nika.utils.agent_session_id import make_agent_session_id
        from nika.utils.session_store import capture_registration

        agent = make_agent_session_id()
        with capture_registration() as registered:
            new_id = remote_rebind_session(
                self.case.session_id if self.case else self.image.session_id,
                new_session_id=session_id,
                result_dir=result_dir,
                session_dir=session_dir,
                restore_runtime=True,
                agent_session_id=agent,
            )
        agent = registered.get("agent_session_id", agent)
        expected: dict[str, Any] = {"agent_session_id": agent, "remote": True}
        if session_dir:
            expected["session_dir"] = str(Path(session_dir))
        try:
            try:
                meta = SessionStore().get_session(new_id)
            except FileNotFoundError:
                if registered:
                    raise
                meta = None
            if meta is not None and any(
                meta.get(k) != val for k, val in expected.items()
            ):
                raise ValueError("Restored session replaced")
            if meta and (self.dir / TRIAL_META).is_file():
                data = json.loads((self.dir / TRIAL_META).read_text())
                if data.get("generation") != self.generation:
                    raise VmmError("Restored VM changed")
                write_json_atomic(
                    self.dir / TRIAL_META,
                    dict(data, agent_session_id=agent, session_id=new_id),
                )
            fib = None
            if self.case is not None:
                _wait_for_case_symptom(new_id, self.case)
            elif firecracker_settings().verify_after_restore:
                # The saved lab is already sealed. The remote verifier uses a
                # full health check when rebind recovered transient protocols.
                try:
                    check = RemoteClient().verify_session(
                        new_id,
                        timeout=LAB_RESTORE_VERIFY_SEC,
                    )
                except RemoteTimeoutError as exc:
                    raise VmmError(
                        f"Lab image {self.image.key} readiness check timed out"
                    ) from exc
                if not check.get("ready"):
                    raise VmmError(f"Lab image {self.image.key} is not ready: {check}")
            if fib_verification_enabled():
                saved = self.case if self.case else self.image
                if saved.fib is None:
                    raise VmmError(f"Image {saved.key} has no saved FIB digest")
                fib = compare_fib(
                    saved.fib, capture_guest_fib(self.dir / VSOCK, new_id)
                )
            self.timings["attach_sec"] = round(time.monotonic() - started, 2)
            _record_trial_timings(new_id, self.image, self.timings, self.case, fib)
            if fib and fib["status"] == "mismatch":
                changed = ", ".join(fib["changed_routers"])
                raise VmmError(f"IPv4 FIB mismatch after restore on {changed}")
        except BaseException as exc:
            # As a failed cold start does: leave no running mirror behind.
            try:
                from nika.execution.session_close import selected_owner

                with selected_owner(expected):
                    close_session(session_id=new_id, undeploy=False, status="error")
            except Exception as cleanup_error:  # noqa: BLE001
                exc.add_note(f"Could not close restored guest session: {cleanup_error}")
                if isinstance(cleanup_error, PermissionError):
                    try:
                        RemoteClient().close_session(
                            new_id, undeploy=False, agent_session_id=agent
                        )
                    except Exception as remote_error:  # noqa: BLE001 - preserve attach error
                        exc.add_note(f"Could not release guest: {remote_error}")
                if expected:
                    try:
                        SessionStore().delete_session(
                            new_id, status="error", expected=expected
                        )
                    except Exception as delete_error:  # noqa: BLE001
                        exc.add_note(
                            f"Could not remove restored session mirror: {delete_error}"
                        )
            raise
        return new_id

    def __exit__(self, *exc_info: object) -> None:
        set_active_trial_lab(None)
        errors = []
        try:
            for close in [
                self._stack.close,
                *(item.close for item in self._forwarders),
            ]:
                try:
                    close()
                except BaseException as error:  # noqa: BLE001 - Drain all resources before reporting failures.
                    errors.append(error)
            self._forwarders.clear()
            if exc_info[0] is not None:
                try:
                    _print_console_tail(self.dir, self.trial_key)
                except Exception as error:  # noqa: BLE001 - Drain all resources before reporting failures.
                    errors.append(error)
        finally:
            self._released.set()
            try:
                _release_dir(
                    self.dir,
                    generation=self.generation,
                    unconfirmed_children=len(exc_info) > 1
                    and getattr(exc_info[1], "unconfirmed_children", False),
                )
            except Exception as error:  # noqa: BLE001 - Drain all resources before reporting failures.
                errors.append(error)
            finally:
                self._lease.close()
        if errors:
            if len(exc_info) > 1 and isinstance(exc_info[1], BaseException):
                exc_info[1].add_note(str(errors))
            else:
                raise errors[0]


def _start_page_server(
    run_dir: Path, sock: Path, memory: Path, diff: Path | None = None
) -> subprocess.Popen[bytes]:
    pid_file = run_dir / "uffd.pid"
    proc = None
    published = False
    try:
        with open(run_dir / "uffd.log", "ab") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", "nika.firecracker.uffd", str(sock), str(memory)]
                + ([str(diff)] if diff else []),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        write_pid_file(
            pid_file,
            proc,
            executable=sys.executable,
            run_dir=run_dir,
        )
        published = True
        deadline = time.monotonic() + 10
        while not sock.exists():
            if proc.poll() is not None or time.monotonic() > deadline:
                raise VmmError(f"page server did not start; see {run_dir}/uffd.log")
            time.sleep(0.01)
    except BaseException as error:
        if proc is not None:
            rollback_child(
                proc,
                pid_file,
                sys.executable,
                error,
                terminate_and_reap,
                write_pid_file,
                published,
            )
        raise
    return proc


def _watch_page_server(
    server: subprocess.Popen, vm: Firecracker, name: str, released: threading.Event
) -> None:
    """Stop the VM if its page server exits: the guest would hang on its next fault.

    Its API calls (a snapshot) and the lab's tools then fail at once instead
    of blocking until their own timeouts.
    """

    def watch() -> None:
        server.wait()
        if not released.is_set():
            print(
                f"[firecracker] page server of {name} exited; stopping its VM",
                flush=True,
            )
            vm.kill()

    threading.Thread(target=watch, daemon=True).start()


def gateway_route(sandbox_backend: str | None) -> tuple[str, str | None]:
    """Where the gateway forwarder listens and the host the agent dials.

    Each sandbox runtime declares the host its agents use for the gateway: a
    Docker Sandbox reaches this host through a bridge name, an E2B tunnel dials
    from this host. Unsandboxed agents run on this host.
    """
    if sandbox_backend is None:
        return "127.0.0.1", None
    from nika.agents.sandbox.backend import backend_class

    backend = backend_class(sandbox_backend)
    host = backend.gateway_agent_host
    if host in ("127.0.0.1", "localhost"):
        return "127.0.0.1", None
    return backend.gateway_bind_host or "0.0.0.0", host


def _record_trial_timings(
    session_id: str,
    image: LabImage,
    timings: dict,
    case: CaseImage | None = None,
    fib: dict[str, Any] | None = None,
) -> None:
    from nika.utils.logger import log_event
    from nika.utils.session_store import SessionStore

    restored: dict[str, Any] = {
        "image": image.key,
        **({"case": case.key} if case else {}),
    }
    if fib is not None:
        restored["fib_verification"] = fib
    SessionStore().update_session(session_id, {"firecracker": {**restored, **timings}})
    what = f"case image {case.key}" if case else f"lab image {image.key}"
    log_event(
        "lab_image_restore",
        f"Restored {what} for session {session_id}",
        session_id=session_id,
        **restored,
        **timings,
    )


def _print_console_tail(path: Path, trial_key: str, lines: int = 40) -> None:
    """Show a failed copy's guest console before its directory is deleted."""
    try:
        text = (path / "console.log").read_text(errors="replace")
    except OSError:
        return
    tail = "\n".join(text.splitlines()[-lines:])
    print(f"[firecracker] console of failed copy {trial_key}:\n{tail}", flush=True)


def _trial_lock(path: Path):
    return host_file_lock(
        path.parent.parent / ".trial-locks" / path.name, blocking=False
    )


def require_trial_disposed(trial_key: str) -> None:
    """Refuse offline cleanup while any generation still occupies this VM slot."""
    path = trial_dir(trial_key)
    with _trial_lock(path):
        try:
            path.lstat()
        except FileNotFoundError:
            return
        raise VmmError(f"VM copy still present at {path}")


def release_trial(trial_key: str, *, generation: str | None = None) -> bool:
    """Confirm disposal or absence. A different generation must be left alone."""
    path = trial_dir(trial_key)
    with _trial_lock(path):
        return _release_dir(path, generation=generation)


def _release_dir(
    path: Path, *, generation: str | None = None, unconfirmed_children: bool = False
) -> bool:
    if not path.exists():
        return True
    try:
        meta = json.loads((path / TRIAL_META).read_text())
    except (FileNotFoundError, ValueError):
        # A host crash can truncate it. The pid files still identify the VM.
        meta = {}
    if generation is not None and generation != meta.get("generation"):
        return False
    if generation is None and _live_owner(meta):
        raise FileExistsError("VM worker still active")
    results = [kill_pid_file(path / name) for name in ("firecracker.pid", "uffd.pid")]
    if (
        unconfirmed_children
        or "uncertain" in results
        or (path / "unconfirmed-child").exists()
    ):
        raise VmmError(f"Could not confirm VM removal in {path}")
    if meta.get("agent_session_id") and meta.get("session_id"):
        from nika.utils.session_store import SessionStore

        try:
            SessionStore().update_session(
                meta["session_id"],
                {
                    "session_id": meta["session_id"],
                    "agent_session_id": meta["agent_session_id"],
                    "remote": True,
                    "guest_disposed": True,
                },
            )
        except (FileNotFoundError, ValueError):
            pass  # Already unregistered or replaced.
    shutil.rmtree(path)
    return True


def _live_owner(meta: dict) -> bool:
    pid = int(meta.get("pid") or 0)
    if not pid or not pid_alive(pid):
        return False
    birth = _process_start(pid)
    return not birth or not meta.get("birth") or birth == meta["birth"]


def trial_rows(owner: str | None = None) -> list[dict[str, Any]]:
    """Trial copies on this host, optionally of one owner, with liveness."""
    directory = trials_dir()
    if not directory.is_dir():
        return []
    host = socket.gethostname()
    rows = []
    for path in sorted(directory.iterdir()):
        try:
            meta = json.loads((path / TRIAL_META).read_text())
        except (OSError, ValueError):
            meta = {}
        if meta.get("host") not in (None, host):
            continue
        if owner is not None and meta.get("owner") != owner:
            continue
        rows.append(
            {
                "path": path,
                "trial": meta.get("trial", ""),
                "owner": meta.get("owner", ""),
                "image": meta.get("image", ""),
                "case": meta.get("case") or "",
                "alive": _live_owner(meta),
            }
        )
    return rows


def reap_orphan_trials(owner: str | None = None) -> list[str]:
    """Release trial copies whose process is gone (of ``owner``, or all on this host)."""
    reaped = []
    for row in trial_rows(owner):
        if row["alive"]:
            continue
        with _trial_lock(row["path"]):
            _release_dir(row["path"])
        reaped.append(row["trial"] or row["path"].name)
    return reaped
