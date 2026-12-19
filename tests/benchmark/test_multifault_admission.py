"""Unit and contract tests for multi-fault admission and ground-truth enforcement."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from nika.problems.multi import MultiFaultParams, MultiFaultProblem
from nika.problems.rca.materialize import (
    assert_root_causes_match,
    ground_truth_for_case,
    ground_truth_for_multi_case,
)
from nika.problems.rca.models import canonical_root_causes
from nika.workflows.benchmark import release
from nika.workflows.benchmark.admission_receipt import (
    AdmissionReceipt,
    CaseVerdict,
    case_id,
    required_stages,
    validate_receipt,
)
from nika.workflows.benchmark.resume import benchmark_row_fingerprint
from scripts.release_admission import live, matrix, static_gate
from scripts.release_admission.environment import (
    StageResult,
    identity_from_row,
)

pytestmark = pytest.mark.contract

COMMIT = "a" * 40
IMAGES = {"nika/router:test": "sha256:" + "1" * 64}

SINGLE_ROW = {
    "scenario": "dc_clos",
    "topo_size": "s",
    "problem": "link_down",
    "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
}

MULTI_ROW = {
    "scenario": "enterprise_branch",
    "topo_size": "s",
    "problem": "wireguard_peer_key_misconfiguration+link_down",
    "problems": ["wireguard_peer_key_misconfiguration", "link_down"],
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
        problem=SINGLE_ROW["problem"],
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


# ---------------------------------------------------------------------------
# 1. Matrix / plan / identity / digest invariance
# ---------------------------------------------------------------------------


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
    plan = matrix.admission_plan(cases_file=[cases_file])
    assert len(plan) == 1
    assert plan[0]["root_causes"] == with_gt["root_causes"]
    assert case_id(plan[0]) == case_id(with_gt)


def test_admission_plan_accepts_multifault_and_rejects_scheduled(tmp_path):
    cases_file = tmp_path / "multi.yaml"
    cases_file.write_text(yaml.safe_dump({"cases": [MULTI_ROW]}), encoding="utf-8")

    plan = matrix.admission_plan(cases_file=[cases_file])
    assert len(plan) == 1
    concrete = plan[0]
    assert concrete["problem"] == MULTI_ROW["problem"]
    assert concrete["problems"] == MULTI_ROW["problems"]
    assert concrete["inject"] == MULTI_ROW["inject"]
    assert concrete["root_causes"] == MULTI_ROW["root_causes"]
    assert case_id(concrete) == case_id(MULTI_ROW)

    identity = identity_from_row(concrete)
    assert identity.fault == MULTI_ROW["problem"]
    assert identity.key() == benchmark_row_fingerprint(concrete)

    path = matrix.result_path(concrete, repeat=0)
    assert path.name.startswith(
        "enterprise_branch__wireguard_peer_key_misconfiguration+link_down__"
    )
    assert matrix.result_path(concrete, repeat=0) == path

    # Scheduled rows remain rejected by live admission.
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
                                    "problem": "link_down",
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


# ---------------------------------------------------------------------------
# 2. Static gate: root_causes enforcement + multi-fault contract checks
# ---------------------------------------------------------------------------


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

    # Valid multi-fault row passes static gate.
    ok_report = static_gate.run_static([MULTI_ROW], tmp_path / "multi-ok")
    ok_case = ok_report["cases"][case_id(MULTI_ROW)]
    assert "fail" not in ok_case["stages"].values()

    # Stale composite root_causes fails static gate.
    stale_multi = {**MULTI_ROW, "root_causes": [MULTI_ROW["root_causes"][0]]}
    stale_report = static_gate.run_static([stale_multi], tmp_path / "multi-stale")
    stale_case = stale_report["cases"][case_id(stale_multi)]
    assert stale_case["stages"]["static_healthy"] == "fail"
    assert "does not match" in stale_case["reasons"]["static_healthy"]

    # Invalid member inject fails static gate via validate_benchmark_case.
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
        "problem": "healthy",
        "inject": {},
        "root_causes": _stale_root_causes(),
    }
    monkeypatch.setattr(static_gate, "stores_configs", lambda _: False)
    monkeypatch.setattr(static_gate, "design_spec", lambda *_: None)
    monkeypatch.setattr(static_gate, "committed_checks", lambda *_: ({}, False, False))

    report = static_gate.run_static([bad_healthy], tmp_path / "healthy-bad")
    assert report["cases"][case_id(bad_healthy)]["stages"]["static_healthy"] == "fail"


# ---------------------------------------------------------------------------
# 3. Release split validation & freeze: offline root_causes verification
# ---------------------------------------------------------------------------


def _patch_split_boilerplate(monkeypatch):
    monkeypatch.setattr(release, "verify_dev_test_isolation", lambda **kwargs: None)
    monkeypatch.setattr(
        release,
        "_split_coverage",
        lambda rows: (
            release.REQUIRED_SPLIT_FAMILIES,
            release.REQUIRED_SPLIT_SCALES,
            release.REQUIRED_SPLIT_BACKENDS,
        ),
    )


def test_release_split_validation_accepts_matching_single_and_multifault_gt(
    monkeypatch,
):
    _patch_split_boilerplate(monkeypatch)
    single = _single_with_gt()
    healthy = {"scenario": "dc_clos", "topo_size": "s", "problem": "healthy"}
    dev = [single, MULTI_ROW, healthy]
    test = [single] * 8 + [MULTI_ROW, healthy]
    expected = {"link_down", "wireguard_peer_key_misconfiguration"}

    release._validate_release_splits(dev, test, expected_failures=expected)


def test_release_split_validation_rejects_stale_single_fault_root_causes(monkeypatch):
    _patch_split_boilerplate(monkeypatch)
    valid = _single_with_gt()
    stale = {**valid, "root_causes": _stale_root_causes()}
    healthy = {"scenario": "dc_clos", "topo_size": "s", "problem": "healthy"}

    with pytest.raises(release.ReleaseError, match="does not match"):
        release._validate_release_splits(
            [stale, healthy],
            [valid] * 9 + [healthy],
            expected_failures={"link_down"},
        )


def test_release_split_validation_rejects_stale_multifault_root_causes(monkeypatch):
    _patch_split_boilerplate(monkeypatch)
    stale_multi = {**MULTI_ROW, "root_causes": [MULTI_ROW["root_causes"][0]]}
    healthy = {"scenario": "dc_clos", "topo_size": "s", "problem": "healthy"}
    expected = {"link_down", "wireguard_peer_key_misconfiguration"}

    with pytest.raises(release.ReleaseError, match="does not match"):
        release._validate_release_splits(
            [MULTI_ROW, healthy],
            [MULTI_ROW] * 8 + [stale_multi, healthy],
            expected_failures=expected,
        )


def test_freeze_split_release_rejects_stale_root_causes_before_writing(
    tmp_path, monkeypatch
):
    _patch_split_boilerplate(monkeypatch)
    valid = _single_with_gt()
    stale = {**valid, "root_causes": _stale_root_causes()}
    healthy = {"scenario": "dc_clos", "topo_size": "s", "problem": "healthy"}

    source = tmp_path / "candidate"
    source.mkdir()
    (source / "dev.yaml").write_text(
        yaml.safe_dump({"cases": [stale, healthy]}), encoding="utf-8"
    )
    (source / "test.yaml").write_text(
        yaml.safe_dump({"cases": [valid] * 9 + [healthy]}), encoding="utf-8"
    )
    monkeypatch.setattr(release, "_benchmark_failures", lambda: {"link_down"})

    dest = tmp_path / "frozen"
    with pytest.raises(release.ReleaseError, match="does not match"):
        release.freeze_split_release(
            version="candidate", source_dir=source, out_dir=dest
        )
    assert not dest.exists()


def _gt_row(scenario: str, topo_size: str, problem: str, inject: dict) -> dict:
    gt = ground_truth_for_case(
        problem=problem,
        params=inject,
        scenario=scenario,
        topo_size=topo_size,
    )
    return {
        "scenario": scenario,
        "topo_size": topo_size,
        "problem": problem,
        "inject": inject,
        "root_causes": canonical_root_causes(gt.root_causes),
    }


def _revision_fixture_splits() -> tuple[list[dict], list[dict]]:
    dev = [
        _gt_row(
            "dc_clos",
            "s",
            "link_down",
            {"host_name": "client_1_1", "intf_name": "eth0"},
        ),
        _gt_row("dc_clos", "m", "dns_service_down", {"host_name": "web_1"}),
        {"scenario": "dc_clos", "topo_size": "s", "problem": "healthy"},
    ]
    test = [
        _gt_row(
            "dc_clos",
            "m",
            "link_down",
            {"host_name": host, "intf_name": "eth0"},
        )
        for host in ("client_1_1", "client_1_2", "client_1_3", "client_2_1")
    ] + [
        _gt_row("dc_clos", "s", "dns_service_down", {"host_name": "web_1"}),
        {"scenario": "dc_clos", "topo_size": "m", "problem": "healthy"},
    ]
    return dev, test


def _write_fake_base_release(
    releases_root: Path, version: str, dev: list[dict], test: list[dict]
) -> Path:
    base_dir = releases_root / version
    base_dir.mkdir(parents=True)
    (base_dir / "dev.yaml").write_text(
        yaml.safe_dump({"seed": 42, "cases": dev}, sort_keys=False), encoding="utf-8"
    )
    (base_dir / "test.yaml").write_text(
        yaml.safe_dump({"seed": 42, "cases": test}, sort_keys=False), encoding="utf-8"
    )
    release.write_release_manifest(
        base_dir,
        version=version,
        splits={
            "dev": {"cases_file": "dev.yaml", "case_count": len(dev)},
            "test": {"cases_file": "test.yaml", "case_count": len(test)},
        },
        defaults=dict(release.DEFAULTS_V1),
        scoring=dict(release.SCORING),
        tools=release._tools_for_cases(dev + test, version=version),
        resources={},
        images={"required": []},
    )
    return base_dir


def test_freeze_split_release_valid_revision_of(tmp_path, monkeypatch):
    import docker

    dev, test = _revision_fixture_splits()
    releases_root = tmp_path / "releases"
    _write_fake_base_release(releases_root, "0.2.0", dev, test)
    monkeypatch.setattr(release, "RELEASES_DIR", releases_root)
    monkeypatch.setattr(
        release,
        "_split_coverage",
        lambda rows: (
            release.REQUIRED_SPLIT_FAMILIES,
            release.REQUIRED_SPLIT_SCALES,
            release.REQUIRED_SPLIT_BACKENDS,
        ),
    )
    # Current registry has an extra failure not in 0.2.0; a revision matches 0.2.0.
    monkeypatch.setattr(
        release,
        "_benchmark_failures",
        lambda: {"link_down", "dns_service_down", "arp_acl_block"},
    )
    monkeypatch.setattr(release, "read_git_commit", lambda: (COMMIT, False))
    monkeypatch.setattr(release, "collect_images_for_cases", lambda cases: [])
    monkeypatch.setattr(release, "preflight_release", lambda *a, **k: None)
    monkeypatch.setattr(
        AdmissionReceipt, "model_validate_json", classmethod(lambda cls, raw: None)
    )
    monkeypatch.setattr(
        "nika.workflows.benchmark.admission_receipt.validate_receipt",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(docker, "from_env", lambda: SimpleNamespace(close=lambda: None))

    source = tmp_path / "candidate"
    source.mkdir()
    (source / "dev.yaml").write_text(
        yaml.safe_dump(
            {"seed": 42, "revision_of": "0.2.0", "cases": dev}, sort_keys=False
        ),
        encoding="utf-8",
    )
    (source / "test.yaml").write_text(
        yaml.safe_dump(
            {"seed": 42, "revision_of": "0.2.0", "cases": test}, sort_keys=False
        ),
        encoding="utf-8",
    )
    (source / "admission.json").write_text("{}", encoding="utf-8")

    dest = tmp_path / "frozen"
    frozen = release.freeze_split_release(
        version="0.3.0", source_dir=source, out_dir=dest
    )
    assert frozen.version == "0.3.0"
    assert frozen.manifest["revision_of"] == "0.2.0"
    assert len(frozen.cases) == len(dev)


@pytest.mark.parametrize(
    ("dev_rev", "test_rev"),
    [
        ("0.2.0", None),
        (None, "0.2.0"),
        ("0.2.0", "0.1.0"),
    ],
)
def test_freeze_split_release_rejects_mismatched_revision_of(
    tmp_path, monkeypatch, dev_rev, test_rev
):
    dev, test = _revision_fixture_splits()
    releases_root = tmp_path / "releases"
    _write_fake_base_release(releases_root, "0.2.0", dev, test)
    monkeypatch.setattr(release, "RELEASES_DIR", releases_root)

    source = tmp_path / "candidate"
    source.mkdir()
    dev_doc: dict = {"seed": 42, "cases": dev}
    test_doc: dict = {"seed": 42, "cases": test}
    if dev_rev is not None:
        dev_doc["revision_of"] = dev_rev
    if test_rev is not None:
        test_doc["revision_of"] = test_rev
    (source / "dev.yaml").write_text(yaml.safe_dump(dev_doc), encoding="utf-8")
    (source / "test.yaml").write_text(yaml.safe_dump(test_doc), encoding="utf-8")

    dest = tmp_path / "frozen"
    with pytest.raises(release.ReleaseError, match="disagree on revision_of"):
        release.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()


def test_freeze_split_release_rejects_unknown_revision_of_base(tmp_path, monkeypatch):
    dev, test = _revision_fixture_splits()
    releases_root = tmp_path / "releases"
    _write_fake_base_release(releases_root, "0.2.0", dev, test)
    monkeypatch.setattr(release, "RELEASES_DIR", releases_root)

    source = tmp_path / "candidate"
    source.mkdir()
    for name, rows in (("dev.yaml", dev), ("test.yaml", test)):
        (source / name).write_text(
            yaml.safe_dump({"seed": 42, "revision_of": "9.9.9", "cases": rows}),
            encoding="utf-8",
        )

    dest = tmp_path / "frozen"
    with pytest.raises(release.ReleaseError, match="Unknown revision_of base release"):
        release.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()


def test_freeze_split_release_revision_rejects_missing_base_failure(
    tmp_path, monkeypatch
):
    dev, test = _revision_fixture_splits()
    releases_root = tmp_path / "releases"
    _write_fake_base_release(releases_root, "0.2.0", dev, test)
    monkeypatch.setattr(release, "RELEASES_DIR", releases_root)
    monkeypatch.setattr(
        release,
        "_split_coverage",
        lambda rows: (
            release.REQUIRED_SPLIT_FAMILIES,
            release.REQUIRED_SPLIT_SCALES,
            release.REQUIRED_SPLIT_BACKENDS,
        ),
    )

    # Drop dns_service_down from both splits so the revision misses a 0.2.0 failure.
    dev_missing = [r for r in dev if r["problem"] != "dns_service_down"]
    test_missing = [r for r in test if r["problem"] != "dns_service_down"]
    source = tmp_path / "candidate"
    source.mkdir()
    for name, rows in (("dev.yaml", dev_missing), ("test.yaml", test_missing)):
        (source / name).write_text(
            yaml.safe_dump({"seed": 42, "revision_of": "0.2.0", "cases": rows}),
            encoding="utf-8",
        )

    dest = tmp_path / "frozen"
    with pytest.raises(release.ReleaseError, match="Split failure coverage mismatch"):
        release.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()


def test_freeze_split_release_revision_rejects_stale_root_causes(tmp_path, monkeypatch):
    dev, test = _revision_fixture_splits()
    releases_root = tmp_path / "releases"
    _write_fake_base_release(releases_root, "0.2.0", dev, test)
    monkeypatch.setattr(release, "RELEASES_DIR", releases_root)
    monkeypatch.setattr(
        release,
        "_split_coverage",
        lambda rows: (
            release.REQUIRED_SPLIT_FAMILIES,
            release.REQUIRED_SPLIT_SCALES,
            release.REQUIRED_SPLIT_BACKENDS,
        ),
    )

    stale_dev = [{**dev[0], "root_causes": _stale_root_causes()}, *dev[1:]]
    source = tmp_path / "candidate"
    source.mkdir()
    (source / "dev.yaml").write_text(
        yaml.safe_dump({"seed": 42, "revision_of": "0.2.0", "cases": stale_dev}),
        encoding="utf-8",
    )
    (source / "test.yaml").write_text(
        yaml.safe_dump({"seed": 42, "revision_of": "0.2.0", "cases": test}),
        encoding="utf-8",
    )

    dest = tmp_path / "frozen"
    with pytest.raises(release.ReleaseError, match="does not match"):
        release.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()


def test_freeze_split_release_without_revision_of_keeps_strict_enforcement(
    tmp_path, monkeypatch
):
    dev, test = _revision_fixture_splits()
    monkeypatch.setattr(
        release,
        "_split_coverage",
        lambda rows: (
            release.REQUIRED_SPLIT_FAMILIES,
            release.REQUIRED_SPLIT_SCALES,
            release.REQUIRED_SPLIT_BACKENDS,
        ),
    )
    monkeypatch.setattr(
        release,
        "_benchmark_failures",
        lambda: {"link_down", "dns_service_down", "arp_acl_block"},
    )

    source = tmp_path / "candidate"
    source.mkdir()
    (source / "dev.yaml").write_text(
        yaml.safe_dump({"seed": 42, "cases": dev}), encoding="utf-8"
    )
    (source / "test.yaml").write_text(
        yaml.safe_dump({"seed": 42, "cases": test}), encoding="utf-8"
    )

    # Without revision_of, shared networks across Dev/Test are still rejected.
    dest = tmp_path / "frozen"
    with pytest.raises(release.ReleaseError, match="network isolation"):
        release.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()

    # Even if network isolation passes, full _benchmark_failures() coverage is enforced.
    monkeypatch.setattr(release, "verify_dev_test_isolation", lambda **kwargs: None)
    with pytest.raises(release.ReleaseError, match="Split failure coverage mismatch"):
        release.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()


def test_release_failures_maps_legacy_aliases_for_revision():
    base_failures = release._release_failures("0.2.0", target_release="0.3.0")
    assert len(base_failures) == 74
    assert "routing_service_down" in base_failures
    assert "frr_service_down" not in base_failures


# ---------------------------------------------------------------------------
# 4. Admission receipt: multi-fault required_stages & validate_receipt
# ---------------------------------------------------------------------------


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


def _multifault_verdict(row: dict, *, extra_stages: dict | None = None) -> CaseVerdict:
    stages = dict.fromkeys(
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

    # Minimal required multi-fault stage set also validates cleanly.
    minimal = AdmissionReceipt(
        version=1,
        git_commit=COMMIT,
        git_dirty=False,
        images=IMAGES,
        cases={case_id(MULTI_ROW): _multifault_verdict(MULTI_ROW)},
    )
    validate_receipt(minimal, [MULTI_ROW], (COMMIT, False), IMAGES)

    # Missing any required multi-fault stage fails receipt validation.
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

    # Multi-fault row with traffic requires baseline_traffic.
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


# ---------------------------------------------------------------------------
# 5. Live admission: multi-fault stages & expected_root_causes enforcement
# ---------------------------------------------------------------------------


def test_declared_probe_and_neighbor_rows_for_multifault():
    expected_probe = "+".join(
        live.declared_probe(name) for name in MULTI_ROW["problems"]
    )
    assert "undeclared" not in expected_probe
    assert live.declared_probe(MULTI_ROW["problem"]) == expected_probe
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

    # Both members cleanly ruled out -> pass.
    monkeypatch.setattr(
        live,
        "_run_oracle",
        lambda sid, planned: oracle_reply(
            {"wireguard_peer_key_misconfiguration": False, "link_down": False}
        ),
    )
    assert live._multi_sham_oracle_stage("sid", planned).status == "pass"

    # One member false-confirms on healthy lab -> fail!
    monkeypatch.setattr(
        live,
        "_run_oracle",
        lambda sid, planned: oracle_reply(
            {"wireguard_peer_key_misconfiguration": True, "link_down": False}
        ),
    )
    assert live._multi_sham_oracle_stage("sid", planned).status == "fail"

    # Missing a member from Oracle report -> no_evidence!
    monkeypatch.setattr(
        live,
        "_run_oracle",
        lambda sid, planned: oracle_reply({"link_down": False}),
    )
    assert live._multi_sham_oracle_stage("sid", planned).status == "no_evidence"

    # Tool timeout on one member -> no_evidence!
    monkeypatch.setattr(
        live,
        "_run_oracle",
        lambda sid, planned: oracle_reply(
            {"wireguard_peer_key_misconfiguration": False, "link_down": False},
            excerpt="[TIMEOUT]",
        ),
    )
    assert live._multi_sham_oracle_stage("sid", planned).status == "no_evidence"


def test_composite_symptom_stage_handles_masking_and_fails_when_none_fire():
    pairs = [("bgp_acl_block", object()), ("bgp_asn_misconfig", object())]

    # Masking combo: 1 of 2 fires -> pass with transparent per-member evidence.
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
    assert masking.evidence["observed_problems"] == ["bgp_acl_block"]
    assert masking.evidence["unobserved_problems"] == ["bgp_asn_misconfig"]

    # Neither member fires -> fail!
    silent = live._composite_symptom_stage(
        "symptom",
        pairs,
        lambda name, _: (False, {"verified": False, "probe": "bgp"}),
    )
    assert silent.status == "fail"
    assert silent.evidence["observed_problems"] == []
    assert silent.evidence["unobserved_problems"] == [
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
    from nika.net_env import net_env_pool
    from nika.utils import session as session_mod
    from nika.workflows.failure import inject as inject_mod
    from scripts.release_admission import agent_view
    from scripts.release_admission.provenance import AdmissionProvenance

    row = MULTI_ROW if multi else _single_with_gt()
    problems = row["problems"] if multi else [row["problem"]]
    if oracle_faults is None:
        oracle_faults = dict.fromkeys(problems, True)
    if symptom_results is None:
        # Default multi-fault masking check: first member masked, second fires.
        symptom_results = (
            {problems[0]: False, problems[1]: True} if multi else {problems[0]: True}
        )

    fake_runtime = SimpleNamespace(backend="kathara", lab_name="fake-lab")
    fake_env = SimpleNamespace(
        backend="kathara",
        device_profile="frr",
        topo_size="s",
        _build_runtime=lambda: fake_runtime,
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
            for name in problems
        ]
        problem_obj = MultiFaultProblem.__new__(MultiFaultProblem)
        problem_obj.sub_faults = sub_faults
        problem_obj.problem_names = list(problems)
        problem_obj.net_env = fake_env
        problem_obj.runtime = fake_runtime
        problem_obj.root_cause_name = list(problems)
        parsed_obj = MultiFaultParams(sub_params=dict.fromkeys(problems, None))
        problem_obj.recheck_artifact = lambda params=None: {
            "present": recheck_present,
            "fault": ",".join(problems),
            "scope": "artifact",
            "evidence": {
                "sub_results": [
                    {"present": recheck_present, "fault": name} for name in problems
                ]
            },
            "error": None if recheck_present else "sub-fault artifact missing",
        }
    else:
        problem_obj = SimpleNamespace(
            root_cause_name=problems[0],
            net_env=fake_env,
            runtime=fake_runtime,
            recheck_artifact=lambda params=None: {
                "present": recheck_present,
                "fault": problems[0],
                "evidence": {},
                "error": None if recheck_present else "artifact missing",
            },
        )
        parsed_obj = SimpleNamespace(host_name="client_1_1", intf_name="eth0")

    calls: dict = {"inject": [], "scans": []}
    injected = {"done": False}

    def fake_inject(
        session,
        problem_names,
        prepared,
        *,
        param_overrides=None,
        expected_root_causes=None,
    ):
        calls["inject"].append(
            {
                "problem_names": list(problem_names),
                "param_overrides": param_overrides,
                "expected_root_causes": expected_root_causes,
            }
        )
        if expected_root_causes is not None:
            gt = (
                ground_truth_for_multi_case(
                    problems=list(problem_names),
                    params=row["inject"],
                    scenario=row["scenario"],
                    topo_size=row["topo_size"],
                )
                if multi
                else ground_truth_for_case(
                    problem=problem_names[0],
                    params=row["inject"],
                    scenario=row["scenario"],
                    topo_size=row["topo_size"],
                )
            )
            assert_root_causes_match(gt, expected_root_causes)
        injected["done"] = True
        return {"verified": True, "details": {"problems": list(problem_names)}}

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
        lambda runtime, scenario, topo_size, fault, problem, parsed: (
            StageResult(stage="baseline_path", status="pass"),
            SimpleNamespace(as_dict=lambda: {"ping_ok": True}),
        ),
    )
    monkeypatch.setattr(live, "evaluate_symptom", fake_symptom)
    monkeypatch.setattr(live, "_run_oracle", fake_oracle)
    monkeypatch.setattr(
        live,
        "_note_sibling_control",
        lambda runtime, scenario, parsed, size, payload, problem: {
            **payload,
            "control_ok": True,
        },
    )
    monkeypatch.setattr(
        agent_view,
        "run_agent_view",
        lambda *a, **k: {"checks": {"ping4": 2}, "violated_count": 0},
    )
    monkeypatch.setattr(agent_view, "leak_scan_for", fake_scan)
    monkeypatch.setattr(
        inject_mod,
        "prepare_failure",
        lambda session, names, overrides: SimpleNamespace(
            problem=problem_obj, params=parsed_obj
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
    assert by_stage["symptom"].evidence["observed_problems"] == ["link_down"]
    assert by_stage["symptom"].evidence["unobserved_problems"] == [
        "wireguard_peer_key_misconfiguration"
    ]
    assert by_stage["oracle"].status == "pass"
    assert by_stage["neighbor_oracle"].status == "not_applicable"
    assert by_stage["neighbor_oracle"].reason == "no_confusable_on_scenario"
    assert by_stage["persistence_artifact"].status == "pass"
    assert by_stage["final_artifact"].status == "pass"

    # Verify expected_root_causes and member list were forwarded to inject_prepared_failure.
    assert calls["inject"] == [
        {
            "problem_names": ["wireguard_peer_key_misconfiguration", "link_down"],
            "param_overrides": MULTI_ROW["inject"],
            "expected_root_causes": MULTI_ROW["root_causes"],
        }
    ]
    # Verify LeakScan combined fault tokens from BOTH member faults.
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
