"""Lightweight fault-artifact checks for a running benchmark trial.

``verify_fault`` often reads state that ``inject_fault`` stored on the same
problem instance (ASN, proxy handle, applied sysctl, CPU quota). A new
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
from datetime import UTC, datetime
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nika.utils.logger import bind_session_dir, log_event
from nika.utils.session_artifacts import json_safe

DURING_AGENT_DELAY_SEC = 2.0

_BOUND: dict[str, tuple[Any, Any]] = {}
_BOUND_LOCK = threading.Lock()


def bind_injected_problem(session_id: str, problem: Any, params: Any) -> None:
    """Keep the injecting instance for later artifact rechecks."""
    with _BOUND_LOCK:
        _BOUND[session_id] = (problem, params)


def clear_injected_problem(session_id: str) -> None:
    with _BOUND_LOCK:
        _BOUND.pop(session_id, None)


def bound_injected_problem(session_id: str) -> tuple[Any, Any] | None:
    with _BOUND_LOCK:
        return _BOUND.get(session_id)


def fault_label(problem: Any) -> str:
    name = getattr(problem, "root_cause_name", None)
    if isinstance(name, str) and name:
        return name
    if isinstance(name, (list, tuple)) and name:
        return ",".join(str(item) for item in name)
    return type(problem).__name__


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
    try:
        from nika.remote.config import is_remote_enabled

        return bool(is_remote_enabled())
    except Exception:  # noqa: BLE001 - remote config must not break a local trial
        return False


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
    details = verify_result.get("details") if isinstance(verify_result, dict) else {}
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
    """Read artifacts on the bound instance. Never constructs a new problem."""
    from nika.workflows.schedule import scheduler_for

    scheduler = scheduler_for(session_id)
    scheduled = scheduler is not None and not scheduler.plan.static
    bound = bound_injected_problem(session_id)
    if bound is None and not scheduled:
        return {
            "present": False,
            "fault": None,
            "scope": "artifact",
            "check": "recheck_artifact",
            "evidence": {},
            "error": "injected problem instance is not bound in this process",
            "unbound": True,
        }
    problem, params = bound if bound is not None else (None, None)
    fault = fault_label(problem) if problem is not None else "scheduled"
    try:
        raw = (
            scheduler.recheck_artifact()
            if scheduled
            else recheck_artifact_with_retry(problem, params)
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
    evidence = raw.get("evidence") if isinstance(raw.get("evidence"), dict) else {}
    if getattr(problem, "dynamic_artifact", False):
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


def recheck_artifact_with_retry(problem: Any, params: Any) -> dict[str, Any]:
    """Read the artifact again once after an absent or failed read; never replay injection.

    Many checks reduce a timed-out command to a boolean, so a busy container
    can read as absent once. A parser that raises on a ``[TIMEOUT]`` sentinel
    is retried the same way.
    """
    raw: Any = None
    for attempt in range(2):
        try:
            raw = problem.recheck_artifact(params)
        except Exception:  # noqa: BLE001 - retry a transient timeout once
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


def _engine_fault_check(session_id: str, session_dir: Path) -> Any:
    """Ask an engine without its own presence checks for one artifact read."""
    from nika.benchmark_engine import benchmark_engine
    from nika.benchmark_engine.protocol import TrialHandle

    return benchmark_engine().fault_check(
        TrialHandle(session_id=session_id, trial_dir=str(session_dir))
    )


class PresenceWatch:
    """One during-agent read and one read before lab cleanup.

    The during-agent read waits ``delay_sec``, then runs once. If the agent
    returns first, ``finish`` performs only the final read. Reads are
    only logged; they do not change the trial outcome. *check* returns a
    ``FaultCheck``; the engine passes its own, and the frontend's default asks
    an engine that does not run these checks itself through ``fault_check``.
    Such an engine reports ``error`` both when its read broke and when it
    cannot recheck faults at all (release 0.1.0), so the default check logs no
    ``error`` record and validity reports the trial's presence as unverified.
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
        self._legacy = check is None
        self._check = check or (
            lambda: _engine_fault_check(self.session_id, self.session_dir)
        )
        self._stop = threading.Event()
        self._claim_lock = threading.Lock()
        self._read_lock = threading.Lock()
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

    def _run_phase(self, phase: str) -> None:
        if not self._claim(phase):
            return
        with self._read_lock:
            check = self._check()
            if self._legacy and check.result == "error":
                return
            record = presence_record(check, phase)
            # The timer thread, and an engine serving several trials, must
            # write to this trial's event log.
            bind_session_dir(self.session_dir)
            log_presence_check(record)

    def _during(self) -> None:
        if self._stop.wait(self.delay_sec):
            return
        self._run_phase("during_agent")

    def cancel(self) -> None:
        """Stop the timer and skip the reads that have not run yet."""
        self._stop.set()
        with self._claim_lock:
            self._done.update(("during_agent", "before_cleanup"))

    def finish(self) -> None:
        """Stop the timer, then read artifacts that have not been read yet."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=60.0)
        self._run_phase("before_cleanup")
