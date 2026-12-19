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


def test_run_static_parallel_jobs_dispatches_disjoint_shards_and_merges(
    tmp_path, monkeypatch
):
    other = {**A, "topo_size": "l"}
    rows = [A, B, other]
    seen_shards = []

    class InlinePool:
        def __init__(self, *, max_workers, mp_context):
            self.max_workers = max_workers

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def map(self, fn, shards, dirs):
            seen_shards.extend(shards)
            return [fn(shard, directory) for shard, directory in zip(shards, dirs)]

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


@pytest.mark.parametrize(
    "scenario,router,source,dst,owner",
    [
        ("campus_lan", "router_dist_2_1", "pc_2_1_1_1", "10.200.0.3", "web_server_0"),
        ("k8s_lab", "as1r1", "as2r1", "201.1.1.2", "controller"),
    ],
)
def test_control_stays_on_destination_side_of_cut_router(
    scenario, router, source, dst, owner
):
    from types import SimpleNamespace
    from nika.problems.rca import node_resource

    env, _ = live.load_neighbor_environment(dict(scenario=scenario, topo_size="s"))
    problem = SimpleNamespace(
        net_env=env, root_cause_resources=lambda _: [node_resource(router)]
    )
    runtime = SimpleNamespace(
        get_host_ip=lambda node, *a, **kw: dst if node == owner else "192.0.2.1"
    )
    other, ip = live._independent_control_ip(problem, {}, runtime, source, dst)
    assert ip == dst
    assert other not in {source, router, owner, "client"}
    assert other in (
        set(env.hosts)
        | {n for group in env.servers.values() for n in group}
        | set(getattr(env, "kubernetes_nodes", []) or [])
    )


def test_control_uses_source_side_when_cut_leaves_destination_alone():
    from types import SimpleNamespace
    from nika.problems.rca import node_resource

    links = [
        ("a", ("src:eth0", "left:eth0")),
        ("b", ("peer:eth0", "left:eth1")),
        ("c", ("left:eth2", "hub:eth0")),
        ("d", ("hub:eth1", "right:eth0")),
        ("e", ("dst:eth0", "right:eth1")),
    ]
    problem = SimpleNamespace(
        net_env=SimpleNamespace(_target_links=links),
        root_cause_resources=lambda _: [node_resource("hub")],
    )
    ips = {"src": "192.0.2.1", "peer": "192.0.2.2", "dst": "192.0.2.3"}
    runtime = SimpleNamespace(get_host_ip=lambda node, *a, **kw: ips.get(node))
    assert live._independent_control_ip(problem, {}, runtime, "src", ips["dst"]) == (
        "src",
        ips["peer"],
    )


def test_pending_neighbors_never_replace_missing_or_failed_evidence():
    pending = StageResult(
        stage="neighbor_oracle",
        status="no_evidence",
        reason="pending matrix observation",
    )
    result = CaseResult(
        identity=identity_from_row(A),
        stages=[
            StageResult(stage=name, status="pass")
            for name in required_stages(False) | {"deployed_effect"}
            if name != "neighbor_oracle"
        ]
        + [live.neighbor_stage({"target": pending}, {})],
    )
    assert result.admission() == "no_evidence"
    assert matrix.diagnose(result).startswith("pending:")
    omitted = result.stages.pop(0)
    assert matrix.diagnose(result) == "no_evidence"
    result.stages.insert(0, omitted)
    result.stages[0].status = "no_evidence"
    assert matrix.diagnose(result) == "no_evidence"
    result.stages[0].status = "fail"
    assert result.admission() == "fail"


@pytest.mark.parametrize("url", ["/word", "/weather"])
def test_ingress_sham_reads_route_and_backends_before_injection(monkeypatch, url):
    from types import SimpleNamespace
    from nika.validation.symptom import k8s_probes

    rule = {
        "host": "datacenter.com",
        "http": {"paths": [{"path": url, "backend": {"service": {"name": "app"}}}]},
    }
    ingress = {"spec": {"rules": [rule]}}
    problem = SimpleNamespace(
        root_cause_name="k8s_ingress_class_mismatch",
        ingress_ref="ns/app",
        live_ingress=lambda _: ingress,
    )
    route = "http://datacenter.com" + url
    sample = {
        "codes": {route: "200"},
        "backends": {"ns/app": {"endpoints": ["10.0.0.1"], "reachable": True}},
    }
    monkeypatch.setattr(k8s_probes, "_ingress_class_sample", lambda _: sample)
    monkeypatch.setattr(k8s_probes, "_wait_for", lambda check: check())
    assert k8s_probes.ingress_class_baseline(problem, None)[0]

    def observe():
        return k8s_probes.ingress_class_broken(problem, None)

    assert live._sham_stage(observe).status == "pass"
    problem._original = ingress
    sample = {**sample, "codes": {route: "404"}}
    assert observe()[0]
    assert live._sham_stage(observe).status == "fail"


@pytest.mark.parametrize("offer", [None, "10.2.3.21"])
def test_dhcp_baseline_requires_an_observed_offer_after_missed_discover(
    monkeypatch, offer
):
    from types import SimpleNamespace
    from nika.validation.symptom import dhcp_probes as dhcp

    state = {"address": "10.2.3.21/24", "gateway": "10.2.3.1", "dns": ["10.200.0.2"]}
    monkeypatch.setattr(dhcp, "_client_state", lambda *_: state)
    monkeypatch.setattr(dhcp, "_ping", lambda *_: 2)
    monkeypatch.setattr(dhcp, "_resolve", lambda *_: ["10.200.0.3"])
    replies = iter(
        [
            {"offer": None, "offer_from": None},
            {"offer": offer, "offer_from": "10.2.3.1" if offer else None},
        ]
    )
    monkeypatch.setattr(dhcp, "_discover", lambda *_: next(replies))
    ok, evidence = dhcp.dhcp_offer_baseline(SimpleNamespace(runtime=None), None)
    assert ok is bool(offer)
    assert evidence["first_discover"]["offer"] is None


class _DhcpClient:
    """Replays the client's lease and dig output. The last entry repeats."""

    def __init__(self, leases, answers, resolver_answers=("10.200.0.3",)):
        self.leases, self.answers = list(leases), list(answers)
        self.resolver_answers = list(resolver_answers)
        self.lease_reads = self.queries = 0

    def exec(self, host, command, timeout):
        def step(replies):
            return replies.pop(0) if len(replies) > 1 else replies[0]

        if command.startswith("ip -4"):
            self.lease_reads += 1
            gateway, dns = step(self.leases)
            route = f"default via {gateway} dev eth0" if gateway else ""
            return (
                "2: eth0 inet 10.2.3.23/24 scope global eth0\n"
                f"@route\n{route}\n@dns\n{f'nameserver {dns}' if dns else ''}\n"
            )
        if command.startswith("ping"):
            return "2 packets transmitted, 2 received"
        if command.startswith("dig @"):
            answer = step(self.resolver_answers)
        else:
            self.queries += 1
            answer = step(self.answers)
        if answer is None:
            return ";; no servers could be reached"
        return f";; status: NOERROR\nweb0.local.\t60\tIN\tA\t{answer}\n"


_LEASE = ("10.2.3.1", "10.200.0.2")
_SPOOFED_DNS = ("10.2.3.1", "10.200.0.12")


def _dhcp_problem(monkeypatch, client):
    from types import SimpleNamespace
    from nika.validation.symptom import dhcp_probes as dhcp

    monkeypatch.setattr(dhcp.time, "sleep", lambda _: None)
    return dhcp, SimpleNamespace(runtime=client, root_cause_name="dhcp_spoofed_dns")


def test_dhcp_baseline_recovers_from_a_lost_query(monkeypatch):
    client = _DhcpClient([_LEASE], [None, "10.200.0.3"])
    dhcp, problem = _dhcp_problem(monkeypatch, client)
    ok, evidence = dhcp.dhcp_client_baseline(problem, None)
    assert ok
    assert evidence["first_resolved"] == []
    assert evidence["resolved"] == ["10.200.0.3"]

    assert not dhcp.dhcp_spoofed_dns(problem, None)[0]
    client.leases, client.answers = [_SPOOFED_DNS], [None]
    ok, result = dhcp.dhcp_spoofed_dns(problem, None)
    assert ok and result["details"]["control_ok"]


@pytest.mark.parametrize("control", [None, "10.200.0.3"])
def test_dhcp_unresolved_baseline_never_supports_a_symptom(monkeypatch, control):
    client = _DhcpClient([_LEASE], [None], [control])
    dhcp, problem = _dhcp_problem(monkeypatch, client)
    ok, evidence = dhcp.dhcp_client_baseline(problem, None)
    assert not ok
    assert evidence["resolved"] == []
    assert client.queries == 1 + dhcp._RENEWAL_REREADS

    client.leases = [_SPOOFED_DNS]
    ok, result = dhcp.dhcp_spoofed_dns(problem, None)
    assert not ok
    assert result["details"]["control_ok"] is False


def test_dhcp_injected_symptom_queries_the_client_once(monkeypatch):
    client = _DhcpClient([_LEASE], ["10.200.0.3"])
    dhcp, problem = _dhcp_problem(monkeypatch, client)
    ok, evidence = dhcp.dhcp_client_baseline(problem, None)
    assert ok
    assert "first_resolved" not in evidence and "first_state" not in evidence
    assert client.queries == client.lease_reads == 1

    client.leases, client.answers = [_SPOOFED_DNS], [None, "10.200.0.3"]
    ok, result = dhcp.dhcp_spoofed_dns(problem, None)
    assert ok and result["details"]["resolved"] == []
    assert client.queries == 2


@pytest.mark.parametrize("partial", [(None, "10.200.0.2"), ("10.2.3.1", None)])
def test_dhcp_baseline_rereads_a_lease_during_renewal(monkeypatch, partial):
    client = _DhcpClient([partial, _LEASE], ["10.200.0.3"])
    dhcp, problem = _dhcp_problem(monkeypatch, client)
    ok, evidence = dhcp.dhcp_client_baseline(problem, None)
    assert ok
    assert evidence["first_state"]["gateway"] == partial[0]
    assert evidence["state"]["gateway"] == _LEASE[0]

    client = _DhcpClient([partial], ["10.200.0.3"])
    dhcp, problem = _dhcp_problem(monkeypatch, client)
    ok, evidence = dhcp.dhcp_client_baseline(problem, None)
    assert not ok
    assert evidence["error"] == "client_lease_unreadable"
    assert client.lease_reads == 1 + dhcp._RENEWAL_REREADS
    assert client.queries == 0


@pytest.mark.parametrize(
    "fault,host,size,extra",
    [
        ("ospf_area_range_suppression", "router_core_2", "m", {"area": "0.0.0.1"}),
        (
            "ospf_hello_interval_mismatch",
            "server_access_router",
            "s",
            {"intf_name": "eth7"},
        ),
    ],
)
def test_campus_control_avoids_the_failing_transit_resource(fault, host, size, extra):
    from types import SimpleNamespace
    from nika.problems.registry import get_problem_instance

    problem = get_problem_instance([fault], "campus_lan", offline=True, topo_size=size)
    params = problem.resolve_params({"host_name": host, **extra})
    runtime = SimpleNamespace(
        get_host_ip=lambda node, *a, **kw: (
            "10.200.0.3" if node == "web_server_0" else "192.0.2.1"
        )
    )
    source, ip = live._independent_control_ip(
        problem, params, runtime, "pc_2_1_1_1", "10.200.0.3"
    )
    assert ip == "10.200.0.3" and source != "web_server_0"
    assert source in {n for group in problem.net_env.servers.values() for n in group}


def test_snat_control_stays_off_the_hub_and_out_of_isolated_guest_vrfs():
    from types import SimpleNamespace
    from nika.problems.registry import get_problem_instance

    problem = get_problem_instance(
        ["snat_port_pool_exhaustion"], "enterprise_branch", offline=True, topo_size="s"
    )
    params = problem.resolve_params(
        dict(
            host_name="hq_edge",
            source_prefix="10.0.40.0/24",
            public_ip="198.18.0.10",
            port_start="40000",
            port_end="40063",
        )
    )
    addresses = {name: host.ip for name, host in problem.net_env._hosts.items()}
    addresses["internet_web"] = "198.51.100.10"
    runtime = SimpleNamespace(get_host_ip=lambda node, *a, **kw: addresses.get(node))
    assert live._independent_control_ip(
        problem, params, runtime, "hq_corp_pc", "10.0.20.2"
    ) == ("dc2_corp_pc", addresses["dc2_srv"])


@pytest.mark.parametrize("exit_leaf", ["eth1", "eth2"])
def test_control_follows_static_routes_through_a_failed_router(monkeypatch, exit_leaf):
    from types import SimpleNamespace

    from nika.problems.registry import get_problem_instance

    problem = get_problem_instance(["bgp_asn_misconfig"], "k8s_lab", offline=True)
    params = problem.resolve_params({"host_name": "leaf_2_1"})
    addresses = {"controller": "201.1.1.2", "client": "203.0.113.2"}
    # The exit router uses its first static route into the DC: eth1 reaches
    # the failed leaf_2_1, eth2 reaches the intact leaf_2_2.
    routes = {
        "as2r1": lambda ip: "dev eth0" if ip == addresses["client"] else "dev eth1",
        "as1r1": lambda ip: "dev eth0",
        "dc_exit": lambda ip: f"dev {exit_leaf}",
        "client": lambda ip: "local",
    }

    def run(node, command, timeout):
        ip = command.split()[-1]
        if node not in routes:
            raise RuntimeError("unreadable")
        return f"{ip} {routes[node](ip)}" if node != "client" else f"local {ip}"

    runtime = SimpleNamespace(
        exec=run, get_host_ip=lambda node, *a, **kw: addresses.get(node)
    )
    control = live._independent_control_ip(
        problem, params, runtime, "as2r1", addresses["controller"]
    )
    if exit_leaf == "eth2":
        assert control == ("as2r1", addresses["controller"])
        return
    assert control == ("as2r1", addresses["client"])
    # The independent control still has to answer.
    monkeypatch.setattr(live, "ping_ok", lambda *a, **kw: False)
    monkeypatch.setattr(
        live,
        "_resolve_path",
        lambda *a, **kw: SimpleNamespace(
            peer_host="as2r1",
            src_host="client",
            dst_ip=addresses["controller"],
            http_url=None,
        ),
    )
    noted = live._note_sibling_control(runtime, "k8s_lab", params, "", {}, problem)
    assert noted["control_path"]["destination_ip"] == addresses["client"]
    assert live._control_stage("bgp_asn_misconfig", noted).status == "fail"


def test_independent_control_ip_rejects_isolated_destination_owner():
    from types import SimpleNamespace

    from nika.problems.registry import get_problem_instance

    problem = get_problem_instance(
        ["p4_table_entry_missing"], "p4_dc_gateway", offline=True, topo_size="s"
    )
    params = problem.parse_params({"host_name": "gateway_1"})
    addresses = {e.name: e.ip for e in problem.net_env.model.endpoints}
    runtime = SimpleNamespace(get_host_ip=lambda node, *a, **kw: addresses.get(node))

    # Gateway target picks client_2 as peer_host, which can reach service_1_1.
    assert params.peer_host == "client_2"
    assert live._independent_control_ip(
        problem, params, runtime, "client_2", addresses["service_1_1"]
    ) == ("client_2", addresses["service_1_1"])

    # Even if an isolated cross-leaf service is passed as source, it must not
    # return the isolated (service_2_1, service_1_1) pair.
    control = live._independent_control_ip(
        problem, params, runtime, "service_2_1", addresses["service_1_1"]
    )
    assert control is not None
    assert control != ("service_2_1", addresses["service_1_1"])
    assert control[0] == "service_2_1"
    assert control[1] == addresses["client_2"]


def test_split_validation_rejects_asymmetric_healthy_fault_telemetry(monkeypatch):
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
    fault = {**A, "telemetry": ["pingmesh"]}
    healthy = {**A, "problem": "healthy", "telemetry": ["pingmesh"]}
    # Uniform telemetry on both healthy and fault rows passes.
    release._validate_release_splits(
        [fault, healthy], [fault] * 9 + [healthy], expected_failures={A["problem"]}
    )

    # Healthy with pingmesh while fault omits telemetry is rejected.
    with pytest.raises(release.ReleaseError, match="disagree on telemetry"):
        release._validate_release_splits(
            [A, healthy], [A] * 9 + [healthy], expected_failures={A["problem"]}
        )

    # Fault with pingmesh while healthy omits telemetry is also rejected.
    bare_healthy = {**A, "problem": "healthy"}
    with pytest.raises(release.ReleaseError, match="disagree on telemetry"):
        release._validate_release_splits(
            [fault, bare_healthy],
            [fault] * 9 + [bare_healthy],
            expected_failures={A["problem"]},
        )


def test_collect_images_for_cases_includes_vendor_and_telemetry_images():
    from nika.net_env.isp.containerlab.lab import LINUX_IMAGE, SRL_IMAGE
    from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
    from nika.net_env.utils.sonic.common import IMAGE as SONIC_IMAGE

    srl_images = release.collect_images_for_cases(
        [{"scenario": "min3clos", "problem": "healthy", "telemetry": ["pingmesh"]}]
    )
    assert SRL_IMAGE in srl_images
    assert LINUX_IMAGE in srl_images
    assert nika_image("telemetry-collector") in srl_images

    plain_sonic = release.collect_images_for_cases(
        [
            {
                "scenario": "min3clos",
                "problem": "healthy",
                "device_profile": "sonic",
            }
        ]
    )
    assert SONIC_IMAGE in plain_sonic
    assert SRL_IMAGE not in plain_sonic
    assert nika_image("telemetry-collector") not in plain_sonic


def test_stop_batfish_service_handles_running_missing_and_docker_errors(monkeypatch):
    import docker
    from docker.errors import DockerException, NotFound

    from nika.validation.batfish import service

    events: list[str] = []

    class _Container:
        status = "running"

        def stop(self, timeout=10):
            events.append(f"stop:{timeout}")

        def remove(self, force=False):
            events.append(f"remove:{force}")

    class _Client:
        def __init__(self, container=None, exc=None):
            self._container = container
            self._exc = exc
            self.containers = self

        def get(self, name):
            assert name == service.BATFISH_CONTAINER_NAME
            if self._exc is not None:
                raise self._exc
            return self._container

        def close(self):
            events.append("close")

    monkeypatch.setattr(docker, "from_env", lambda: _Client(container=_Container()))
    assert service.stop_batfish_service() is True
    assert events == ["stop:10", "remove:True", "close"]

    events.clear()
    monkeypatch.setattr(
        docker, "from_env", lambda: _Client(exc=NotFound("no container"))
    )
    assert service.stop_batfish_service() is False
    assert events == ["close"]

    events.clear()
    monkeypatch.setattr(
        docker,
        "from_env",
        lambda: (_ for _ in ()).throw(DockerException("daemon down")),
    )
    assert service.stop_batfish_service() is False
