"""Status rules for the admission checks for one task.

``pass`` is the only status that admits a case. ``skipped``, ``unsupported``,
``no_evidence``, ``not_run``, and ``fail`` stay distinct and do not admit.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from nika.incident import row_failures
from nika.release.admission_receipt import required_stages
from nika.task_identity import benchmark_row_fingerprint
from scripts.release_admission.provenance import AdmissionProvenance

AdmissionStatus = Literal[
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

_REASON_STATUS: dict[str, AdmissionStatus] = {
    "no_verify_lab": "unsupported",
    "no_probe_path": "no_evidence",
    "custom_requires_failure_instance": "no_evidence",
    "no_control_path": "unsupported",
    "undeclared_symptom": "unsupported",
    "not_run": "not_run",
}


DEPLOYMENT_FIELDS = (
    "topo_size",
    "topo",
    "igp",
    "bgp_mode",
    "rpki",
    "backend",
    "device_profile",
)


def deployment_options(row):
    return {key: row[key] for key in DEPLOYMENT_FIELDS if row.get(key) is not None}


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
    inject: dict[str, Any] = Field(default_factory=dict)
    # Background traffic profile of the case; empty when it runs without one.
    traffic: dict[str, Any] = Field(default_factory=dict)

    def key(self) -> str:
        """The benchmark row fingerprint of this case."""
        return benchmark_row_fingerprint(
            {
                "scenario": self.scenario,
                "failure": self.fault,
                "topo_size": self.topo_size,
                "igp": self.igp,
                "bgp_mode": self.bgp_mode,
                "rpki": self.rpki.lower() == "true",
                "backend": self.backend,
                "topo": self.topo,
                "telemetry": self.telemetry,
                "device_profile": self.device_profile,
                "inject": self.inject,
                "traffic": self.traffic or None,
            }
        )


class StageResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: str
    status: AdmissionStatus
    reason: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    started_at: str | None = None
    duration_sec: float | None = None


class CaseResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity: CaseIdentity
    stages: list[StageResult] = Field(default_factory=list)
    symptom_probe: str = ""
    provenance: AdmissionProvenance | None = None

    cross_checks: dict[str, StageResult] = Field(default_factory=dict)

    def admission(self) -> AdmissionStatus:
        multi = len(row_failures({"failure": self.identity.fault})) > 1
        required = required_stages(
            self.identity.fault == "healthy",
            bool(self.identity.traffic),
            multi_fault=multi,
        )
        if self.identity.fault != "healthy":
            required.add("deployed_effect")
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
                    stage.stage == "neighbor_oracle"
                    and stage.reason == "no_confusable_on_scenario"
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


def admission_status(statuses: list[str]) -> AdmissionStatus:
    """Combine stage statuses. An empty list is ``not_run``."""
    if not statuses:
        return "not_run"
    unknown = [item for item in statuses if item not in _STATUS_RANK]
    if unknown:
        raise ValueError(f"unknown admission status: {unknown[0]}")
    return max(statuses, key=lambda item: _STATUS_RANK[item])  # type: ignore[return-value]


def classify_observation(
    payload: dict[str, Any] | None, *, ok: bool | None = None
) -> tuple[AdmissionStatus, str | None]:
    """Map a probe payload to an admission status.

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
    fault = str(row.get("failure") or "+".join(row_failures(row)))
    inject_copy = (
        {k: dict(v) if isinstance(v, dict) else v for k, v in inject.items()}
        if isinstance(inject, dict)
        else {}
    )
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
        fault=fault,
        inject=inject_copy,
        traffic=dict(row.get("traffic") or {}),
    )
