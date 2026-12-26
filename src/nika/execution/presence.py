"""Lightweight fault-artifact checks for a running benchmark trial.

``verify_fault`` often reads state that ``inject_fault`` stored on the same
failure instance (ASN, proxy handle, applied sysctl, CPU quota). A new
instance does not have that state, so a recheck uses the instance that
injected the fault.

These checks read configuration, interface state, processes, rules, quotas,
or the fault's own worker. They do not run ``verify_lab``, symptom traffic,
or Batfish. A ``present`` result means the artifact is still there. It does
not mean the fault's network effect was measured.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika.utils.logger import bind_session_dir, log_event, pinned_events
from nika.utils.session_artifacts import RUN_FILENAME, json_safe, read_json_record
from nika.utils.session_store import session_mutation_lock

DURING_AGENT_DELAY_SEC = 2.0
FINISH_TIMEOUT_SEC = 60.0
_monotonic = time.monotonic

_BOUND: dict[str, tuple[Any, Any]] = {}
_BOUND_LOCK = threading.Lock()


def bind_injected_failure(session_id: str, failure: Any, params: Any) -> None:
    """Keep the injecting instance for later artifact rechecks."""
    with _BOUND_LOCK:
        _BOUND[session_id] = (failure, params)


def clear_injected_failure(session_id: str) -> None:
    with _BOUND_LOCK:
        _BOUND.pop(session_id, None)


def bound_injected_failure(session_id: str) -> tuple[Any, Any] | None:
    with _BOUND_LOCK:
        return _BOUND.get(session_id)


def fault_label(failure: Any) -> str:
    name = getattr(failure, "root_cause_name", None)
    if isinstance(name, str) and name:
        return name
    if isinstance(name, (list, tuple)) and name:
        return ",".join(str(item) for item in name)
    return type(failure).__name__


def anomaly_expected(session_dir: Path) -> bool:
    path = session_dir / "ground_truth.json"
    if not path.is_file():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return bool(isinstance(payload, dict) and payload.get("is_anomaly"))


def remote_lab() -> bool:
    from nika.remote.config import is_remote_enabled

    return bool(is_remote_enabled())


def log_presence_check(check: dict[str, Any]) -> None:
    """Log one artifact check as a ``fault_presence_recheck`` event."""
    safe = json_safe(check)
    log_event(
        "fault_presence_recheck",
        (
            f"Fault artifact {safe.get('result')}: "
            f"phase={safe.get('phase')} fault={safe.get('fault')}"
        ),
        phase=safe.get("phase"),
        fault=safe.get("fault"),
        result=safe.get("result"),
        scope="artifact",
        check=safe.get("check"),
        evidence=safe.get("evidence"),
        error=safe.get("error"),
    )


def record_injection_verify(*, fault: str, verify_result: dict[str, Any]) -> None:
    """Record the inject-time ``verify_fault`` result. Does not probe again."""
    details = verify_result.get("details")
    log_presence_check(
        {
            "phase": "post_inject",
            "timestamp": datetime.now(UTC).isoformat(),
            "fault": fault,
            "result": "present",
            "scope": "artifact",
            "check": "verify_fault",
            "evidence": details if isinstance(details, dict) else {"details": details},
            "error": None,
        },
    )


def recheck_bound_artifact(session_id: str) -> dict[str, Any]:
    """Read artifacts on the bound instance. Never constructs a new failure."""
    from nika.execution.schedule import scheduler_for

    scheduler = scheduler_for(session_id)
    if scheduler is not None and (scheduler.plan is None or scheduler.plan.static):
        scheduler = None
    bound = bound_injected_failure(session_id)
    if bound is None and scheduler is None:
        return {
            "present": False,
            "fault": None,
            "scope": "artifact",
            "check": "recheck_artifact",
            "evidence": {},
            "error": "injected failure instance is not bound in this process",
            "unbound": True,
        }
    failure, params = bound if bound is not None else (None, None)
    fault = fault_label(failure) if failure is not None else "scheduled"
    try:
        raw = (
            scheduler.recheck_artifact()
            if scheduler is not None
            else recheck_artifact_with_retry(failure, params)
        )
    except Exception as exc:  # noqa: BLE001 - the trial records the read error
        return {
            "present": False,
            "fault": fault,
            "scope": "artifact",
            "check": "recheck_artifact",
            "evidence": {},
            "error": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(raw, dict):
        return {
            "present": False,
            "fault": fault,
            "scope": "artifact",
            "check": "recheck_artifact",
            "evidence": {},
            "error": "recheck_artifact did not return a dict",
        }
    present = bool(raw.get("present"))
    error = raw.get("error")
    if not present and not error and not raw.get("not_applicable"):
        error = "fault artifact absent"
    evidence = raw.get("evidence")
    if not isinstance(evidence, dict):
        evidence = {}
    if getattr(failure, "dynamic_artifact", False):
        evidence = {**evidence, "dynamic_artifact": True}
    return {
        "present": present,
        "not_applicable": bool(raw.get("not_applicable")),
        "fault": raw.get("fault") or fault,
        "scope": "artifact",
        "check": "recheck_artifact",
        "evidence": evidence,
        "error": error,
    }


def recheck_artifact_with_retry(failure: Any, params: Any) -> dict[str, Any]:
    """Read the artifact again once after an absent or failed read; never replay injection.

    Many checks reduce a timed-out command to a boolean, so a busy container
    can read as absent once. A parser that raises on a ``[TIMEOUT]`` sentinel
    is retried the same way.
    """
    raw: Any = None
    for attempt in range(2):
        try:
            raw = failure.recheck_artifact(params)
        except Exception:
            if attempt == 0:
                time.sleep(1.0)
                continue
            raise
        if not isinstance(raw, dict) or raw.get("present"):
            return raw
        if attempt == 0:
            time.sleep(1.0)
    return raw


def presence_record(check: Any, phase: str) -> dict[str, Any]:
    """The ``fault_presence_recheck`` record of a ``fault_check`` result."""
    return {
        "phase": phase,
        "timestamp": datetime.now(UTC).isoformat(),
        "fault": check.fault,
        "result": check.result,
        "scope": "artifact",
        "check": "recheck_artifact",
        "evidence": check.evidence,
        "error": check.error,
    }


_DEFAULT_CHECK_FACTORY: Callable[[str, Path], Callable[[], Any]] | None = None


def register_default_presence_check(
    factory: Callable[[str, Path], Callable[[], Any]],
) -> None:
    """Register the fallback fault-check factory used when ``check`` is omitted."""
    global _DEFAULT_CHECK_FACTORY
    _DEFAULT_CHECK_FACTORY = factory


class PresenceWatch:
    """One during-agent read and one read before lab cleanup.

    The during-agent read waits ``delay_sec``, then runs once. If the agent
    returns first, ``finish`` performs only the final read. Reads are
    only logged; they do not change the trial outcome. *check* returns a
    ``FaultCheck``; the engine passes its own, and the frontend's default asks
    an engine that does not run these checks itself through ``fault_check``.
    An error is preserved as evidence of an unsuccessful check.
    """

    def __init__(
        self,
        session_id: str,
        session_dir: str | Path,
        *,
        delay_sec: float | None = None,
        check: Callable[[], Any] | None = None,
    ) -> None:
        self.session_id = session_id
        self.session_dir = Path(session_dir)
        self.delay_sec = (
            DURING_AGENT_DELAY_SEC if delay_sec is None else float(delay_sec)
        )
        if check is None:
            if _DEFAULT_CHECK_FACTORY is None:
                raise ValueError(
                    "An in-process engine must supply its own presence check"
                )
            check = _DEFAULT_CHECK_FACTORY(session_id, self.session_dir)
        self._check = check
        self._initial_run = read_json_record(self.session_dir / RUN_FILENAME)
        self._stop = threading.Event()
        self._cancelled = threading.Event()
        self._closed = threading.Event()
        self._claim_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._done: set[str] = set()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._during,
            name=f"fault-presence-{self.session_id}",
            daemon=True,
        )
        self._thread.start()

    def _claim(self, phase: str) -> bool:
        with self._claim_lock:
            if phase in self._done:
                return False
            self._done.add(phase)
            return True

    def _owns_slot(self) -> bool:
        """Return False if another attempt has replaced ``run.json`` in this slot."""
        current = read_json_record(self.session_dir / RUN_FILENAME)
        if self._initial_run is not None:
            if current is None:
                return False
            return all(
                current.get(field) == self._initial_run.get(field)
                for field in ("session_id", "agent_session_id", "created_at")
            )
        return current is None

    def _error_record(self, phase: str, message: str) -> dict[str, Any]:
        return {
            "phase": phase,
            "timestamp": datetime.now(UTC).isoformat(),
            "fault": None,
            "result": "error",
            "scope": "artifact",
            "check": "recheck_artifact",
            "evidence": {},
            "error": message,
        }

    def _publish(
        self, record: dict[str, Any], *, deadline: float | None = None
    ) -> None:
        with self._publish_lock:
            if self._cancelled.is_set():
                return
            if self._closed.is_set():
                return
            # The timer thread, and an engine serving several trials, must
            # write to this trial's event log.
            with session_mutation_lock():
                if (
                    not self._owns_slot()
                    or self._cancelled.is_set()
                    or self._closed.is_set()
                    or (deadline is not None and _monotonic() >= deadline)
                ):
                    return
                bind_session_dir(self.session_dir)
                try:
                    stream = (self.session_dir / "nika.jsonl").open(
                        "a", encoding="utf-8"
                    )
                except OSError:
                    return
            # Opening under the slot guard pins the destination even if the
            # logger blocks while a later attempt reuses the directory.
            with stream, pinned_events(stream):
                with self._claim_lock:
                    if (
                        self._cancelled.is_set()
                        or self._closed.is_set()
                        or (deadline is not None and _monotonic() >= deadline)
                    ):
                        return
                log_presence_check(record)

    def _run_phase(self, phase: str) -> None:
        if not self._claim(phase):
            return
        with self._read_lock:
            if self._cancelled.is_set() or self._closed.is_set():
                return
            try:
                check = self._check()
                record = presence_record(check, phase)
            except Exception as exc:  # noqa: BLE001 - preserve read error as evidence
                record = self._error_record(phase, f"{type(exc).__name__}: {exc}")
            self._publish(record)

    def _during(self) -> None:
        if self._stop.wait(self.delay_sec):
            return
        self._run_phase("during_agent")

    def cancel(self) -> None:
        """Stop the timer and skip any reads that have not published yet."""
        self._stop.set()
        with self._claim_lock:
            self._cancelled.set()
            self._done.update(("during_agent", "before_cleanup"))

    def finish(self, *, timeout_sec: float = FINISH_TIMEOUT_SEC) -> None:
        """Stop the timer, then run the final check within one bounded deadline."""
        deadline = _monotonic() + max(0.0, float(timeout_sec))
        self._stop.set()
        if not self._claim("before_cleanup"):
            return

        def remaining():
            return max(0.0, deadline - _monotonic())

        # Reserve a small part of the same budget for timeout evidence.
        read_deadline = deadline - min(0.05, remaining() / 3)

        def read():
            if not self._read_lock.acquire(
                timeout=max(0.0, read_deadline - _monotonic())
            ):
                return
            try:
                if (
                    self._closed.is_set()
                    or self._cancelled.is_set()
                    or _monotonic() >= read_deadline
                ):
                    return
                try:
                    record = presence_record(self._check(), "before_cleanup")
                except Exception as exc:  # noqa: BLE001 - Record failed probes as evidence.
                    record = self._error_record("before_cleanup", str(exc))
                if _monotonic() >= read_deadline:
                    return
                result.append(record)
            finally:
                self._read_lock.release()

        result = []
        try:
            if remaining() <= 0 or self._cancelled.is_set():
                return
            worker = threading.Thread(target=read, daemon=True)
            worker.start()
            worker.join(max(0.0, read_deadline - _monotonic()))
            if remaining() <= 0:
                return
            record = (
                result[0]
                if result
                else self._error_record(
                    "before_cleanup",
                    "Timed out running before_cleanup fault presence check",
                )
            )
            publisher = threading.Thread(
                target=self._publish,
                args=(record,),
                kwargs={"deadline": deadline},
                daemon=True,
            )
            publisher.start()
            publisher.join(remaining())
        finally:
            with self._claim_lock:
                self._closed.set()
