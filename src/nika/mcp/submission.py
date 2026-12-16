"""Freeze diagnosis and derive the final submission prompt context."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent.protocols import DIAGNOSIS
from agent.runtime.contract import MESSAGES_FILENAME
from nika.failures.ownership import ownership_entries
from nika.failures.rca.inventory import (
    catalog_resources,
    load_session_offline_net_env,
)
from nika.failures.registry import failure_names
from nika.incident import is_healthy_case
from nika.mcp.gateway.session_registry import get_session
from nika.utils.locks import host_file_lock
from nika.utils.logger import event_origin
from nika.utils.session_artifacts import append_jsonl_lines
from nika.utils.session_store import SessionStore


def fault_candidates() -> list[str]:
    """The engine offers every registered fault independent of the active case."""
    return sorted(name for name in failure_names() if not is_healthy_case(name))


def _trajectory_path(session_id: str) -> Path:
    entry = get_session(session_id)
    if entry is None:
        raise KeyError("MCP gateway session not registered")
    return Path(entry.session_dir) / MESSAGES_FILENAME


def _frozen_report(path: Path) -> str | None:
    if not path.is_file():
        return None
    # Unicode line separators inside a report are valid JSON string content.
    for line in reversed(path.read_text(encoding="utf-8").split("\n")):
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("event") == "diagnosis_frozen":
            report = event.get("report")
            return report if isinstance(report, str) else ""
    return None


def freeze_diagnosis(session_id: str, report: str) -> dict[str, str]:
    """Append the immutable final report to the diagnosis trajectory once."""
    from nika.execution.schedule import ScheduleError, scheduler_for

    scheduler = scheduler_for(session_id)
    if scheduler is not None:
        scheduler.raise_if_failed()
        if not scheduler.complete.is_set():
            raise ScheduleError(
                "Observation must finish before diagnosis can be frozen"
            )
    path = _trajectory_path(session_id)
    with host_file_lock(path):
        existing = _frozen_report(path)
        if existing is not None:
            return {"report": existing}
        event = {
            "timestamp": datetime.now(UTC).isoformat(),
            "phase": DIAGNOSIS,
            "event": "diagnosis_frozen",
            "report": report,
            **event_origin(),
        }
        append_jsonl_lines(path, [json.dumps(event, ensure_ascii=False)])
    return {"report": report}


def load_frozen_diagnosis_report(session_id: str) -> str | None:
    """Return the frozen diagnosis report, or ``None`` if not yet frozen."""
    return _frozen_report(_trajectory_path(session_id))


def load_submission_catalog(session_id: str) -> dict[str, Any]:
    """Fault ontology + resources for the submission prompt (no freeze required)."""
    row = SessionStore().get_session(session_id)
    env = load_session_offline_net_env(row)
    k8s_services, k8s_network_policies = _live_k8s_objects(row)
    resources = catalog_resources(
        env,
        k8s_ingresses=getattr(env, "kubernetes_ingresses", ()),
        k8s_services=k8s_services,
        k8s_network_policies=k8s_network_policies,
    )
    return {
        "fault_ontology": ownership_entries(fault_candidates()),
        "resources": [{"id": item.id, "kind": str(item.kind)} for item in resources],
    }


def _live_k8s_objects(row: dict[str, Any]) -> tuple[list[dict], list[dict]]:
    """All Services and NetworkPolicies of a k8s session's cluster.

    k8s ground truth names cluster objects, so they must be submittable; list
    every object (not just GT ones) to keep the catalog answer-neutral.
    """
    from nika.mcp.k8s.client import K8sClient, resolve_kubeconfig_path

    try:
        kubeconfig = resolve_kubeconfig_path(row)
    except FileNotFoundError:
        return [], []  # Not a k8s session.
    k8s = K8sClient(kubeconfig=kubeconfig)
    try:
        return (
            k8s.list_services(all_namespaces=True),
            k8s.get_network_policies(all_namespaces=True),
        )
    finally:
        k8s.close()


def load_submission_context(session_id: str) -> dict[str, Any]:
    """Build prompt-only context from immutable trajectory and scenario metadata."""
    report = load_frozen_diagnosis_report(session_id)
    if report is None:
        raise RuntimeError("Diagnosis must be frozen before submission.")
    catalog = load_submission_catalog(session_id)
    return {
        "diagnosis_report": report,
        "fault_ontology": catalog["fault_ontology"],
        "resources": catalog["resources"],
    }
