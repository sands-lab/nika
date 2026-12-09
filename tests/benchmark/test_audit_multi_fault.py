"""Audit identities and evidence requirements for catalog combinations."""

from copy import deepcopy

import pytest
import yaml

from nika.problems.combinations import get_combination, task_placement
from nika.problems.multi import fault_instance_keys
from nika.workflows.benchmark.admission_receipt import (
    CaseVerdict,
    required_stages_for_row,
)
from nika.workflows.benchmark.load_config import normalize_benchmark_row
from scripts.benchmark_audit.environment import (
    CaseAudit,
    StageResult,
    identity_from_row,
)
from scripts.benchmark_audit.matrix import _copy_row, audit_plan

pytestmark = pytest.mark.contract

TIMED = "latent_adjacency_cut"
REPEATED = "redundant_links_both_lost"


def _row(name: str) -> dict:
    return normalize_benchmark_row(get_combination(name).rows()[0])


def _keys(row: dict) -> list[str]:
    return list(task_placement(row))


def test_audit_preserves_nested_failures_and_timing():
    row = _row(TIMED)
    copied = _copy_row(row)
    assert copied["schedule"] == row["schedule"]
    assert copied["problems"] == row["problems"]
    assert identity_from_row(copied).key() == identity_from_row(row).key()
    later = deepcopy(copied)
    later["schedule"]["events"][1]["at"] += 10
    assert identity_from_row(later).key() != identity_from_row(row).key()


def test_audit_keeps_each_repeated_placement():
    row = _row(REPEATED)
    copied = _copy_row(row)
    assert copied["inject"] == row["inject"]
    moved = deepcopy(copied)
    moved["inject"]["link_down[2]"]["intf_name"] = "eth9"
    assert identity_from_row(moved).key() != identity_from_row(row).key()


@pytest.mark.parametrize("status", ["resolved", "unresolved"])
def test_audit_preserves_benchmark_case_image_identity(monkeypatch, status):
    from nika.firecracker import case

    row = _row(REPEATED)
    row["root_causes"] = [
        {
            "resource": {"kind": "interface", "node": "router_core_1", "name": port},
            "fault_type": "link_down",
        }
        for port in ("eth1", "eth0")
    ]
    row["root_causes_status"] = status
    if status == "unresolved":
        row.pop("root_causes")
    monkeypatch.setattr(case, "image_key", lambda params: "same-lab")
    copied = _copy_row(row)
    assert copied.get("root_causes") == row.get("root_causes")
    assert copied.get("root_causes_status") == status
    assert case.case_key(copied) == case.case_key(row)
    assert identity_from_row(copied).key() == identity_from_row(row).key()


def _combination_stages(row: dict) -> list[StageResult]:
    return [
        StageResult(stage=name, status="pass")
        for name in (
            "baseline_lab",
            "baseline_agent_view",
            "combination_matrix",
            "sham_oracle",
            *(f"neighbor_oracle:{key}" for key in _keys(row)),
            "timeline",
            "inject_artifact",
            "leak_scan",
            "symptom",
            "oracle",
            "recovery",
            "final_lab",
        )
    ]


@pytest.mark.parametrize("name", [TIMED, REPEATED])
def test_combination_admission_requires_relation_oracle_and_recovery(name):
    row = _row(name)
    stages = _combination_stages(row)
    assert {stage.stage for stage in stages} == required_stages_for_row(row)
    audit = CaseAudit(
        identity=identity_from_row(row), stages=stages, symptom_probe="combination"
    )
    assert audit.admission() == "pass"
    for required in (
        "combination_matrix",
        "timeline",
        "symptom",
        "oracle",
        "recovery",
        "sham_oracle",
        *(f"neighbor_oracle:{key}" for key in _keys(row)),
    ):
        incomplete = audit.model_copy(
            update={"stages": [s for s in stages if s.stage != required]}
        )
        assert incomplete.admission() != "pass"
    # A placement with no look-alike on the deployment is exempt, as one fault is.
    exempt = [
        StageResult(
            stage=stage.stage,
            status="not_applicable",
            reason="no_confusable_on_scenario",
        )
        if stage.stage == f"neighbor_oracle:{_keys(row)[0]}"
        else stage
        for stage in stages
    ]
    assert audit.model_copy(update={"stages": exempt}).admission() == "pass"


@pytest.mark.parametrize("name", [TIMED, REPEATED])
def test_receipt_requires_every_placement_control_and_the_live_relation(name):
    row = _row(name)
    static = {"config": "pass", "static_healthy": "pass", "static_fault": "pass"}
    stages = {stage: "pass" for stage in required_stages_for_row(row)} | static

    def verdict(statuses, reasons=None):
        return CaseVerdict(
            verdict="pass",
            stages=statuses,
            reasons=reasons or {},
            evidence_sha256="0" * 64,
        )

    assert verdict(stages).passing(row)
    for key in _keys(row):
        missing = {k: v for k, v in stages.items() if k != f"neighbor_oracle:{key}"}
        assert not verdict(missing).passing(row)
    # The static gate's reasoned status for an unmodeled injection is not
    # evidence of the joint relation.
    unmodeled = {"static_fault": "No static fault specification for this injection"}
    assert verdict(stages | {"static_fault": "not_applicable"}, unmodeled).passing(row)
    assert not verdict(
        stages | {"static_fault": "not_applicable", "symptom": "not_applicable"},
        unmodeled | {"symptom": "No static fault specification for this injection"},
    ).passing(row)
    without_relation = {k: v for k, v in stages.items() if k != "combination_matrix"}
    assert not verdict(without_relation).passing(row)


def test_matrix_plans_multi_fault_tasks_and_rejects_timed_single_faults(tmp_path):
    rows = [_row(TIMED), _row(REPEATED)]
    tasks = tmp_path / "tasks.yaml"
    authored = [get_combination(name).rows()[0] for name in (TIMED, REPEATED)]
    tasks.write_text(yaml.safe_dump({"cases": authored}))
    plan = audit_plan(cases_file=[tasks])
    assert [row["problem"] for row in plan] == [row["problem"] for row in rows]
    assert plan[0]["schedule"] == rows[0]["schedule"]
    assert plan[1]["inject"] == rows[1]["inject"]
    single = {
        "scenario": "campus_lan",
        "topo_size": "s",
        "schedule": {
            "events": [
                {
                    "problem": "link_down",
                    "inject": {"host_name": "router_core_1", "intf_name": "eth0"},
                    "at": 10,
                }
            ]
        },
    }
    tasks.write_text(yaml.safe_dump({"cases": [single]}))
    with pytest.raises(ValueError, match="multi-fault task"):
        audit_plan(cases_file=[tasks])


@pytest.mark.parametrize("name", [TIMED, REPEATED])
def test_each_placement_gets_its_own_look_alike_control(monkeypatch, name):
    from scripts.benchmark_audit import live

    row = _row(name)
    placement = task_placement(row)
    seen = []

    def neighbor_rows(source, shared):
        seen.append((source["problem"], source["inject"], set(shared)))
        assert "problems" not in source and "schedule" not in source
        return [], {}

    monkeypatch.setattr(live, "neighbor_rows", neighbor_rows)
    stages = live.combination_neighbor_stages(row)
    keys = fault_instance_keys(
        [event["problem"] for event in row["schedule"]["events"]]
        if row.get("schedule")
        else row["problems"]
    )
    assert [stage.stage for stage in stages] == [
        f"neighbor_oracle:{key}" for key in keys
    ]
    assert all(stage.status == "not_applicable" for stage in stages)
    assert all(stage.reason == "no_confusable_on_scenario" for stage in stages)
    active = {fault for fault, _, _ in seen}
    assert [inject for _, inject, _ in seen] == [placement[key] for key in keys]
    # Failure types active in the task are not look-alikes of its members.
    assert all(shared == active for _, _, shared in seen)
