"""Compact release admission evidence shared by the matrix and split freeze."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from nika.workflows.benchmark.resume import benchmark_row_fingerprint

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ImageID = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
GitCommit = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
Status = Literal[
    "pass", "fail", "no_evidence", "not_applicable", "unsupported", "not_run", "skipped"
]


def evidence_digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def case_id(row) -> str:
    return hashlib.sha256(benchmark_row_fingerprint(row).encode()).hexdigest()


# Stages a multi-fault task records besides its baseline and per-placement
# ``neighbor_oracle:<instance key>`` controls. ``combination_matrix`` injects
# each placement alone and together; ``timeline`` injects the task as a trial
# does; ``symptom`` reads the catalog's joint or masked relation on it.
COMBINATION_STAGES = frozenset(
    {
        "baseline_agent_view",
        "sham_oracle",
        "combination_matrix",
        "timeline",
        "inject_artifact",
        "leak_scan",
        "symptom",
        "oracle",
        "recovery",
        "final_lab",
    }
)
NEIGHBOR_EXEMPTION = "no_confusable_on_scenario"


def combination_instance_keys(row) -> list[str]:
    """Instance keys of a multi-fault row's placements; empty for one fault."""
    from nika.problems.multi import fault_instance_keys
    from nika.workflows.benchmark.multi_fault import row_member_problems

    members = row_member_problems(row)
    return fault_instance_keys(members) if len(members) > 1 else []


def required_stages_for_row(row) -> set[str]:
    """Live stages that admit ``row``, including one control per placement."""
    keys = combination_instance_keys(row)
    if not keys:
        return required_stages(row["problem"] == "healthy", row.get("traffic"))
    baseline = (
        {"baseline_lab", "baseline_traffic"} if row.get("traffic") else {"baseline_lab"}
    )
    return baseline | COMBINATION_STAGES | {f"neighbor_oracle:{key}" for key in keys}


def required_stages(healthy, traffic=False):
    baseline = {"baseline_lab", "baseline_traffic"} if traffic else {"baseline_lab"}
    if healthy:
        return baseline | {"agent_view", "oracle", "final_lab"}
    return baseline | {
        "baseline_path",
        "sham_symptom",
        "sham_oracle",
        "neighbor_oracle",
        "baseline_agent_view",
        "inject_artifact",
        "leak_scan",
        "symptom",
        "oracle",
        "control_path",
        "persistence_artifact",
        "persistence_symptom",
        "final_artifact",
        "final_symptom",
    }


class CompactModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CaseVerdict(CompactModel):
    verdict: Literal["pass", "fail"]
    stages: dict[str, Status]
    reasons: dict[str, Annotated[str, Field(max_length=320)]] = Field(
        default_factory=dict
    )
    evidence_sha256: Digest

    def passing(self, row):
        """Whether every required stage passed or carries its allowed exemption.

        A multi-fault row requires its joint stages and one look-alike control
        per placement. The static gate's reasoned ``static_fault`` status for
        an unmodeled injection never stands in for the live joint relation.
        """
        combined = bool(combination_instance_keys(row))
        required = required_stages_for_row(row) | {
            "config",
            "static_healthy",
            "static_fault",
        }
        if row["problem"] != "healthy" and not combined:
            required.add("deployed_effect")
        exemptions = {
            "control_path": "no_control_path",
            "neighbor_oracle": NEIGHBOR_EXEMPTION,
            **{
                f"neighbor_oracle:{key}": NEIGHBOR_EXEMPTION
                for key in combination_instance_keys(row)
            },
        }
        return (
            self.verdict == "pass"
            and required <= self.stages.keys()
            and all(
                status == "pass"
                or (
                    status == "not_applicable"
                    and self.reasons.get(stage)
                    and (
                        stage
                        in {
                            "config",
                            "static_healthy",
                            "static_fault",
                            "static_scope",
                            "deployed_effect",
                        }
                        or self.reasons[stage] == exemptions.get(stage)
                    )
                )
                for stage, status in self.stages.items()
            )
        )


class AdmissionReceipt(CompactModel):
    version: Literal[1]
    git_commit: GitCommit
    git_dirty: Literal[False]
    images: dict[str, ImageID]
    cases: dict[Digest, CaseVerdict]


def validate_receipt(receipt, rows, git_state, required_images):
    commit, dirty = git_state
    if dirty or receipt.git_commit != commit:
        raise ValueError("Admission requires evidence from the current clean commit")
    expected = {case_id(row): row for row in rows}
    if not expected or receipt.cases.keys() != expected.keys():
        raise ValueError("Admission receipt does not cover the candidate cases exactly")
    for key, row in expected.items():
        if not receipt.cases[key].passing(row):
            raise ValueError(f"Admission failed for {row['scenario']} {row['problem']}")
    if (
        not required_images
        or not required_images.keys() <= receipt.images.keys()
        or any(
            receipt.images[name] != digest for name, digest in required_images.items()
        )
    ):
        raise ValueError("Admission image digests differ from the required images")
