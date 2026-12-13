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

from nika.firecracker.base import guest_remote_token
from nika.remote.config import RemoteConfig, remote_override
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
    META,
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
    firecracker_binary,
    guest_exec,
    kill_pid_file,
    pid_alive,
    wait_http_ok,
)

TRIAL_META = "trial.json"
CASE_SYMPTOM_READY_SEC = 600.0
LAB_RESTORE_VERIFY_SEC = 2100.0
_active: TrialLab | None = None


def _wait_for_case_symptom(session_id: str, case: CaseImage) -> None:
    """Wait for the existing combined symptom and artifact check."""
    from nika.remote.workflows import _client

    if not case.has_symptom_baseline:
        raise VmmError(f"Case image {case.key} has no healthy symptom baseline")
    deadline = time.monotonic() + CASE_SYMPTOM_READY_SEC
    client = _client()
    result = {"error": "Symptom probe returned no result"}
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            result = client.symptom(
                session_id, baseline_session=case.session_id, timeout=remaining
            )
        except TimeoutError as exc:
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
        owner: str,  # results root of the run, for finding its orphaned copies
        sandbox_backend: str | None = None,
        # Restore this row's case image (already injected) instead of the lab image.
        case_row: dict[str, Any] | None = None,
    ) -> None:
        self.params = params
        self.trial_key = trial_key
        self.owner = owner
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
        global _active
        started = time.monotonic()
        if self.case_row is not None:
            self.case = ensure_case(self.case_row)
            self.image = self.case.image
        else:
            self.image = ensure_image(self.params)
        self.timings["image_sec"] = round(time.monotonic() - started, 2)
        release_trial(self.trial_key)  # leftovers of an earlier attempt
        try:
            self._restore()
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise
        _active = self
        return self

    def _restore(self) -> None:
        assert self.image is not None
        settings = firecracker_settings()
        started = time.monotonic()
        self.dir.mkdir(parents=True)
        (self.dir / TRIAL_META).write_text(
            json.dumps(
                {
                    "trial": self.trial_key,
                    "owner": self.owner,
                    "image": self.image.key,
                    "case": self.case.key if self.case else None,
                    "pid": os.getpid(),
                    "host": socket.gethostname(),
                }
            )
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
                    (server is None or server.poll() is None)
                    and pid_alive(int(vm.pid_file.read_text()))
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
        from nika.remote.workflows import _client, remote_rebind_session
        from nika.workflows.session.close import close_session

        assert self.image is not None
        started = time.monotonic()
        new_id = remote_rebind_session(
            self.case.session_id if self.case else self.image.session_id,
            new_session_id=session_id,
            result_dir=result_dir,
            session_dir=session_dir,
            restore_runtime=True,
        )
        fib = None
        try:
            if self.case is not None:
                _wait_for_case_symptom(new_id, self.case)
            elif firecracker_settings().verify_after_restore:
                # The saved lab is already sealed. The remote verifier uses a
                # full health check when rebind recovered transient protocols.
                try:
                    check = _client().verify_session(
                        new_id,
                        timeout=LAB_RESTORE_VERIFY_SEC,
                    )
                except TimeoutError as exc:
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
            try:
                close_session(session_id=new_id, undeploy=False, status="error")
            except Exception as cleanup_error:  # noqa: BLE001
                from nika.utils.session_store import SessionStore

                exc.add_note(f"Could not close restored guest session: {cleanup_error}")
                SessionStore().delete_session(new_id, status="error")
            raise
        return new_id

    def __exit__(self, *exc_info: object) -> None:
        global _active
        _active = None
        try:
            self._stack.close()
        finally:
            for forwarder in self._forwarders:
                forwarder.close()
            self._forwarders = []
            if exc_info[0] is not None:
                _print_console_tail(trial_dir(self.trial_key), self.trial_key)
            self._released.set()
            release_trial(self.trial_key)


def _start_page_server(
    run_dir: Path, sock: Path, memory: Path, diff: Path | None = None
) -> subprocess.Popen:
    log = open(run_dir / "uffd.log", "ab")
    proc = subprocess.Popen(
        [sys.executable, "-m", "nika.firecracker.uffd", str(sock), str(memory)]
        + ([str(diff)] if diff else []),
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    log.close()
    (run_dir / "uffd.pid").write_text(str(proc.pid))
    deadline = time.monotonic() + 10
    while not sock.exists():
        if proc.poll() is not None or time.monotonic() > deadline:
            raise VmmError(f"page server did not start; see {run_dir}/uffd.log")
        time.sleep(0.01)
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


def active_trial_lab() -> TrialLab | None:
    """The trial lab this process is running in, if any."""
    return _active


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

    restored = {"image": image.key, **({"case": case.key} if case else {})}
    if fib is not None:
        restored["fib_verification"] = fib
    metadata = image.path / META
    if metadata.is_file():
        native_hub = json.loads(metadata.read_text()).get("native_hub")
        if native_hub:
            restored["native_hub"] = native_hub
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


def release_trial(trial_key: str) -> None:
    """Stop a trial's VM copy and page server and delete its run directory."""
    _release_dir(trial_dir(trial_key))


def _release_dir(path: Path) -> None:
    kill_pid_file(path / "firecracker.pid")
    kill_pid_file(path / "uffd.pid")
    shutil.rmtree(path, ignore_errors=True)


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
        pid = int(meta.get("pid") or 0)
        rows.append(
            {
                "path": path,
                "trial": meta.get("trial", ""),
                "owner": meta.get("owner", ""),
                "image": meta.get("image", ""),
                "case": meta.get("case") or "",
                "alive": bool(pid) and pid_alive(pid),
            }
        )
    return rows


def reap_orphan_trials(owner: str | None = None) -> list[str]:
    """Release trial copies whose process is gone (of ``owner``, or all on this host)."""
    reaped = []
    for row in trial_rows(owner):
        if row["alive"]:
            continue
        _release_dir(row["path"])
        reaped.append(row["trial"] or row["path"].name)
    return reaped
