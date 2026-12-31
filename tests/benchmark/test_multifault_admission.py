"""Unit tests for multi-fault release admission and ground-truth enforcement."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from nika.failures.multi import MultiFault, MultiFaultParams
from nika.failures.rca.materialize import (
    assert_root_causes_match,
    combine_ground_truth,
    ground_truth_for_case,
)
from nika.failures.rca.models import canonical_root_causes
from nika.release.admission_receipt import (
    AdmissionReceipt,
    CaseVerdict,
    Status,
    case_id,
    required_stages,
    validate_receipt,
)
from nika.task_identity import benchmark_row_fingerprint
from scripts.release_admission import live, matrix, oracle_checks, plan, static_gate
from scripts.release_admission.environment import StageResult, identity_from_row

pytestmark = pytest.mark.unit

COMMIT = "a" * 40
IMAGES = {"nika/router:test": "sha256:" + "1" * 64}

SINGLE_ROW: dict = {
    "scenario": "dc_clos",
    "topo_size": "s",
    "failure": "link_down",
    "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
}

MULTI_ROW: dict = {
    "scenario": "enterprise_branch",
    "topo_size": "s",
    "failure": "wireguard_peer_key_misconfiguration+link_down",
    "failures": ["wireguard_peer_key_misconfiguration", "link_down"],
    "inject": {
        "wireguard_peer_key_misconfiguration": {
            "host_name": "br1_edge",
            "intf_name": "wg_hq_b",
            "scope": "interface",
        },
        "link_down": {
            "host_name": "isp1_core",
            "intf_name": "eth2",
        },
    },
    "root_causes": [
        {
            "resource": {"kind": "interface", "node": "br1_edge", "name": "wg_hq_b"},
            "fault_type": "wireguard_peer_key_misconfiguration",
        },
        {
            "resource": {"kind": "link", "name": "br1_edge:eth2--isp1_core:eth2"},
            "fault_type": "link_down",
        },
    ],
}


def _single_with_gt() -> dict:
    gt = ground_truth_for_case(
        failure=SINGLE_ROW["failure"],
        params=SINGLE_ROW["inject"],
        scenario=SINGLE_ROW["scenario"],
        topo_size=SINGLE_ROW["topo_size"],
    )
    return {**SINGLE_ROW, "root_causes": canonical_root_causes(gt.root_causes)}


def _stale_root_causes() -> list[dict]:
    return [
        {
            "resource": {"kind": "node", "node": "nonexistent_router"},
            "fault_type": "link_down",
        }
    ]


def test_root_causes_preserved_without_changing_case_id_or_fingerprint(tmp_path):
    with_gt = _single_with_gt()
    without_gt = dict(SINGLE_ROW)
    stale_gt = {**SINGLE_ROW, "root_causes": _stale_root_causes()}

    assert case_id(with_gt) == case_id(without_gt) == case_id(stale_gt)
    assert (
        benchmark_row_fingerprint(with_gt)
        == benchmark_row_fingerprint(without_gt)
        == benchmark_row_fingerprint(stale_gt)
    )
    assert (
        identity_from_row(with_gt).key()
        == identity_from_row(without_gt).key()
        == benchmark_row_fingerprint(without_gt)
    )

    cases_file = tmp_path / "cases.yaml"
    cases_file.write_text(yaml.safe_dump({"cases": [with_gt]}), encoding="utf-8")
    planned = matrix.admission_plan(cases_file=[cases_file])
    assert len(planned) == 1
    assert planned[0]["root_causes"] == with_gt["root_causes"]
    assert case_id(planned[0]) == case_id(with_gt)


def test_admission_plan_accepts_multifault_and_rejects_scheduled(tmp_path):
    cases_file = tmp_path / "multi.yaml"
    yaml_row = {k: v for k, v in MULTI_ROW.items() if k != "failure"}
    cases_file.write_text(yaml.safe_dump({"cases": [yaml_row]}), encoding="utf-8")

    planned = matrix.admission_plan(cases_file=[cases_file])
    assert len(planned) == 1
    concrete = planned[0]
    assert concrete["failure"] == MULTI_ROW["failure"]
    assert concrete["failures"] == MULTI_ROW["failures"]
    assert concrete["inject"] == MULTI_ROW["inject"]
    assert concrete["root_causes"] == MULTI_ROW["root_causes"]
    assert case_id(concrete) == case_id(MULTI_ROW)

    identity = identity_from_row(concrete)
    assert identity.fault == MULTI_ROW["failure"]
    assert identity.key() == benchmark_row_fingerprint(concrete)

    path = matrix.result_path(concrete, repeat=0)
    assert path.name.startswith(
        "enterprise_branch__wireguard_peer_key_misconfiguration+link_down__"
    )
    assert matrix.result_path(concrete, repeat=0) == path

    scheduled_file = tmp_path / "scheduled.yaml"
    scheduled_file.write_text(
        yaml.safe_dump(
            {
                "cases": [
                    {
                        "scenario": "dc_clos",
                        "topo_size": "s",
                        "schedule": {
                            "events": [
                                {
                                    "at_sec": 30,
                                    "action": "inject",
                                    "failure": "link_down",
                                    "inject": {
                                        "host_name": "client_1_1",
                                        "intf_name": "eth0",
                                    },
                                }
                            ]
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="scheduled"):
        matrix.admission_plan(cases_file=[scheduled_file])


def test_share_neighbors_skips_multifault_rows():
    rows = [dict(MULTI_ROW), dict(SINGLE_ROW)]
    matrix.share_neighbors(rows)
    assert rows[0]["_shared"] == {}
    assert "_reverse" not in rows[0]


def test_assign_execution_pools_routes_heavy_large_multifault_to_heavy_pool():
    heavy_multi = {
        "scenario": "dc_clos",
        "topo_size": "l",
        "failure": "link_down+web_dos_attack",
        "failures": ["link_down", "web_dos_attack"],
        "inject": {
            "link_down": {"host_name": "client_1_1", "intf_name": "eth0"},
            "web_dos_attack": {"host_name": "web_1"},
        },
    }
    light_multi = {
        "scenario": "dc_clos",
        "topo_size": "l",
        "failure": "link_down+dns_service_down",
        "failures": ["link_down", "dns_service_down"],
        "inject": {
            "link_down": {"host_name": "client_1_1", "intf_name": "eth0"},
            "dns_service_down": {"host_name": "dns_1"},
        },
    }
    pools = plan.assign_execution_pools([heavy_multi, light_multi])
    assert [r["failure"] for r in pools["heavy-large"]] == ["link_down+web_dos_attack"]
    assert [r["failure"] for r in pools["hosted-large"]] == [
        "link_down+dns_service_down"
    ]


def test_static_gate_rejects_stale_or_empty_root_causes_single_fault(
    tmp_path, monkeypatch
):
    valid = _single_with_gt()
    stale = {**valid, "root_causes": _stale_root_causes()}
    empty = {**valid, "root_causes": []}

    monkeypatch.setattr(static_gate, "stores_configs", lambda _: False)
    monkeypatch.setattr(static_gate, "design_spec", lambda *_: None)
    monkeypatch.setattr(static_gate, "committed_checks", lambda *_: ({}, False, False))

    ok_report = static_gate.run_static([valid], tmp_path / "ok")
    assert ok_report["cases"][case_id(valid)]["stages"]["static_healthy"] != "fail"

    for bad in (stale, empty):
        report = static_gate.run_static([bad], tmp_path / "bad")
        case = report["cases"][case_id(bad)]
        assert case["stages"]["static_healthy"] == "fail"
        assert "does not match" in case["reasons"]["static_healthy"]


def test_static_gate_validates_multifault_members_and_root_causes(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(static_gate, "stores_configs", lambda _: False)
    monkeypatch.setattr(static_gate, "design_spec", lambda *_: None)
    monkeypatch.setattr(static_gate, "committed_checks", lambda *_: ({}, False, False))

    ok_report = static_gate.run_static([MULTI_ROW], tmp_path / "multi-ok")
    ok_case = ok_report["cases"][case_id(MULTI_ROW)]
    assert "fail" not in ok_case["stages"].values()

    stale_multi = {**MULTI_ROW, "root_causes": [MULTI_ROW["root_causes"][0]]}
    stale_report = static_gate.run_static([stale_multi], tmp_path / "multi-stale")
    stale_case = stale_report["cases"][case_id(stale_multi)]
    assert stale_case["stages"]["static_healthy"] == "fail"
    assert "does not match" in stale_case["reasons"]["static_healthy"]

    bad_inject = {
        **MULTI_ROW,
        "inject": {
            **MULTI_ROW["inject"],
            "link_down": {"host_name": "no_such_device", "intf_name": "eth0"},
        },
    }
    bad_report = static_gate.run_static([bad_inject], tmp_path / "multi-bad-inject")
    bad_case = bad_report["cases"][case_id(bad_inject)]
    assert bad_case["stages"]["static_healthy"] == "fail"
    assert "no_such_device" in bad_case["reasons"]["static_healthy"]


def test_static_gate_rejects_root_causes_on_healthy_row(tmp_path, monkeypatch):
    bad_healthy = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "failure": "healthy",
        "inject": {},
        "root_causes": _stale_root_causes(),
    }
    monkeypatch.setattr(static_gate, "stores_configs", lambda _: False)
    monkeypatch.setattr(static_gate, "design_spec", lambda *_: None)
    monkeypatch.setattr(static_gate, "committed_checks", lambda *_: ({}, False, False))

    report = static_gate.run_static([bad_healthy], tmp_path / "healthy-bad")
    assert report["cases"][case_id(bad_healthy)]["stages"]["static_healthy"] == "fail"


def test_required_stages_keeps_single_and_healthy_unchanged_and_defines_multifault():
    assert required_stages(True) == {
        "baseline_lab",
        "agent_view",
        "oracle",
        "final_lab",
    }
    assert required_stages(True, traffic=True) == {
        "baseline_lab",
        "baseline_traffic",
        "agent_view",
        "oracle",
        "final_lab",
    }
    assert required_stages(False) == {
        "baseline_lab",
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
    assert required_stages(False, multi_fault=True) == {
        "baseline_lab",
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
    assert required_stages(False, traffic=True, multi_fault=True) == (
        required_stages(False, multi_fault=True) | {"baseline_traffic"}
    )


def _multifault_verdict(
    row: dict, *, extra_stages: dict[str, tuple[Status, str | None]] | None = None
) -> CaseVerdict:
    stages: dict[str, Status] = dict.fromkeys(
        required_stages(False, bool(row.get("traffic")), multi_fault=True)
        | {"config", "static_healthy", "static_fault"},
        "pass",
    )
    stages["deployed_effect"] = "not_applicable"
    reasons = {"deployed_effect": "Multi-fault deployed effect is not applicable"}
    if extra_stages:
        for key, (status, reason) in extra_stages.items():
            stages[key] = status
            if reason is not None:
                reasons[key] = reason
    return CaseVerdict(
        verdict="pass",
        stages=stages,
        reasons=reasons,
        evidence_sha256="b" * 64,
    )


def test_validate_receipt_for_multifault_rows():
    verdict = _multifault_verdict(
        MULTI_ROW,
        extra_stages={
            "neighbor_oracle": ("not_applicable", "no_confusable_on_scenario"),
            "control_path": ("not_applicable", "no_control_path"),
            "baseline_path": ("pass", None),
            "sham_symptom": ("pass", None),
            "persistence_symptom": ("pass", None),
            "final_symptom": ("pass", None),
        },
    )
    rec = AdmissionReceipt(
        version=1,
        git_commit=COMMIT,
        git_dirty=False,
        images=IMAGES,
        cases={case_id(MULTI_ROW): verdict},
    )
    validate_receipt(rec, [MULTI_ROW], (COMMIT, False), IMAGES)

    minimal = AdmissionReceipt(
        version=1,
        git_commit=COMMIT,
        git_dirty=False,
        images=IMAGES,
        cases={case_id(MULTI_ROW): _multifault_verdict(MULTI_ROW)},
    )
    validate_receipt(minimal, [MULTI_ROW], (COMMIT, False), IMAGES)

    for dropped in (
        "baseline_path",
        "sham_symptom",
        "sham_oracle",
        "inject_artifact",
        "symptom",
        "oracle",
        "leak_scan",
        "persistence_artifact",
        "persistence_symptom",
        "final_symptom",
    ):
        broken = _multifault_verdict(MULTI_ROW)
        del broken.stages[dropped]
        bad_rec = AdmissionReceipt(
            version=1,
            git_commit=COMMIT,
            git_dirty=False,
            images=IMAGES,
            cases={case_id(MULTI_ROW): broken},
        )
        with pytest.raises(ValueError, match="Admission failed"):
            validate_receipt(bad_rec, [MULTI_ROW], (COMMIT, False), IMAGES)

    with_traffic = {**MULTI_ROW, "traffic": {"pattern": "incast"}}
    missing_traffic = AdmissionReceipt(
        version=1,
        git_commit=COMMIT,
        git_dirty=False,
        images=IMAGES,
        cases={case_id(with_traffic): _multifault_verdict(MULTI_ROW)},
    )
    with pytest.raises(ValueError, match="Admission failed"):
        validate_receipt(missing_traffic, [with_traffic], (COMMIT, False), IMAGES)


def test_declared_probe_and_neighbor_rows_for_multifault():
    expected_probe = "+".join(
        live.declared_probe(name) for name in MULTI_ROW["failures"]
    )
    assert "undeclared" not in expected_probe
    assert live.declared_probe(MULTI_ROW["failure"]) == expected_probe
    assert live.declared_probe("link_down+unknown_fake_fault") == "undeclared"
    targets, skipped = live.neighbor_rows(MULTI_ROW)
    assert targets == []
    assert "multi_fault" in skipped


def test_multi_sham_oracle_requires_all_members_ruled_out(monkeypatch):
    planned = dict(MULTI_ROW["inject"])

    def oracle_reply(confirmed_by_fault, excerpt="ok"):
        return (
            None,
            {
                "faults": [
                    {
                        "fault_type": name,
                        "confirmed": confirmed,
                        "steps": [
                            {
                                "evidence": True,
                                "attempts": 1,
                                "passed": confirmed,
                                "excerpt": excerpt,
                            }
                        ],
                    }
                    for name, confirmed in confirmed_by_fault.items()
                ]
            },
        )

    monkeypatch.setattr(
        oracle_checks,
        "_run_oracle",
        lambda sid, planned: oracle_reply(
            {"wireguard_peer_key_misconfiguration": False, "link_down": False}
        ),
    )
    assert live._multi_sham_oracle_stage("sid", planned).status == "pass"

    monkeypatch.setattr(
        oracle_checks,
        "_run_oracle",
        lambda sid, planned: oracle_reply(
            {"wireguard_peer_key_misconfiguration": True, "link_down": False}
        ),
    )
    assert live._multi_sham_oracle_stage("sid", planned).status == "fail"

    monkeypatch.setattr(
        oracle_checks,
        "_run_oracle",
        lambda sid, planned: oracle_reply({"link_down": False}),
    )
    assert live._multi_sham_oracle_stage("sid", planned).status == "no_evidence"

    monkeypatch.setattr(
        oracle_checks,
        "_run_oracle",
        lambda sid, planned: oracle_reply(
            {"wireguard_peer_key_misconfiguration": False, "link_down": False},
            excerpt="[TIMEOUT]",
        ),
    )
    assert live._multi_sham_oracle_stage("sid", planned).status == "no_evidence"


def test_composite_symptom_stage_handles_masking_and_fails_when_none_fire():
    pairs = [("bgp_acl_block", object()), ("bgp_asn_misconfig", object())]

    masking = live._composite_symptom_stage(
        "symptom",
        pairs,
        lambda name, _: (
            (True, {"verified": True, "probe": "bgp"})
            if name == "bgp_acl_block"
            else (False, {"verified": False, "probe": "bgp"})
        ),
    )
    assert masking.status == "pass"
    assert masking.evidence["observed_failures"] == ["bgp_acl_block"]
    assert masking.evidence["unobserved_failures"] == ["bgp_asn_misconfig"]

    silent = live._composite_symptom_stage(
        "symptom",
        pairs,
        lambda name, _: (False, {"verified": False, "probe": "bgp"}),
    )
    assert silent.status == "fail"
    assert silent.evidence["observed_failures"] == []
    assert silent.evidence["unobserved_failures"] == [
        "bgp_acl_block",
        "bgp_asn_misconfig",
    ]


class _FakeScan:
    def __init__(
        self, fault: str, *, flagged: int = 0, unreadable: list[str] | None = None
    ):
        self.pattern = f"generic|{fault}"
        self.before_captured = False
        self.flagged = flagged
        self.unreadable = unreadable or []

    def capture_before(self) -> None:
        self.before_captured = True

    def capture_after_and_diff(self) -> dict:
        return {
            "pattern": self.pattern,
            "nodes_scanned": 3,
            "unreadable_nodes": self.unreadable,
            "flagged_count": self.flagged,
            "flagged": [{"node": "r1", "path": "/tmp/leak", "why": ["token"]}]
            if self.flagged
            else [],
        }


def _wire_mocked_live_session(
    monkeypatch,
    tmp_path: Path,
    *,
    multi: bool = True,
    sham_confirmed: bool = False,
    oracle_faults: dict[str, bool] | None = None,
    symptom_results: dict[str, bool] | None = None,
    recheck_present: bool = True,
    leak_flagged: int = 0,
):
    from nika.execution import fault_inject as inject_mod
    from nika.net_env import net_env_pool
    from nika.utils import session as session_mod
    from scripts.release_admission import agent_view, leak_scan
    from scripts.release_admission.provenance import AdmissionProvenance

    row = MULTI_ROW if multi else _single_with_gt()
    failures = row["failures"] if multi else [row["failure"]]
    if oracle_faults is None:
        oracle_faults = dict.fromkeys(failures, True)
    if symptom_results is None:
        symptom_results = (
            {failures[0]: False, failures[1]: True} if multi else {failures[0]: True}
        )

    fake_runtime = SimpleNamespace(backend="kathara", lab_name="fake-lab")
    fake_env = SimpleNamespace(
        backend="kathara",
        device_profile="frr",
        topo_size="s",
        get_runtime=lambda: fake_runtime,
        get_validation_contract=lambda: None,
    )
    fake_session = SimpleNamespace(
        session_id="sid-test",
        session_dir=str(tmp_path),
        scenario_name=row["scenario"],
        scenario_params={"topo_size": "s"},
        benchmark_version=None,
    )

    class _FakeSession:
        def load_running_session(self, session_id=None):
            return fake_session

    if multi:
        sub_faults = [
            SimpleNamespace(
                root_cause_name=name, net_env=fake_env, runtime=fake_runtime
            )
            for name in failures
        ]
        failure_obj: object = MultiFault.__new__(MultiFault)
        failure_obj.sub_faults = sub_faults  # type: ignore[attr-defined]
        failure_obj.failure_names = list(failures)  # type: ignore[attr-defined]
        failure_obj.net_env = fake_env  # type: ignore[attr-defined]
        failure_obj.runtime = fake_runtime  # type: ignore[attr-defined]
        failure_obj.root_cause_name = list(failures)  # type: ignore[attr-defined]
        parsed_obj: object = MultiFaultParams(sub_params=dict.fromkeys(failures, None))
        failure_obj.recheck_artifact = lambda params=None: {  # type: ignore[attr-defined]
            "present": recheck_present,
            "fault": ",".join(failures),
            "scope": "artifact",
            "evidence": {
                "sub_results": [
                    {"present": recheck_present, "fault": name} for name in failures
                ]
            },
            "error": None if recheck_present else "sub-fault artifact missing",
        }
    else:
        failure_obj = SimpleNamespace(
            root_cause_name=failures[0],
            net_env=fake_env,
            runtime=fake_runtime,
            recheck_artifact=lambda params=None: {
                "present": recheck_present,
                "fault": failures[0],
                "evidence": {},
                "error": None if recheck_present else "artifact missing",
            },
        )
        parsed_obj = SimpleNamespace(host_name="client_1_1", intf_name="eth0")

    calls: dict = {"inject": [], "scans": []}
    injected = {"done": False}

    def fake_inject(
        session,
        failure_names,
        prepared,
        *,
        param_overrides=None,
        expected_root_causes=None,
    ):
        calls["inject"].append(
            {
                "failure_names": list(failure_names),
                "param_overrides": param_overrides,
                "expected_root_causes": expected_root_causes,
            }
        )
        if expected_root_causes is not None:
            gt = (
                combine_ground_truth(
                    ground_truth_for_case(
                        failure=member,
                        params=row["inject"][member],
                        scenario=row["scenario"],
                        topo_size=row["topo_size"],
                    )
                    for member in failure_names
                )
                if multi
                else ground_truth_for_case(
                    failure=failure_names[0],
                    params=row["inject"],
                    scenario=row["scenario"],
                    topo_size=row["topo_size"],
                )
            )
            assert_root_causes_match(gt, expected_root_causes)
        injected["done"] = True
        return {"verified": True, "details": {"failures": list(failure_names)}}

    def fake_scan(net_env, fault):
        scan = _FakeScan(fault, flagged=leak_flagged)
        calls["scans"].append(scan)
        return scan

    def fake_oracle(session_id, planned=None):
        if planned is not None:
            return (
                tmp_path / "oracle.json",
                {
                    "solved": sham_confirmed,
                    "faults": [
                        {
                            "fault_type": name,
                            "confirmed": sham_confirmed,
                            "steps": [
                                {
                                    "evidence": True,
                                    "attempts": 1,
                                    "passed": sham_confirmed,
                                    "excerpt": "observed",
                                }
                            ],
                        }
                        for name in planned
                    ],
                },
            )
        return (
            tmp_path / "oracle.json",
            {
                "solved": all(oracle_faults.values()),
                "faults": [
                    {
                        "fault_type": name,
                        "confirmed": confirmed,
                        "steps": [
                            {
                                "evidence": True,
                                "attempts": 1,
                                "passed": confirmed,
                                "excerpt": "observed",
                            }
                        ],
                    }
                    for name, confirmed in oracle_faults.items()
                ],
            },
        )

    def fake_symptom(runtime, failure, params, **kwargs):
        if not injected["done"]:
            return False, {"failure": failure, "healthy": True}
        fired = bool(symptom_results.get(failure, False))
        return fired, {"failure": failure, "verified": fired}

    monkeypatch.setattr(session_mod, "Session", _FakeSession)
    monkeypatch.setattr(net_env_pool, "get_net_env_instance", lambda *a, **k: fake_env)
    monkeypatch.setattr(
        live,
        "capture_provenance",
        lambda sid, rt: AdmissionProvenance(
            git_commit=COMMIT,
            git_dirty=False,
            started_at="start",
            completed_at="end",
            session_id=sid,
        ),
    )
    monkeypatch.setattr(
        live,
        "_lab_stage",
        lambda name, env: StageResult(stage=name, status="pass"),
    )
    monkeypatch.setattr(
        live,
        "_member_baseline",
        lambda runtime, scenario, topo_size, fault, failure, parsed: (
            StageResult(stage="baseline_path", status="pass"),
            SimpleNamespace(as_dict=lambda: {"ping_ok": True}),
        ),
    )
    monkeypatch.setattr(live, "evaluate_symptom", fake_symptom)
    monkeypatch.setattr(oracle_checks, "_run_oracle", fake_oracle)
    monkeypatch.setattr(
        live,
        "_note_sibling_control",
        lambda runtime, scenario, parsed, size, payload, failure: {
            **payload,
            "control_ok": True,
        },
    )
    monkeypatch.setattr(agent_view, "lab_k8s_fence", lambda _env: None)
    monkeypatch.setattr(
        agent_view,
        "run_agent_view",
        lambda *a, **k: {"checks": {"ping4": 2}, "violated_count": 0},
    )
    monkeypatch.setattr(leak_scan, "leak_scan_for", fake_scan)
    monkeypatch.setattr(
        inject_mod,
        "prepare_failure",
        lambda session, names, overrides: SimpleNamespace(
            failure=failure_obj, params=parsed_obj
        ),
    )
    monkeypatch.setattr(inject_mod, "inject_prepared_failure", fake_inject)
    monkeypatch.setattr(live, "PERSISTENCE_WAIT_SEC", 0.0)
    monkeypatch.setattr(live, "FINAL_WAIT_SEC", 0.0)
    monkeypatch.setattr(live.time, "sleep", lambda _: None)
    return calls


def test_live_multifault_check_case_passes_with_masking_symptom_and_full_oracle(
    monkeypatch, tmp_path
):
    calls = _wire_mocked_live_session(monkeypatch, tmp_path, multi=True)

    @contextmanager
    def deploy(row):
        yield "sid-test"

    monkeypatch.setattr(live, "deployed", deploy)

    result = live.check_case(MULTI_ROW)
    by_stage = {stage.stage: stage for stage in result.stages}

    assert result.admission() == "pass", result.model_dump()
    assert by_stage["baseline_lab"].status == "pass"
    assert by_stage["baseline_agent_view"].status == "pass"
    assert by_stage["sham_oracle"].status == "pass"
    assert by_stage["inject_artifact"].status == "pass"
    assert by_stage["leak_scan"].status == "pass"
    assert by_stage["deployed_effect"].status == "not_applicable"
    assert by_stage["symptom"].status == "pass"
    assert by_stage["symptom"].evidence["observed_failures"] == ["link_down"]
    assert by_stage["symptom"].evidence["unobserved_failures"] == [
        "wireguard_peer_key_misconfiguration"
    ]
    assert by_stage["oracle"].status == "pass"
    assert by_stage["neighbor_oracle"].status == "not_applicable"
    assert by_stage["neighbor_oracle"].reason == "no_confusable_on_scenario"
    assert by_stage["persistence_artifact"].status == "pass"
    assert by_stage["final_artifact"].status == "pass"

    assert calls["inject"] == [
        {
            "failure_names": ["wireguard_peer_key_misconfiguration", "link_down"],
            "param_overrides": MULTI_ROW["inject"],
            "expected_root_causes": MULTI_ROW["root_causes"],
        }
    ]
    pattern = calls["scans"][0].pattern
    assert "wireguard[-_]peer" in pattern
    assert "link[-_]down" in pattern


def test_live_multifault_fails_when_sham_oracle_false_passes(monkeypatch, tmp_path):
    _wire_mocked_live_session(monkeypatch, tmp_path, multi=True, sham_confirmed=True)
    result = live.check_open_session("sid-test", MULTI_ROW)
    by_stage = {stage.stage: stage for stage in result.stages}
    assert by_stage["sham_oracle"].status == "fail"
    assert result.admission() == "fail"


def test_live_multifault_fails_when_oracle_misses_one_member(monkeypatch, tmp_path):
    _wire_mocked_live_session(
        monkeypatch,
        tmp_path,
        multi=True,
        oracle_faults={"wireguard_peer_key_misconfiguration": True, "link_down": False},
    )
    result = live.check_open_session("sid-test", MULTI_ROW)
    by_stage = {stage.stage: stage for stage in result.stages}
    assert by_stage["oracle"].status == "fail"
    assert result.admission() == "fail"


def test_live_multifault_fails_when_no_member_symptom_fires(monkeypatch, tmp_path):
    _wire_mocked_live_session(
        monkeypatch,
        tmp_path,
        multi=True,
        symptom_results={
            "wireguard_peer_key_misconfiguration": False,
            "link_down": False,
        },
    )
    result = live.check_open_session("sid-test", MULTI_ROW)
    by_stage = {stage.stage: stage for stage in result.stages}
    assert by_stage["symptom"].status == "fail"
    assert result.admission() == "fail"


def test_live_multifault_fails_when_persistence_artifact_absent(monkeypatch, tmp_path):
    _wire_mocked_live_session(monkeypatch, tmp_path, multi=True, recheck_present=False)
    result = live.check_open_session("sid-test", MULTI_ROW)
    by_stage = {stage.stage: stage for stage in result.stages}
    assert by_stage["persistence_artifact"].status == "fail"
    assert result.admission() == "fail"


@pytest.mark.parametrize("multi", [False, True])
def test_live_rejects_stale_root_causes_at_injection(monkeypatch, tmp_path, multi):
    _wire_mocked_live_session(monkeypatch, tmp_path, multi=multi)
    base = MULTI_ROW if multi else _single_with_gt()
    stale = {**base, "root_causes": _stale_root_causes()}

    result = live.check_open_session("sid-test", stale)
    by_stage = {stage.stage: stage for stage in result.stages}
    assert by_stage["inject_artifact"].status == "fail"
    assert "does not match" in (by_stage["inject_artifact"].reason or "")
    assert result.admission() == "fail"


def test_live_rejects_empty_root_causes_on_fault_row(monkeypatch, tmp_path):
    _wire_mocked_live_session(monkeypatch, tmp_path, multi=False)
    empty = {**SINGLE_ROW, "root_causes": []}

    result = live.check_open_session("sid-test", empty)
    by_stage = {stage.stage: stage for stage in result.stages}
    assert by_stage["inject_artifact"].status == "fail"
    assert "empty root_causes" in (by_stage["inject_artifact"].reason or "")
    assert result.admission() == "fail"
