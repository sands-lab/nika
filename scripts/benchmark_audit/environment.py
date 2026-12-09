"""Status rules for a full environment audit of one benchmark case.

``pass`` is the only status that admits a case. ``skipped``, ``unsupported``,
``no_evidence``, ``not_run``, and ``fail`` stay distinct and do not admit.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from scripts.benchmark_audit.provenance import AuditProvenance
from nika.workflows.benchmark.admission_receipt import (
    NEIGHBOR_EXEMPTION,
    required_stages_for_row,
)
from nika.workflows.benchmark.multi_fault import row_problems
from nika.workflows.benchmark.resume import benchmark_row_fingerprint

AuditStatus = Literal[
    "pass",
    "fail",
    "not_applicable",
    "skipped",
    "unsupported",
    "no_evidence",
    "not_run",
]

# Higher rank wins when several stage statuses are combined.
_STATUS_RANK: dict[str, int] = {
    "pass": 0,
    "not_applicable": 2,
    "not_run": 1,
    "skipped": 2,
    "unsupported": 3,
    "no_evidence": 4,
    "fail": 5,
}

_REASON_STATUS: dict[str, AuditStatus] = {
    "no_verify_lab": "unsupported",
    "no_probe_path": "no_evidence",
    "custom_requires_problem_instance": "no_evidence",
    "no_control_path": "unsupported",
    "undeclared_symptom": "unsupported",
    "not_run": "not_run",
}


class CaseIdentity(BaseModel):
    """The fields that name one benchmark case."""

    model_config = ConfigDict(extra="forbid")

    scenario: str
    topo_size: str = ""
    telemetry: list[str] = Field(default_factory=list)
    topo: str = ""
    backend: str = ""
    igp: str = ""
    bgp_mode: str = ""
    rpki: str = ""
    device_profile: str = ""
    fault: str
    # Failure placements of a multi-fault task, in order; empty for one fault.
    problems: list[str] = Field(default_factory=list)
    # Authored timeline of a timed task.
    schedule: dict[str, Any] | None = None
    inject: dict[str, Any] = Field(default_factory=dict)
    # Background traffic profile of the case; empty when it runs without one.
    traffic: dict[str, Any] = Field(default_factory=dict)

    def row(self) -> dict[str, Any]:
        """The failure fields of the case as a benchmark row."""
        return {
            "problem": self.fault,
            **({"problems": self.problems} if self.problems else {}),
            **({"schedule": self.schedule} if self.schedule is not None else {}),
            "inject": self.inject,
            "traffic": self.traffic or None,
        }

    def key(self) -> str:
        """The benchmark row fingerprint of this case."""
        return benchmark_row_fingerprint(
            {
                "scenario": self.scenario,
                "problem": self.fault,
                "topo_size": self.topo_size,
                "igp": self.igp,
                "bgp_mode": self.bgp_mode,
                "rpki": self.rpki.lower() == "true",
                "backend": self.backend,
                "topo": self.topo,
                "telemetry": self.telemetry,
                "device_profile": self.device_profile,
                **self.row(),
            }
        )


class StageResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: str
    status: AuditStatus
    reason: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    started_at: str | None = None
    duration_sec: float | None = None


class CaseAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity: CaseIdentity
    stages: list[StageResult] = Field(default_factory=list)
    symptom_probe: str = ""
    provenance: AuditProvenance | None = None

    cross_checks: dict[str, StageResult] = Field(default_factory=dict)

    def admission(self) -> AuditStatus:
        required = required_stages_for_row(self.identity.row())
        # A control path is required when the topology has one. When every
        # peer path crosses the root cause, the stage records no_control_path
        # with the reason, and the baseline, negative control, and repeated
        # symptom reads still establish the effect.
        statuses = []
        for stage in self.stages:
            if (
                stage.stage == "control_path"
                and stage.status == "unsupported"
                and stage.reason == "no_control_path"
            ):
                continue
            if stage.status == "not_applicable" and (
                (stage.stage == "deployed_effect" and stage.reason)
                or (
                    stage.stage.partition(":")[0] == "neighbor_oracle"
                    and stage.reason == NEIGHBOR_EXEMPTION
                )
            ):
                continue
            statuses.append(stage.status)
        if (
            required - {stage.stage for stage in self.stages}
            and admission_status(statuses) == "pass"
        ):
            statuses.append("no_evidence")
        return admission_status(statuses)


def admission_status(statuses: list[str]) -> AuditStatus:
    """Combine stage statuses. An empty list is ``not_run``."""
    if not statuses:
        return "not_run"
    unknown = [item for item in statuses if item not in _STATUS_RANK]
    if unknown:
        raise ValueError(f"unknown audit status: {unknown[0]}")
    return max(statuses, key=lambda item: _STATUS_RANK[item])  # type: ignore[return-value]


def classify_observation(
    payload: dict[str, Any] | None, *, ok: bool | None = None
) -> tuple[AuditStatus, str | None]:
    """Map a probe payload to an audit status.

    ``skipped``, ``unsupported``, and a missing payload
    do not become ``pass``, even when a caller also passes ``ok=True``.
    """
    if not isinstance(payload, dict) or not payload:
        return "no_evidence", "missing observation"
    reason = payload.get("reason")
    reason_text = str(reason) if reason else ""
    if payload.get("skipped") or reason_text in _REASON_STATUS:
        key = reason_text or "skipped"
        return _REASON_STATUS.get(key, "skipped"), key
    error = payload.get("error") or _nested_error(payload)
    if error:
        error_text = str(error)
        mapped = _REASON_STATUS.get(error_text)
        if mapped is not None:
            return mapped, error_text
        return "fail", error_text
    if ok is False or payload.get("verified") is False:
        return "fail", "observation failed"
    if ok is True or payload.get("verified") is True:
        return "pass", None
    return "no_evidence", "missing observation"


def _nested_error(payload: dict[str, Any]) -> str | None:
    """An error reported by a before, after, or details snapshot."""
    for key in ("before", "after", "details"):
        inner = payload.get(key)
        if isinstance(inner, dict) and inner.get("error"):
            return str(inner["error"])
    return None


def identity_from_row(row: dict[str, Any]) -> CaseIdentity:
    """Build a case identity from a release or benchmark row."""
    inject = row.get("inject") or {}
    rpki = row.get("rpki")
    return CaseIdentity(
        scenario=str(row.get("scenario") or ""),
        topo_size=str(row.get("topo_size") or ""),
        topo=str(row.get("topo") or ""),
        telemetry=list(row.get("telemetry") or []),
        backend=str(row.get("backend") or ""),
        igp=str(row.get("igp") or ""),
        bgp_mode=str(row.get("bgp_mode") or ""),
        rpki="" if rpki is None else str(rpki),
        device_profile=str(row.get("device_profile") or ""),
        fault=str(row.get("problem") or row.get("fault") or ""),
        problems=row_problems(row) if len(row_problems(row)) > 1 else [],
        schedule=row.get("schedule"),
        inject=dict(inject) if isinstance(inject, dict) else {},
        traffic=dict(row.get("traffic") or {}),
    )
