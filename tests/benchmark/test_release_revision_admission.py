"""Unit tests for release revision admission, split contracts, and static/control helpers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from nika.failures.base import Failure
from nika.failures.rca.materialize import ground_truth_for_case
from nika.failures.rca.models import canonical_root_causes
from nika.failures.registry import _register_legacy_aliases, resolve_failure_name
from nika.release import catalog, freeze, splits
from nika.release.admission_receipt import AdmissionReceipt, case_id
from scripts.release_admission import control_path, static_gate

pytestmark = pytest.mark.unit

COMMIT = "a" * 40

SAMPLE_A: dict = {
    "scenario": "campus_lan",
    "failure": "mac_address_conflict",
    "inject": {"host_name": "h1"},
}
SAMPLE_B: dict = {**SAMPLE_A, "failure": "host_ip_conflict"}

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


def _gt_row(scenario: str, topo_size: str, failure: str, inject: dict) -> dict:
    gt = ground_truth_for_case(
        failure=failure,
        params=inject,
        scenario=scenario,
        topo_size=topo_size,
    )
    return {
        "scenario": scenario,
        "topo_size": topo_size,
        "failure": failure,
        "inject": inject,
        "root_causes": canonical_root_causes(gt.root_causes),
    }


def _single_with_gt() -> dict:
    return _gt_row(
        "dc_clos",
        "s",
        "link_down",
        {"host_name": "client_1_1", "intf_name": "eth0"},
    )


def _stale_root_causes() -> list[dict]:
    return [
        {
            "resource": {"kind": "node", "node": "nonexistent_router"},
            "fault_type": "link_down",
        }
    ]


def _patch_split_boilerplate(monkeypatch):
    monkeypatch.setattr(splits, "verify_dev_test_isolation", lambda **kwargs: None)
    monkeypatch.setattr(
        splits,
        "_split_coverage",
        lambda rows: (
            splits.REQUIRED_SPLIT_FAMILIES,
            splits.REQUIRED_SPLIT_SCALES,
            splits.REQUIRED_SPLIT_BACKENDS,
        ),
    )


def test_legacy_alias_resolution_and_collision_validation():
    assert resolve_failure_name("frr_service_down") == "routing_service_down"
    assert resolve_failure_name("link_down") == "link_down"

    class _First(Failure):
        legacy_names = ("old_fault",)

    class _Colliding(Failure):
        legacy_names = ("canon_b",)

    class _Duplicate(Failure):
        legacy_names = ("old_fault",)

    assert _register_legacy_aliases({"canon_a": _First}) == {"old_fault": "canon_a"}
    with pytest.raises(ValueError, match="collides"):
        _register_legacy_aliases({"canon_a": _Colliding, "canon_b": Failure})
    with pytest.raises(ValueError, match="Duplicate legacy failure alias"):
        _register_legacy_aliases({"canon_a": _First, "canon_b": _Duplicate})


def test_release_failures_maps_legacy_aliases_for_revision():
    base_failures = freeze._release_failures("0.2.0")
    assert len(base_failures) == 74
    assert "routing_service_down" in base_failures
    assert "frr_service_down" not in base_failures


def test_release_split_validation_accepts_matching_single_and_multifault_gt(
    monkeypatch,
):
    _patch_split_boilerplate(monkeypatch)
    single = _single_with_gt()
    healthy = {"scenario": "dc_clos", "topo_size": "s", "failure": "healthy"}
    dev = [single, MULTI_ROW, healthy]
    test = [single] * 8 + [MULTI_ROW, healthy]
    expected = {"link_down", "wireguard_peer_key_misconfiguration"}

    splits._validate_release_splits(dev, test, expected_failures=expected)


def test_release_split_validation_rejects_stale_single_fault_root_causes(monkeypatch):
    _patch_split_boilerplate(monkeypatch)
    valid = _single_with_gt()
    stale = {**valid, "root_causes": _stale_root_causes()}
    healthy = {"scenario": "dc_clos", "topo_size": "s", "failure": "healthy"}

    with pytest.raises(catalog.ReleaseError, match="does not match"):
        splits._validate_release_splits(
            [stale, healthy],
            [valid] * 9 + [healthy],
            expected_failures={"link_down"},
        )


def test_release_split_validation_rejects_stale_multifault_root_causes(monkeypatch):
    _patch_split_boilerplate(monkeypatch)
    stale_multi = {**MULTI_ROW, "root_causes": [MULTI_ROW["root_causes"][0]]}
    healthy = {"scenario": "dc_clos", "topo_size": "s", "failure": "healthy"}
    expected = {"link_down", "wireguard_peer_key_misconfiguration"}

    with pytest.raises(catalog.ReleaseError, match="does not match"):
        splits._validate_release_splits(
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
    healthy = {"scenario": "dc_clos", "topo_size": "s", "failure": "healthy"}

    source = tmp_path / "candidate"
    source.mkdir()
    (source / "dev.yaml").write_text(
        yaml.safe_dump({"cases": [stale, healthy]}), encoding="utf-8"
    )
    (source / "test.yaml").write_text(
        yaml.safe_dump({"cases": [valid] * 9 + [healthy]}), encoding="utf-8"
    )
    monkeypatch.setattr(freeze, "_benchmark_failures", lambda: {"link_down"})

    dest = tmp_path / "frozen"
    with pytest.raises(catalog.ReleaseError, match="does not match"):
        freeze.freeze_split_release(
            version="candidate", source_dir=source, out_dir=dest
        )
    assert not dest.exists()


def _revision_fixture_splits() -> tuple[list[dict], list[dict]]:
    dev = [
        _gt_row(
            "dc_clos",
            "s",
            "link_down",
            {"host_name": "client_1_1", "intf_name": "eth0"},
        ),
        _gt_row("dc_clos", "m", "dns_service_down", {"host_name": "web_1"}),
        {"scenario": "dc_clos", "topo_size": "s", "failure": "healthy"},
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
        {"scenario": "dc_clos", "topo_size": "m", "failure": "healthy"},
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
    freeze.write_release_manifest(
        base_dir,
        version=version,
        splits={
            "dev": {"cases_file": "dev.yaml", "case_count": len(dev)},
            "test": {"cases_file": "test.yaml", "case_count": len(test)},
        },
        defaults=dict(catalog.DEFAULTS_V1),
        scoring=dict(catalog.SCORING),
        tools=catalog._tools_for_cases(dev + test),
        resources={},
        images={"required": []},
    )
    return base_dir


def test_freeze_split_release_valid_revision_of(tmp_path, monkeypatch):
    dev, test = _revision_fixture_splits()
    releases_root = tmp_path / "releases"
    _write_fake_base_release(releases_root, "0.2.0", dev, test)
    monkeypatch.setattr(catalog, "RELEASES_DIR", releases_root)
    monkeypatch.setattr(
        splits,
        "_split_coverage",
        lambda rows: (
            splits.REQUIRED_SPLIT_FAMILIES,
            splits.REQUIRED_SPLIT_SCALES,
            splits.REQUIRED_SPLIT_BACKENDS,
        ),
    )
    monkeypatch.setattr(
        freeze,
        "_benchmark_failures",
        lambda: {"link_down", "dns_service_down", "arp_acl_block"},
    )
    monkeypatch.setattr(freeze, "read_git_commit", lambda: (COMMIT, False))
    monkeypatch.setattr(freeze, "collect_images_for_cases", lambda cases: [])
    monkeypatch.setattr(
        AdmissionReceipt, "model_validate_json", classmethod(lambda cls, raw: None)
    )
    monkeypatch.setattr(freeze, "validate_receipt", lambda *a, **k: None)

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

    assert freeze.validate_candidate_splits(source, version="0.3.0") == "0.2.0"

    dest = tmp_path / "frozen"
    frozen = freeze.freeze_split_release(
        version="0.3.0", source_dir=source, out_dir=dest, image_ids={}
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
    monkeypatch.setattr(catalog, "RELEASES_DIR", releases_root)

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
    with pytest.raises(catalog.ReleaseError, match="disagree on revision_of"):
        freeze.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()


def test_freeze_split_release_rejects_unknown_revision_of_base(tmp_path, monkeypatch):
    dev, test = _revision_fixture_splits()
    releases_root = tmp_path / "releases"
    _write_fake_base_release(releases_root, "0.2.0", dev, test)
    monkeypatch.setattr(catalog, "RELEASES_DIR", releases_root)

    source = tmp_path / "candidate"
    source.mkdir()
    for name, rows in (("dev.yaml", dev), ("test.yaml", test)):
        (source / name).write_text(
            yaml.safe_dump({"seed": 42, "revision_of": "9.9.9", "cases": rows}),
            encoding="utf-8",
        )

    dest = tmp_path / "frozen"
    with pytest.raises(catalog.ReleaseError, match="Unknown revision_of base release"):
        freeze.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()


def test_freeze_split_release_revision_rejects_missing_base_failure(
    tmp_path, monkeypatch
):
    dev, test = _revision_fixture_splits()
    releases_root = tmp_path / "releases"
    _write_fake_base_release(releases_root, "0.2.0", dev, test)
    monkeypatch.setattr(catalog, "RELEASES_DIR", releases_root)
    monkeypatch.setattr(
        splits,
        "_split_coverage",
        lambda rows: (
            splits.REQUIRED_SPLIT_FAMILIES,
            splits.REQUIRED_SPLIT_SCALES,
            splits.REQUIRED_SPLIT_BACKENDS,
        ),
    )

    dev_missing = [r for r in dev if r["failure"] != "dns_service_down"]
    test_missing = [r for r in test if r["failure"] != "dns_service_down"]
    source = tmp_path / "candidate"
    source.mkdir()
    for name, rows in (("dev.yaml", dev_missing), ("test.yaml", test_missing)):
        (source / name).write_text(
            yaml.safe_dump({"seed": 42, "revision_of": "0.2.0", "cases": rows}),
            encoding="utf-8",
        )

    dest = tmp_path / "frozen"
    with pytest.raises(catalog.ReleaseError, match="Split failure coverage mismatch"):
        freeze.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()


def test_freeze_split_release_revision_rejects_stale_root_causes(tmp_path, monkeypatch):
    dev, test = _revision_fixture_splits()
    releases_root = tmp_path / "releases"
    _write_fake_base_release(releases_root, "0.2.0", dev, test)
    monkeypatch.setattr(catalog, "RELEASES_DIR", releases_root)
    monkeypatch.setattr(
        splits,
        "_split_coverage",
        lambda rows: (
            splits.REQUIRED_SPLIT_FAMILIES,
            splits.REQUIRED_SPLIT_SCALES,
            splits.REQUIRED_SPLIT_BACKENDS,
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
    with pytest.raises(catalog.ReleaseError, match="does not match"):
        freeze.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()


def test_freeze_split_release_without_revision_of_keeps_strict_enforcement(
    tmp_path, monkeypatch
):
    dev, test = _revision_fixture_splits()
    monkeypatch.setattr(
        splits,
        "_split_coverage",
        lambda rows: (
            splits.REQUIRED_SPLIT_FAMILIES,
            splits.REQUIRED_SPLIT_SCALES,
            splits.REQUIRED_SPLIT_BACKENDS,
        ),
    )
    monkeypatch.setattr(
        freeze,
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

    dest = tmp_path / "frozen"
    with pytest.raises(catalog.ReleaseError, match="network isolation"):
        freeze.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()

    monkeypatch.setattr(splits, "verify_dev_test_isolation", lambda **kwargs: None)
    with pytest.raises(catalog.ReleaseError, match="Split failure coverage mismatch"):
        freeze.freeze_split_release(version="0.3.0", source_dir=source, out_dir=dest)
    assert not dest.exists()


def test_run_static_parallel_jobs_dispatches_disjoint_shards_and_merges(
    tmp_path, monkeypatch
):
    other = {**SAMPLE_A, "topo_size": "l"}
    rows = [SAMPLE_A, SAMPLE_B, other]
    seen_shards = []

    class InlinePool:
        def __init__(self, *, max_workers, mp_context):
            self.max_workers = max_workers

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def map(self, fn, shards, dirs, prechecked_list):
            seen_shards.extend(shards)
            return [
                fn(shard, directory, prechecked)
                for shard, directory, prechecked in zip(
                    shards, dirs, prechecked_list, strict=True
                )
            ]

    monkeypatch.setattr(static_gate, "ProcessPoolExecutor", InlinePool)
    monkeypatch.setattr(static_gate, "read_git_commit", lambda: (COMMIT, False))
    monkeypatch.setattr(static_gate, "stores_configs", lambda _: False)
    monkeypatch.setattr(
        static_gate, "verify_case", lambda row, evidence, *_: {"static_fault": "none"}
    )

    result = static_gate.run_static(rows, tmp_path / "parallel", jobs=2)
    assert len(seen_shards) == 2
    assert set(result["cases"]) == {case_id(row) for row in rows}
    assert all(
        item["stages"]["static_healthy"] == "pass" for item in result["cases"].values()
    )
    assert (tmp_path / "parallel" / "static.json").is_file()


def test_independent_control_ip_rejects_isolated_destination_owner():
    from nika.failures.registry import create_failure

    failure = create_failure(
        ["p4_table_entry_missing"], "p4_dc_gateway", offline=True, topo_size="s"
    )
    params = failure.parse_params({"host_name": "gateway_1"})
    assert params is not None
    addresses = {e.name: e.ip for e in failure.net_env.model.endpoints}  # type: ignore[union-attr]
    runtime = SimpleNamespace(get_host_ip=lambda node, *a, **kw: addresses.get(node))

    assert getattr(params, "peer_host", None) == "client_2"
    assert control_path._independent_control_ip(
        failure, params, runtime, "client_2", addresses["service_1_1"]
    ) == ("client_2", addresses["service_1_1"])

    control = control_path._independent_control_ip(
        failure, params, runtime, "service_2_1", addresses["service_1_1"]
    )
    assert control is not None
    assert control != ("service_2_1", addresses["service_1_1"])
    assert control[0] == "service_2_1"
    assert control[1] == addresses["client_2"]


def test_split_validation_rejects_asymmetric_healthy_fault_telemetry(monkeypatch):
    _patch_split_boilerplate(monkeypatch)
    fault = {**SAMPLE_A, "telemetry": ["pingmesh"]}
    healthy = {**SAMPLE_A, "failure": "healthy", "telemetry": ["pingmesh"]}

    splits._validate_release_splits(
        [fault, healthy],
        [fault] * 9 + [healthy],
        expected_failures={SAMPLE_A["failure"]},
    )

    with pytest.raises(catalog.ReleaseError, match="disagree on telemetry"):
        splits._validate_release_splits(
            [SAMPLE_A, healthy],
            [SAMPLE_A] * 9 + [healthy],
            expected_failures={SAMPLE_A["failure"]},
        )

    bare_healthy = {**SAMPLE_A, "failure": "healthy"}
    with pytest.raises(catalog.ReleaseError, match="disagree on telemetry"):
        splits._validate_release_splits(
            [fault, bare_healthy],
            [fault] * 9 + [bare_healthy],
            expected_failures={SAMPLE_A["failure"]},
        )


def test_collect_images_for_cases_includes_vendor_and_telemetry_images():
    from nika.net_env.utils.containerlab.base import LINUX_IMAGE
    from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
    from nika.platforms.sonic.common import IMAGE as SONIC_IMAGE
    from nika.platforms.srlinux.common import SRL_IMAGE

    srl_images = catalog.collect_images_for_cases(
        [{"scenario": "min3clos", "failure": "healthy", "telemetry": ["pingmesh"]}]
    )
    assert SRL_IMAGE in srl_images
    assert LINUX_IMAGE in srl_images
    assert nika_image("telemetry-collector") in srl_images

    plain_sonic = catalog.collect_images_for_cases(
        [
            {
                "scenario": "min3clos",
                "failure": "healthy",
                "device_profile": "sonic",
            }
        ]
    )
    assert SONIC_IMAGE in plain_sonic
    assert SRL_IMAGE not in plain_sonic
    assert nika_image("telemetry-collector") not in plain_sonic


def test_agent_view_waits_past_pingmesh_window_only_after_pingmesh_failure(monkeypatch):
    from scripts.release_admission import agent_view

    slept: list[float] = []
    monkeypatch.setattr(agent_view.time, "sleep", slept.append)

    def make_probe(round_results):
        responses = iter(round_results)
        return agent_view.AgentViewProbe(
            lambda *_args, **_kwargs: "",
            machines={},
            endpoints=[],
            backend="kathara",
            isolated=lambda *_: False,
            zone_files={},
            pingmesh=lambda: next(responses),
        )

    clean = make_probe([{"anomalies": []}, {"anomalies": []}])
    res_clean = clean.run()
    assert slept == [pytest.approx(agent_view.ROUND_GAP_SEC, abs=0.5)]
    assert res_clean["round_gap_sec"] == agent_view.ROUND_GAP_SEC

    slept.clear()
    transient = make_probe(
        [
            {
                "anomalies": [
                    {"source": "a", "target": "b", "type": "unreachable", "detail": ""}
                ]
            },
            {"anomalies": []},
        ]
    )
    res_transient = transient.run()
    assert slept == [pytest.approx(agent_view.PINGMESH_WINDOW_GAP_SEC, abs=0.5)]
    assert res_transient["round_gap_sec"] == agent_view.PINGMESH_WINDOW_GAP_SEC
    assert res_transient["violated"] == []
    assert res_transient["flaky"] == ["pingmesh unreachable a -> b"]

    slept.clear()
    fenced_at: list[float] = []
    responses = iter(
        [
            {
                "anomalies": [
                    {"source": "a", "target": "b", "type": "unreachable", "detail": ""}
                ]
            },
            {"anomalies": []},
        ]
    )
    rotated = agent_view.AgentViewProbe(
        lambda *_args, **_kwargs: "",
        machines={},
        endpoints=[],
        backend="kathara",
        isolated=lambda *_: False,
        zone_files={},
        pingmesh=lambda: next(responses),
        on_pingmesh_retry=lambda stamp: fenced_at.append(stamp) or 110.0,
    )
    res_rotated = rotated.run()
    assert len(fenced_at) == 1
    assert slept == [pytest.approx(110.0, abs=0.5)]
    assert res_rotated["round_gap_sec"] == 110.0
    assert res_rotated["violated"] == []
    assert res_rotated["flaky"] == ["pingmesh unreachable a -> b"]
