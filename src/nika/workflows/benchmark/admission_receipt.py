"""Release admission receipt that the split freeze validates."""

from __future__ import annotations

import hashlib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from nika.workflows.benchmark.multi_fault import row_problems
from nika.workflows.benchmark.resume import benchmark_row_fingerprint

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ImageID = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
GitCommit = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
Status = Literal[
    "pass", "fail", "no_evidence", "not_applicable", "unsupported", "not_run", "skipped"
]


def case_id(row) -> str:
    return hashlib.sha256(benchmark_row_fingerprint(row).encode()).hexdigest()


def required_stages(healthy, traffic=False, *, multi_fault=False):
    baseline = {"baseline_lab", "baseline_traffic"} if traffic else {"baseline_lab"}
    if healthy:
        return baseline | {"agent_view", "oracle", "final_lab"}
    if multi_fault:
        return baseline | {
            "baseline_path",
            "sham_symptom",
            "baseline_agent_view",
            "sham_oracle",
            "inject_artifact",
            "leak_scan",
            "symptom",
            "oracle",
            "persistence_artifact",
            "persistence_symptom",
            "final_artifact",
            "final_symptom",
        }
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
        multi = len(row_problems(row)) > 1
        required = required_stages(
            row["problem"] == "healthy", row.get("traffic"), multi_fault=multi
        ) | {
            "config",
            "static_healthy",
            "static_fault",
        }
        if row["problem"] != "healthy":
            required.add("deployed_effect")
        exemptions = {
            "control_path": "no_control_path",
            "neighbor_oracle": "no_confusable_on_scenario",
        }
        allowed_na = {
            "config",
            "static_healthy",
            "static_fault",
            "static_scope",
            "deployed_effect",
        }
        if multi:
            allowed_na.add("neighbor_oracle")
        return (
            self.verdict == "pass"
            and required <= self.stages.keys()
            and all(
                status == "pass"
                or (
                    status == "not_applicable"
                    and self.reasons.get(stage)
                    and (
                        stage in allowed_na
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
