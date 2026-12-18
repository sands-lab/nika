"""Contracts for negative controls, shard evidence and immutable split admission."""

import json
from contextlib import contextmanager

import pytest
import typer

from nika.workflows.benchmark import release
from nika.workflows.benchmark.admission_receipt import (
    AdmissionReceipt,
    CaseVerdict,
    case_id,
    required_stages,
    validate_receipt,
)
from scripts.release_admission import live, matrix, static_gate
from scripts.release_admission.environment import (
    CaseResult,
    StageResult,
    identity_from_row,
)

pytestmark = pytest.mark.contract
COMMIT = "a" * 40
IMAGES = {"nika/router:test": "sha256:" + "1" * 64}
A = {
    "scenario": "campus_lan",
    "problem": "mac_address_conflict",
    "inject": {"host_name": "h1"},
}
B = {**A, "problem": "host_ip_conflict"}


@pytest.mark.parametrize("flagged,expected", [(0, "no_evidence"), (1, "fail")])
def test_leak_stage_requires_every_node_unless_a_leak_is_confirmed(flagged, expected):
    evidence = {
        "nodes_scanned": 1,
        "unreadable_nodes": ["busy"],
        "flagged_count": flagged,
    }
    result = live._leak_stage(lambda: evidence)
    assert result.status == expected
    assert result.evidence == evidence
    if not flagged:
        assert "1" in result.reason and "busy" in result.reason


def receipt(*rows):
    return AdmissionReceipt(
        version=1,
        git_commit=COMMIT,
        git_dirty=False,
        images=IMAGES,
        cases={
            case_id(row): CaseVerdict(
                verdict="pass",
                stages=dict.fromkeys(
                    required_stages(row["problem"] == "healthy")
                    | {"config", "static_fault", "static_healthy", "deployed_effect"},
                    "pass",
                ),
                evidence_sha256="a" * 64,
            )
            for row in rows
        },
    )


@pytest.mark.parametrize(
    "change",
    [
        "missing_case",
        "extra_case",
        "missing_stage",
        "failed",
        "no_evidence",
        "unexplained_exemption",
        "image",
        "commit",
        "dirty",
    ],
)
def test_freeze_contract_rejects_incomplete_evidence(change):
    record = receipt(A, B)
    state = (COMMIT, False)
    item = record.cases[case_id(A)]
    if change == "missing_case":
        del record.cases[case_id(B)]
    elif change == "extra_case":
        record.cases["f" * 64] = item
    elif change == "missing_stage":
        del item.stages["sham_oracle"]
    elif change == "failed":
        item.verdict = "fail"
    elif change == "no_evidence":
        item.stages["oracle"] = "no_evidence"
    elif change == "unexplained_exemption":
        item.stages["static_fault"] = "not_applicable"
    elif change == "image":
        record.images = {}
    elif change == "commit":
        state = ("b" * 40, False)
    else:
        state = (COMMIT, True)
    with pytest.raises(ValueError):
        validate_receipt(record, [A, B], state, IMAGES)


def test_freeze_requires_receipt_before_creating_destination(tmp_path, monkeypatch):
    for split in ("dev", "test"):
        (tmp_path / f"{split}.yaml").write_text("cases: []")
    monkeypatch.setattr(release, "load_benchmark_yaml", lambda *a, **k: [A])
    monkeypatch.setattr(release, "_validate_release_splits", lambda *a, **k: None)
    destination = tmp_path / "frozen"
    with pytest.raises(release.ReleaseError, match="admission.json"):
        release.freeze_split_release(
            version="candidate", source_dir=tmp_path, out_dir=destination
        )
    assert not destination.exists()


@pytest.mark.parametrize(
    "confirmed,excerpt,expected",
    [
        (True, "confirms", "fail"),
        (False, "different AS", "pass"),
        (False, "[TIMEOUT]", "no_evidence"),
    ],
)
def test_reference_diagnosis_runs_on_other_fault(
    monkeypatch, confirmed, excerpt, expected
):
    def run(sid, planned):
        assert sid == "lab-B"
        assert planned == {A["problem"]: A["inject"]}
        return None, {
            "faults": [
                {
                    "fault_type": A["problem"],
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
            ]
        }

    monkeypatch.setattr(live, "_run_oracle", run)
    assert live.cross_observation("lab-B", A).status == expected


def test_standalone_deploys_missing_neighbors_after_primary_closes(monkeypatch):
    calls = []

    @contextmanager
    def deploy(row):
        calls.append(("open", row["problem"]))
        yield "lab-A"
        calls.append(("closed", row["problem"]))

    def fallback(source, target):
        assert (source, target) == (A, B)
        assert calls[-1] == ("closed", A["problem"])
        calls.append(("control", target["problem"]))
        return StageResult(stage="neighbor_oracle", status="fail")

    monkeypatch.setattr(live, "deployed", deploy)
    monkeypatch.setattr(
        live,
        "check_open_session",
        lambda *a, **k: CaseResult(identity=identity_from_row(A)),
    )
    monkeypatch.setattr(live, "neighbor_rows", lambda *a: ([B], {}))
    monkeypatch.setattr(live, "fallback_check", fallback)
    case_result = live.check_case(A)
    assert calls[-1] == ("control", B["problem"])
    assert case_result.admission() == "fail"


def test_shared_observation_changes_source_verdict(monkeypatch):
    rows = [dict(A), dict(B)]
    matrix.share_neighbors(rows)
    a, b = rows
    assert b["_reverse"] == [A]
    ak, bk = identity_from_row(a).key(), identity_from_row(b).key()
    controls = {bk: StageResult(stage="neighbor_oracle", status="no_evidence")}
    source = CaseResult(
        identity=identity_from_row(a), stages=[live.neighbor_stage(controls, {})]
    )
    from scripts.release_admission.provenance import AdmissionProvenance

    prov = AdmissionProvenance(
        git_commit=COMMIT,
        git_dirty=False,
        started_at="now",
        completed_at="done",
        session_id="lab-B",
    )
    target = CaseResult(
        identity=identity_from_row(b),
        provenance=prov,
        cross_checks={ak: StageResult(stage="neighbor_oracle", status="fail")},
    )
    monkeypatch.setattr(matrix, "result_current", lambda *args: True)
    monkeypatch.setattr(
        matrix, "read_result", lambda row, repeat: source if row == a else target
    )
    assert matrix.resolved_result(a, 0, {bk: b}).admission() == "fail"
    assert not target.stages


@pytest.mark.parametrize(
    ("target", "shared"),
    [
        ({"host_name": "router_core_1"}, True),
        ({"host_name": "router_core_1", "intf_name": "eth2"}, True),
        ({"host_name": "router_dist_1_1", "intf_name": "eth0"}, True),
        ({"host_name": "router_core_1", "intf_name": "eth0"}, False),
        ({"host_name": "router_core_2"}, False),
        ({"symptom_host": "router_core_1"}, False),
        ({}, False),
    ],
)
def test_batch_neighbors_share_only_overlapping_targets(target, shared):
    source = {
        "scenario": "campus_lan",
        "topo_size": "s",
        "problem": "ospf_hello_interval_mismatch",
        "inject": {"host_name": "router_core_1", "intf_name": "eth2"},
    }
    neighbor = {**source, "problem": "ospf_network_type_mismatch", "inject": target}
    matrix.share_neighbors([source, neighbor])
    if shared:
        assert source["_shared"] == {
            neighbor["problem"]: [identity_from_row(neighbor).key()]
        }
        assert [identity_from_row(row) for row in neighbor["_reverse"]] == [
            identity_from_row(source)
        ]
    else:
        assert source["_shared"] == {}
        assert "_reverse" not in neighbor


def test_batch_deploys_an_aimed_neighbor_for_a_different_target(monkeypatch):
    source = {
        "scenario": "campus_lan",
        "topo_size": "s",
        "problem": "ospf_hello_interval_mismatch",
        "inject": {"host_name": "router_core_1", "intf_name": "eth2"},
    }
    neighbor = {
        **source,
        "problem": "ospf_network_type_mismatch",
        "inject": {"host_name": "router_core_1", "intf_name": "eth0"},
    }
    matrix.share_neighbors([source, neighbor])
    observed = {}

    @contextmanager
    def deploy(row):
        yield "lab-A"

    def fallback(row, target):
        assert row is source
        observed[target["problem"]] = target["inject"]
        return StageResult(stage="neighbor_oracle", status="pass")

    monkeypatch.setattr(live, "deployed", deploy)
    monkeypatch.setattr(
        live,
        "check_open_session",
        lambda *a, **k: CaseResult(identity=identity_from_row(source)),
    )
    monkeypatch.setattr(live, "fallback_check", fallback)
    live.check_case(source, shared=source["_shared"])
    aimed = observed[neighbor["problem"]]
    assert {key: aimed[key] for key in source["inject"]} == source["inject"]


@pytest.mark.parametrize("stage", ["config", "static_healthy"])
def test_static_exception_fails_admission(tmp_path, monkeypatch, stage):
    message = "Stored router configuration is stale for campus_lan"

    def render(*, scenario, check):
        assert (scenario, check) == ([A["scenario"]], True)
        if stage == "config":
            typer.echo(message, err=True)
            raise typer.Exit(1)

    def verify(*args, **kwargs):
        raise ValueError(message)

    monkeypatch.setattr(static_gate, "stores_configs", lambda _: True)
    monkeypatch.setattr(static_gate, "env_render", render)
    monkeypatch.setattr(static_gate, "verify_case", verify)
    result = static_gate.run_static([A], tmp_path)["cases"][case_id(A)]
    assert result["stages"][stage] == "fail"
    assert message in result["reasons"][stage]


def test_freeze_writes_referenced_task_files_inline(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import docker
    import yaml

    source = tmp_path / "candidate"
    (source / "tasks").mkdir(parents=True)
    for split, row in (("dev", A), ("test", B)):
        (source / "tasks" / f"{split}.yaml").write_text(yaml.safe_dump(row))
        (source / f"{split}.yaml").write_text(
            yaml.safe_dump({"seed": 1, "cases": [f"tasks/{split}.yaml"]})
        )
    (source / "admission.json").write_text("{}")
    monkeypatch.setattr(release, "_validate_release_splits", lambda *a, **k: None)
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

    destination = tmp_path / "frozen"
    release.freeze_split_release(
        version="candidate", source_dir=source, out_dir=destination
    )

    for split, row in (("dev", A), ("test", B)):
        frozen = yaml.safe_load((destination / f"{split}.yaml").read_text())
        assert frozen["cases"] == [row]


def test_split_healthy_ratio_uses_core_and_healthy_cases(monkeypatch):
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
    core = {**A, "slice": "core"}
    healthy = {**A, "problem": "healthy", "slice": "healthy"}
    twin = {**A, "slice": "vendor_twin"}
    dev = [core, healthy]
    release._validate_release_splits(
        dev, [core] * 9 + [healthy, twin], expected_failures={A["problem"]}
    )
    with pytest.raises(release.ReleaseError, match="healthy ratio"):
        release._validate_release_splits(
            dev, [core] * 10 + [healthy, twin], expected_failures={A["problem"]}
        )


def test_traffic_baseline_requires_started_processes(tmp_path):
    from types import SimpleNamespace

    traffic = {"pattern": "incast"}
    session = SimpleNamespace(session_dir=tmp_path, session_id="trial")
    data = {"session_id": "trial", "traffic": traffic, "process_count": 0}
    for count, status in ((0, "no_evidence"), (2, "pass")):
        data["process_count"] = count
        (tmp_path / "nika.jsonl").write_text(
            json.dumps({"event": "env_traffic", "data": data})
        )
        assert live._traffic_stage(session, traffic).status == status
    row = {**A, "traffic": traffic}
    assert not receipt(row).cases[case_id(row)].passing(row)


def test_four_shards_merge_all_case_verdicts(monkeypatch, tmp_path):
    image = IMAGES["nika/router:test"]
    rows, static_file = _healthy_matrix(
        monkeypatch,
        tmp_path,
        {"s": image, "m": image},
        scenarios=("dc_clos", "campus_lan", "enterprise_branch", "sdn_l3_clos"),
    )
    paths = []
    for index in range(4):
        path = tmp_path / f"shard-{index}.json"
        assert matrix.run_matrix(
            rows=rows,
            shard_index=index,
            shard_count=4,
            static=static_file,
            output=path,
            jobs=1,
        )
        assert len(AdmissionReceipt.model_validate_json(path.read_bytes()).cases) == 2
        paths.append(path)
    out = tmp_path / "admission.json"
    assert matrix.merge_receipts(paths, rows, out)
    expected = out.read_bytes()
    assert matrix.merge_receipts(paths[::-1], rows[::-1], out)
    assert out.read_bytes() == expected
    validate_receipt(
        AdmissionReceipt.model_validate_json(expected), rows, (COMMIT, False), IMAGES
    )
    with pytest.raises(ValueError, match="overlaps"):
        matrix.merge_receipts([paths[0], paths[0]], rows, out)
    with pytest.raises(ValueError, match="cover"):
        matrix.merge_receipts(paths[:1], rows, out)


def test_deployed_effect_requires_declared_violation(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from nika.validation import effect

    contract = SimpleNamespace(
        scenario="isp_abilene", intents=(SimpleNamespace(id="adj"),)
    )
    contract.model_copy = lambda **kwargs: contract
    problem = SimpleNamespace(
        net_env=SimpleNamespace(
            backend="kathara",
            device_profile="frr",
            get_validation_contract=lambda: contract,
        )
    )
    expected = effect.FailureEffectContract(
        failure="asn",
        expected_change=(
            effect.EffectExpectation(
                intent="adj", from_state="established", to_state="not_established"
            ),
        ),
    )
    monkeypatch.setattr(effect, "build_failure_effect_contract", lambda *_: expected)
    result = SimpleNamespace(intent="adj", status="passed")
    sanity = SimpleNamespace(check="configuration_parse", status="passed")
    report = SimpleNamespace(contract_id="topology", results=[result], sanity=[sanity])
    report.model_copy = lambda *, update: SimpleNamespace(**{**vars(report), **update})
    monkeypatch.setattr(effect, "_faulty_batfish_report", lambda *_: report)
    assert live._deployed_effect_stage(problem, tmp_path).status == "fail"
    result.status = "failed"
    assert live._deployed_effect_stage(problem, tmp_path).status == "pass"
    sanity.status = "failed"
    assert live._deployed_effect_stage(problem, tmp_path).status == "fail"
    sanity.status = "passed"
    result.status = "unsupported"
    result.evidence = {"model_limitation": "unmodeled protocol"}
    result.reason = "unmodeled protocol"
    assert live._deployed_effect_stage(problem, tmp_path).status == "not_applicable"


def test_shards_keep_reverse_diagnoses_with_their_labs():
    rows = [dict(A), dict(B)]
    matrix.share_neighbors(rows)
    shards = matrix.shard_rows(rows, 4)
    assert [len(shard) for shard in shards] == [2, 0, 0, 0]
    assert {row["problem"] for row in shards[0]} == {A["problem"], B["problem"]}


def test_static_shards_keep_deployments_together_and_merge_in_any_order(
    tmp_path, monkeypatch
):
    other = {**A, "topo_size": "l"}
    rows = [A, B, other]
    shards = static_gate.shard_rows(rows, 2)
    assert {frozenset(case_id(row) for row in shard) for shard in shards} == {
        frozenset([case_id(A), case_id(B)]),
        frozenset([case_id(other)]),
    }
    monkeypatch.setattr(static_gate, "read_git_commit", lambda: (COMMIT, False))
    files = []
    for index, shard in enumerate(shards):
        path = tmp_path / f"{index}.json"
        path.write_text(
            json.dumps(
                dict(
                    git_commit=COMMIT,
                    git_dirty=False,
                    cases={
                        case_id(row): {"stages": {"config": "pass"}} for row in shard
                    },
                )
            )
        )
        files.append(path)
    static_gate.merge_records(files, rows, tmp_path)
    expected = (tmp_path / "static.json").read_bytes()
    static_gate.merge_records(files[::-1], rows, tmp_path)
    assert (tmp_path / "static.json").read_bytes() == expected
    with pytest.raises(ValueError, match="Overlapping"):
        static_gate.merge_records(files + files, rows, tmp_path)
    with pytest.raises(ValueError, match="cover"):
        static_gate.merge_records(files[:1], rows, tmp_path)


def _healthy_matrix(monkeypatch, tmp_path, image_ids, *, scenarios=("dc_clos",)):
    from scripts.release_admission import provenance

    rows = [
        {"scenario": scenario, "problem": "healthy", "topo_size": size}
        for scenario in scenarios
        for size in image_ids
    ]
    static_file = tmp_path / "static.json"
    static_file.write_text(
        json.dumps(
            {
                "git_commit": COMMIT,
                "git_dirty": False,
                "cases": {
                    case_id(row): {
                        "stages": {
                            "config": "pass",
                            "static_healthy": "pass",
                            "static_fault": "not_applicable",
                        },
                        "reasons": {"static_fault": "Healthy task"},
                        "evidence_sha256": "e" * 64,
                    }
                    for row in rows
                },
            }
        )
    )
    monkeypatch.setattr(matrix, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(matrix, "read_git_commit", lambda: (COMMIT, False))
    monkeypatch.setattr(provenance, "read_git_commit", lambda: (COMMIT, False))

    def run(row):
        case_result = CaseResult(
            identity=identity_from_row(row),
            stages=[
                StageResult(stage=name, status="pass")
                for name in sorted(required_stages(True))
            ],
            provenance=provenance.AdmissionProvenance(
                git_commit=COMMIT,
                git_dirty=False,
                started_at="start",
                completed_at="end",
                session_id="owned",
                images={
                    "r1": {
                        "reference": "nika/router:test",
                        "image_id": image_ids[row["topo_size"]],
                    }
                },
            ),
        )
        return {
            "result": case_result.model_dump(),
            "diagnosis": "pass",
            "plan": matrix.plan_digest(row),
        }

    monkeypatch.setattr(matrix, "run_admission_row", run)
    return rows, static_file


def test_matrix_rejects_missing_static_evidence_before_deploying(monkeypatch, tmp_path):
    image = IMAGES["nika/router:test"]
    rows, static_file = _healthy_matrix(monkeypatch, tmp_path, {"s": image})
    report = json.loads(static_file.read_text())
    report["cases"].clear()
    static_file.write_text(json.dumps(report))
    monkeypatch.setattr(
        matrix, "run_admission_row", lambda row: pytest.fail("deployed")
    )
    assert not matrix.run_matrix(rows=rows, static=static_file, jobs=1)
    assert not (tmp_path / "admission.json").exists()


def test_matrix_reports_why_it_writes_no_receipt(monkeypatch, tmp_path, capsys):
    image = IMAGES["nika/router:test"]
    rows, static_file = _healthy_matrix(monkeypatch, tmp_path, {"s": image, "m": image})
    monkeypatch.setattr(matrix, "read_git_commit", lambda: ("b" * 40, False))
    output = tmp_path / "admission.json"

    assert not matrix.run_matrix(rows=rows, static=static_file, output=output, jobs=1)

    assert f"static evidence is from commit {COMMIT}" in capsys.readouterr().err
    assert not output.exists()


def test_matrix_records_inconsistent_image_ids_as_failed_cases(monkeypatch, tmp_path):
    rows, static_file = _healthy_matrix(
        monkeypatch, tmp_path, {"s": "sha256:" + "1" * 64, "m": "sha256:" + "2" * 64}
    )
    output = tmp_path / "admission.json"

    assert not matrix.run_matrix(rows=rows, static=static_file, output=output, jobs=1)

    cases = AdmissionReceipt.model_validate_json(output.read_bytes()).cases
    failed = [case for case in cases.values() if case.verdict == "fail"]
    assert len(failed) == 1
    assert "Inconsistent image ID" in failed[0].reasons["provenance"]


def test_freeze_command_reads_an_external_admission_receipt(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from nika.cli.commands import benchmark as commands
    from nika.cli.main import app

    calls = {}

    def freeze(**kwargs):
        calls.update(kwargs)
        return type("Release", (), {"ref": "nika@9.9.9", "root": tmp_path})()

    monkeypatch.setattr(commands, "freeze_split_release", freeze)
    monkeypatch.setattr(commands, "preflight_release", lambda *a, **k: None)
    receipt = tmp_path / "outside" / "admission.json"

    result = CliRunner().invoke(
        app,
        [
            "benchmark",
            "freeze",
            "--version",
            "9.9.9",
            "--source",
            str(tmp_path),
            "--admission",
            str(receipt),
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls["admission_path"] == receipt


def test_freeze_tools_allowlist_covers_every_case_server():
    from nika.config import BENCHMARK_DIR
    from nika.mcp.registry import MCP_SERVER_SPECS
    from nika.workflows.benchmark.load_config import load_benchmark_yaml
    from nika.workflows.benchmark.release import _tools_for_cases, _verify_mcp_policy

    rows = load_benchmark_yaml(BENCHMARK_DIR / "working" / "cases.yaml")
    tools = _tools_for_cases(rows, version="9.9.9")

    allowed = tools["allowed_mcp_servers"]
    assert allowed == [name for name in MCP_SERVER_SPECS if name in allowed]
    assert "task_mcp_server" in allowed
    _verify_mcp_policy(rows, tools, version="9.9.9")
