"""Contracts for negative controls, shard evidence and immutable split admission."""

import json
from contextlib import contextmanager

import pytest
import typer
import yaml

from nika.release import catalog, freeze, splits
from nika.release.admission_receipt import (
    AdmissionReceipt,
    CaseVerdict,
    case_id,
    required_stages,
    validate_receipt,
)
from scripts.release_admission import (
    control_path,
    live,
    matrix,
    oracle_checks,
    static_gate,
)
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
    "failure": "mac_address_conflict",
    "inject": {"host_name": "h1"},
}
B = {**A, "failure": "host_ip_conflict"}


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
                    required_stages(row["failure"] == "healthy")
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


def test_frozen_splits_are_independent_of_candidate_files(tmp_path, monkeypatch):
    from unittest.mock import Mock

    import docker

    from nika.workflows.benchmark.migrate import materialize_cases

    source = tmp_path / "candidate"
    source.mkdir()
    dev, test = materialize_cases(
        [
            {
                "scenario": "dc_clos",
                "topo_size": size,
                "failure": "link_down",
                "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
            }
            for size in ("s", "m")
        ]
    )
    from nika.task import task_definition

    dev, test = task_definition(dev), task_definition(test)
    (source / "tasks").mkdir()
    (source / "tasks" / "task.yaml").write_text(yaml.safe_dump(dev))
    (source / "dev.yaml").write_text("seed: 42\ncases: [tasks/task.yaml]\n")
    inline = "# Authored split\n" + yaml.safe_dump({"cases": [test]})
    (source / "test.yaml").write_text(inline)
    rows = matrix.admission_plan(cases_file=[source / "dev.yaml", source / "test.yaml"])
    (source / "admission.json").write_text(receipt(*rows).model_dump_json())
    # The two-task fixture exercises storage and receipt validation in isolation.
    monkeypatch.setattr(freeze, "_validate_release_splits", lambda *a, **k: None)
    monkeypatch.setattr(catalog, "_validate_release_splits", lambda *a, **k: None)
    monkeypatch.setattr(freeze, "read_git_commit", lambda: (COMMIT, False))
    monkeypatch.setattr(freeze, "collect_images_for_cases", lambda _: list(IMAGES))
    client = Mock()
    client.images.get.return_value.id = next(iter(IMAGES.values()))
    monkeypatch.setattr(docker, "from_env", lambda: client)

    target = tmp_path / "frozen"
    freeze.freeze_split_release(version="9.9.9", source_dir=source, out_dir=target)
    source.rename(tmp_path / "moved")
    assert yaml.safe_load((target / "dev.yaml").read_text()) == {
        "seed": 42,
        "cases": [dev],
    }
    assert (target / "test.yaml").read_text() == inline
    for split, expected in zip(("dev", "test"), rows, strict=True):
        frozen = catalog.load_release_from_dir(target, split=split)
        assert case_id(frozen.cases[0]) == case_id(expected)


def test_freeze_requires_receipt_before_creating_destination(tmp_path, monkeypatch):
    for split in ("dev", "test"):
        (tmp_path / f"{split}.yaml").write_text("cases: []")
    monkeypatch.setattr(freeze, "load_benchmark_yaml", lambda *a, **k: [A])
    monkeypatch.setattr(freeze, "_validate_release_splits", lambda *a, **k: None)
    destination = tmp_path / "frozen"
    with pytest.raises(catalog.ReleaseError, match="admission.json"):
        freeze.freeze_split_release(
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
        assert planned == {A["failure"]: A["inject"]}
        return None, {
            "faults": [
                {
                    "fault_type": A["failure"],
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

    monkeypatch.setattr(oracle_checks, "_run_oracle", run)
    assert oracle_checks.cross_observation("lab-B", A).status == expected


def test_standalone_deploys_missing_neighbors_after_primary_closes(monkeypatch):
    calls = []

    @contextmanager
    def deploy(row):
        calls.append(("open", row["failure"]))
        yield "lab-A"
        calls.append(("closed", row["failure"]))

    def fallback(source, target):
        assert (source, target) == (A, B)
        assert calls[-1] == ("closed", A["failure"])
        calls.append(("control", target["failure"]))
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
    assert calls[-1] == ("control", B["failure"])
    assert case_result.admission() == "fail"


def test_shared_observation_changes_source_verdict(monkeypatch):
    rows = [dict(A), dict(B)]
    matrix.share_neighbors(rows)
    a, b = rows
    assert b["_reverse"] == [A]
    ak, bk = identity_from_row(a).key(), identity_from_row(b).key()
    controls = {bk: StageResult(stage="neighbor_oracle", status="no_evidence")}
    source = CaseResult(
        identity=identity_from_row(a),
        stages=[oracle_checks.neighbor_stage(controls, {})],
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
        "failure": "ospf_hello_interval_mismatch",
        "inject": {"host_name": "router_core_1", "intf_name": "eth2"},
    }
    neighbor = {**source, "failure": "ospf_network_type_mismatch", "inject": target}
    matrix.share_neighbors([source, neighbor])
    if shared:
        assert source["_shared"] == {
            neighbor["failure"]: [identity_from_row(neighbor).key()]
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
        "failure": "ospf_hello_interval_mismatch",
        "inject": {"host_name": "router_core_1", "intf_name": "eth2"},
    }
    neighbor = {
        **source,
        "failure": "ospf_network_type_mismatch",
        "inject": {"host_name": "router_core_1", "intf_name": "eth0"},
    }
    matrix.share_neighbors([source, neighbor])
    observed = {}

    @contextmanager
    def deploy(row):
        yield "lab-A"

    def fallback(row, target):
        assert row is source
        observed[target["failure"]] = target["inject"]
        return StageResult(stage="neighbor_oracle", status="pass")

    monkeypatch.setattr(live, "deployed", deploy)
    monkeypatch.setattr(
        live,
        "check_open_session",
        lambda *a, **k: CaseResult(identity=identity_from_row(source)),
    )
    monkeypatch.setattr(live, "fallback_check", fallback)
    live.check_case(source, shared=source["_shared"])
    aimed = observed[neighbor["failure"]]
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


def test_split_healthy_ratio_uses_core_and_healthy_cases(monkeypatch):
    monkeypatch.setattr(splits, "verify_dev_test_isolation", lambda **kwargs: None)
    monkeypatch.setattr(
        splits,
        "_split_coverage",
        lambda rows: (
            catalog.REQUIRED_SPLIT_FAMILIES,
            catalog.REQUIRED_SPLIT_SCALES,
            catalog.REQUIRED_SPLIT_BACKENDS,
        ),
    )
    core = {**A, "slice": "core"}
    healthy = {**A, "failure": "healthy", "slice": "healthy"}
    twin = {**A, "slice": "vendor_twin"}
    dev = [core, healthy]
    catalog._validate_release_splits(
        dev, [core] * 9 + [healthy, twin], expected_failures={A["failure"]}
    )
    with pytest.raises(catalog.ReleaseError, match="healthy ratio"):
        catalog._validate_release_splits(
            dev, [core] * 10 + [healthy, twin], expected_failures={A["failure"]}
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
    failure = SimpleNamespace(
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
    assert live._deployed_effect_stage(failure, tmp_path).status == "fail"
    result.status = "failed"
    assert live._deployed_effect_stage(failure, tmp_path).status == "pass"
    sanity.status = "failed"
    assert live._deployed_effect_stage(failure, tmp_path).status == "fail"
    sanity.status = "passed"
    result.status = "unsupported"
    result.evidence = {"model_limitation": "unmodeled protocol"}
    result.reason = "unmodeled protocol"
    assert live._deployed_effect_stage(failure, tmp_path).status == "not_applicable"


def test_shards_keep_reverse_diagnoses_with_their_labs():
    rows = [dict(A), dict(B)]
    matrix.share_neighbors(rows)
    shards = matrix.shard_rows(rows, 4)
    assert [len(shard) for shard in shards] == [2, 0, 0, 0]
    assert {row["failure"] for row in shards[0]} == {A["failure"], B["failure"]}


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
        {"scenario": scenario, "failure": "healthy", "topo_size": size}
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


def test_freeze_reports_missing_task_without_creating_release(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from nika.cli.main import app

    releases = tmp_path / "releases"
    monkeypatch.setattr(catalog, "RELEASES_DIR", releases)
    (tmp_path / "dev.yaml").write_text("cases: [tasks/missing.yaml]")
    (tmp_path / "test.yaml").write_text("cases: []")
    result = CliRunner().invoke(
        app, ["benchmark", "freeze", "--version", "9.9.9", "--source", str(tmp_path)]
    )
    assert result.exit_code != 0
    assert "tasks/missing.yaml" in result.output
    assert not releases.exists() or not list(releases.iterdir())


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


def test_freeze_tools_allowlist_covers_every_case_server(working_cases):
    from nika.mcp.registry import MCP_SERVER_SPECS
    from nika.release.catalog import _tools_for_cases, _verify_mcp_policy

    rows = working_cases
    tools = _tools_for_cases(rows)

    allowed = tools["allowed_mcp_servers"]
    assert allowed == [name for name in MCP_SERVER_SPECS if name in allowed]
    assert "task_mcp_server" in allowed
    _verify_mcp_policy(rows, tools)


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

    from nika.failures.rca import node_resource

    env, _ = oracle_checks.load_neighbor_environment(
        dict(scenario=scenario, topo_size="s")
    )
    problem = SimpleNamespace(
        net_env=env, root_cause_resources=lambda _: [node_resource(router)]
    )
    runtime = SimpleNamespace(
        get_host_ip=lambda node, *a, **kw: dst if node == owner else "192.0.2.1"
    )
    other, ip = control_path._independent_control_ip(problem, {}, runtime, source, dst)
    assert ip == dst
    assert other not in {source, router, owner, "client"}
    assert other in (
        set(env.hosts)
        | {n for group in env.servers.values() for n in group}
        | set(getattr(env, "kubernetes_nodes", []) or [])
    )


def test_control_uses_source_side_when_cut_leaves_destination_alone():
    from types import SimpleNamespace

    from nika.failures.rca import node_resource
    from tests.support.net_env import target_topology

    links = [
        ("a", ("src:eth0", "left:eth0")),
        ("b", ("peer:eth0", "left:eth1")),
        ("c", ("left:eth2", "hub:eth0")),
        ("d", ("hub:eth1", "right:eth0")),
        ("e", ("dst:eth0", "right:eth1")),
    ]
    problem = SimpleNamespace(
        net_env=SimpleNamespace(_target_topology=target_topology(links)),
        root_cause_resources=lambda _: [node_resource("hub")],
    )
    ips = {"src": "192.0.2.1", "peer": "192.0.2.2", "dst": "192.0.2.3"}
    runtime = SimpleNamespace(get_host_ip=lambda node, *a, **kw: ips.get(node))
    assert control_path._independent_control_ip(
        problem, {}, runtime, "src", ips["dst"]
    ) == (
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
        + [oracle_checks.neighbor_stage({"target": pending}, {})],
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

    from nika.failures.service_networking import k8s_probes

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
    monkeypatch.setattr(k8s_probes, "ingress_class_sample", lambda _: sample)
    monkeypatch.setattr(k8s_probes, "wait_for", lambda check: check())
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

    from nika.failures.support import dhcp_probes as dhcp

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
    ok, evidence = dhcp.dhcp_offer_baseline(_dhcp_failure(None), None)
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


def _dhcp_failure(runtime, **fields):
    """A DHCP failure whose environment probes from the campus client."""
    from types import SimpleNamespace

    path = SimpleNamespace(src_host="pc_1_1_1_1")
    net_env = SimpleNamespace(default_probe_path=lambda: path)
    return SimpleNamespace(runtime=runtime, net_env=net_env, **fields)


def _dhcp_problem(monkeypatch, client):
    from nika.failures.support import dhcp_probes as dhcp

    monkeypatch.setattr(dhcp.time, "sleep", lambda _: None)
    return dhcp, _dhcp_failure(client, root_cause_name="dhcp_spoofed_dns")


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

    from nika.failures.registry import create_failure

    problem = create_failure([fault], "campus_lan", offline=True, topo_size=size)
    params = problem.resolve_params({"host_name": host, **extra})
    runtime = SimpleNamespace(
        get_host_ip=lambda node, *a, **kw: (
            "10.200.0.3" if node == "web_server_0" else "192.0.2.1"
        )
    )
    source, ip = control_path._independent_control_ip(
        problem, params, runtime, "pc_2_1_1_1", "10.200.0.3"
    )
    assert ip == "10.200.0.3" and source != "web_server_0"
    assert source in {n for group in problem.net_env.servers.values() for n in group}


def test_snat_control_stays_off_the_hub_and_out_of_isolated_guest_vrfs():
    from types import SimpleNamespace

    from nika.failures.registry import create_failure

    problem = create_failure(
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
    assert control_path._independent_control_ip(
        problem, params, runtime, "hq_corp_pc", "10.0.20.2"
    ) == ("dc2_corp_pc", addresses["dc2_srv"])


@pytest.mark.parametrize("exit_leaf", ["eth1", "eth2"])
def test_control_follows_static_routes_through_a_failed_router(monkeypatch, exit_leaf):
    from types import SimpleNamespace

    from nika.failures.registry import create_failure

    problem = create_failure(["bgp_asn_misconfig"], "k8s_lab", offline=True)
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
    control = control_path._independent_control_ip(
        problem, params, runtime, "as2r1", addresses["controller"]
    )
    if exit_leaf == "eth2":
        assert control == ("as2r1", addresses["controller"])
        return
    assert control == ("as2r1", addresses["client"])
    # The independent control still has to answer.
    monkeypatch.setattr(control_path, "ping_ok", lambda *a, **kw: False)
    monkeypatch.setattr(
        control_path,
        "resolve_probe_path",
        lambda *a, **kw: SimpleNamespace(
            peer_host="as2r1",
            src_host="client",
            dst_ip=addresses["controller"],
            http_url=None,
        ),
    )
    noted = control_path._note_sibling_control(
        runtime, "k8s_lab", params, "", {}, problem
    )
    assert noted["control_path"]["destination_ip"] == addresses["client"]
    assert control_path._control_stage("bgp_asn_misconfig", noted).status == "fail"


def test_admission_plan_detect_and_mode_resolution(tmp_path):
    from scripts.release_admission import plan as adm_plan

    pinned = tmp_path / "benchmark/releases/0.2.0"
    pinned.mkdir(parents=True)
    (pinned / "RELEASE.yaml").write_text(
        "version: 0.2.0\nengine:\n  tag: e0d61cc7be62\n"
    )
    cand, notices = adm_plan.detect_candidate(
        event="pull_request",
        repo=tmp_path,
        changed_files=["benchmark/releases/0.2.0/RELEASE.yaml"],
    )
    assert cand is None and notices

    cand, notices = adm_plan.detect_candidate(
        event="pull_request",
        repo=tmp_path,
        changed_files=["docs/README.md"],
    )
    assert cand is None and not notices

    unpinned = tmp_path / "benchmark/candidates/0.3.0"
    unpinned.mkdir(parents=True)
    row_a = {
        "scenario": "campus_lan",
        "topo_size": "s",
        "failure": "ospf_hello_interval_mismatch",
        "inject": {"host_name": "router_core_1", "intf_name": "eth2"},
    }
    row_b = {
        "scenario": "campus_lan",
        "topo_size": "s",
        "failure": "ospf_network_type_mismatch",
        "inject": {"host_name": "router_core_1", "intf_name": "eth2"},
    }
    row_c = {"scenario": "dc_clos", "topo_size": "s", "failure": "healthy"}
    (unpinned / "dev.yaml").write_text(yaml.safe_dump({"cases": [row_c]}))
    (unpinned / "test.yaml").write_text(yaml.safe_dump({"cases": [row_b]}))
    for args in (
        ("init", "-q"),
        ("add", "."),
        ("commit", "-qm", "base"),
    ):
        import subprocess

        subprocess.run(
            [
                "git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                *args,
            ],
            check=True,
        )
    # Add row_a overlapping row_b on campus_lan router_core_1:eth2 so incremental pulls in row_b too.
    (unpinned / "dev.yaml").write_text(yaml.safe_dump({"cases": [row_c, row_a]}))
    changed_files = ["benchmark/candidates/0.3.0/dev.yaml"]
    detected, _ = adm_plan.detect_candidate(
        event="pull_request",
        repo=tmp_path,
        changed_files=changed_files,
    )
    assert detected == "benchmark/candidates/0.3.0"
    rows = matrix.admission_plan(
        cases_file=[unpinned / "dev.yaml", unpinned / "test.yaml"]
    )
    mode, reason = adm_plan.resolve_admission_mode(
        event="pull_request",
        requested_mode="full",
        has_freeze_label=False,
        changed_files=changed_files,
    )
    assert mode == "incremental", reason
    inc_rows = adm_plan.select_incremental_rows(
        rows,
        repo=tmp_path,
        candidate_rel=detected,
        base_rev="HEAD",
    )
    assert {case_id(r) for r in inc_rows} == {case_id(row_a), case_id(row_b)}

    # Freeze label or shared runtime/script change forces full admission.
    assert (
        adm_plan.resolve_admission_mode(
            event="pull_request",
            requested_mode="incremental",
            has_freeze_label=True,
            changed_files=changed_files,
        )[0]
        == "full"
    )
    assert (
        adm_plan.resolve_admission_mode(
            event="pull_request",
            requested_mode="incremental",
            has_freeze_label=False,
            changed_files=[*changed_files, "scripts/release_admission/live.py"],
        )[0]
        == "full"
    )


def test_execution_pool_routing_and_balanced_shards():
    from scripts.release_admission import plan as adm_plan

    sample_rows = [
        dict(A),
        dict(B),
        {"scenario": "dc_clos", "topo_size": "l", "failure": "bgp_asn_misconfig"},
        {"scenario": "dc_clos", "topo_size": "l", "failure": "load_balancer_overload"},
        {"scenario": "k8s_lab", "topo_size": "m", "failure": "link_flap"},
        {
            "scenario": "min3clos",
            "backend": "containerlab",
            "device_profile": "nokia_srlinux",
            "failure": "bgp_asn_misconfig",
        },
        {
            "scenario": "isp_abilene",
            "backend": "containerlab",
            "device_profile": "nokia_srlinux",
            "failure": "bgp_asn_misconfig",
        },
    ]
    pools = adm_plan.assign_execution_pools(sample_rows)
    assert {r["failure"] for r in pools["hosted-light"]} == {A["failure"], B["failure"]}
    assert [r["failure"] for r in pools["hosted-large"]] == ["bgp_asn_misconfig"]
    assert [r["failure"] for r in pools["heavy-large"]] == ["load_balancer_overload"]
    assert [r["scenario"] for r in pools["hosted-k8s"]] == ["k8s_lab"]
    assert [r["scenario"] for r in pools["hosted-clab"]] == ["min3clos"]
    assert [r["scenario"] for r in pools["heavy-clab"]] == ["isp_abilene"]

    shards = adm_plan.balance_shards(pools["hosted-light"], 2)
    non_empty = [shard for shard in shards if shard]
    assert len(non_empty) == 1 and len(non_empty[0]) == 2


def test_deferred_static_merge_and_image_ids_freeze(monkeypatch, tmp_path):
    import docker

    from nika.task import task_definition
    from nika.workflows.benchmark.migrate import materialize_cases

    image = IMAGES["nika/router:test"]
    rows, static_file = _healthy_matrix(
        monkeypatch,
        tmp_path,
        {"s": image, "m": image},
        scenarios=("dc_clos", "campus_lan"),
    )
    shard_paths = []
    for idx in range(2):
        out = tmp_path / f"live-shard-{idx}.json"
        assert matrix.run_matrix(
            rows=rows,
            shard_index=idx,
            shard_count=2,
            skip_static=True,
            output=out,
            jobs=1,
        )
        partial = AdmissionReceipt.model_validate_json(out.read_bytes())
        assert all("config" not in v.stages for v in partial.cases.values())
        shard_paths.append(out)

    merged_out = tmp_path / "merged-admission.json"
    assert matrix.merge_receipts(shard_paths, rows, merged_out, static=static_file)
    merged = AdmissionReceipt.model_validate_json(merged_out.read_bytes())
    validate_receipt(merged, rows, (COMMIT, False), IMAGES)

    # Verify freeze_split_release accepts image_ids without calling local Docker.
    source = tmp_path / "cand"
    source.mkdir()
    dev_t, test_t = [
        task_definition(t)
        for t in materialize_cases(
            [
                {"scenario": "dc_clos", "topo_size": "s", "failure": "healthy"},
                {"scenario": "dc_clos", "topo_size": "m", "failure": "healthy"},
            ]
        )
    ]
    (source / "dev.yaml").write_text(yaml.safe_dump({"cases": [dev_t]}))
    (source / "test.yaml").write_text(yaml.safe_dump({"cases": [test_t]}))
    freeze_rows = matrix.admission_plan(
        cases_file=[source / "dev.yaml", source / "test.yaml"]
    )
    adm_path = tmp_path / "cand-admission.json"
    adm_path.write_text(receipt(*freeze_rows).model_dump_json())
    monkeypatch.setattr(freeze, "_validate_release_splits", lambda *a, **k: None)
    monkeypatch.setattr(catalog, "_validate_release_splits", lambda *a, **k: None)
    monkeypatch.setattr(freeze, "read_git_commit", lambda: (COMMIT, False))
    monkeypatch.setattr(freeze, "collect_images_for_cases", lambda _: list(IMAGES))
    monkeypatch.setattr(
        docker, "from_env", lambda: pytest.fail("docker.from_env should not run")
    )
    freeze.freeze_split_release(
        version="9.9.8",
        source_dir=source,
        admission_path=adm_path,
        out_dir=tmp_path / "frozen-no-docker",
        image_ids=IMAGES,
    )
    assert (tmp_path / "frozen-no-docker/RELEASE.yaml").is_file()


def test_overlapped_gap_callback_and_shard_fallback_dedup_and_retry_failed(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    from nika.execution import fault_inject
    from nika.utils import session as session_mod
    from scripts.release_admission import agent_view, provenance

    # 1. AgentViewProbe.run invokes during_gap inside the round sleep budget.
    slept: list[float] = []
    gap_calls = 0
    clock = [100.0]

    def fake_monotonic():
        return clock[0]

    def fake_sleep(sec: float):
        slept.append(round(sec, 1))
        clock[0] += sec

    def during_gap():
        nonlocal gap_calls
        gap_calls += 1
        clock[0] += 12.0

    monkeypatch.setattr(agent_view.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(agent_view.time, "sleep", fake_sleep)
    monkeypatch.setattr(agent_view, "ROUND_GAP_SEC", 30.0)
    probe = object.__new__(agent_view.AgentViewProbe)
    probe.prepare = lambda: None
    probe.endpoints = []
    probe.addresses = {}
    probe.resolvers = []
    probe.names = []
    probe.run_round = lambda: ({"ping4": {"r1 -> r2": True}}, {})
    report = probe.run(rounds=2, during_gap=during_gap)
    assert gap_calls == 1
    assert slept == [18.0]
    assert report["violated_count"] == 0

    # 2. run_fallback_batch deploys an identical fallback target only once across sources.
    deployed_targets: list[tuple[str, str]] = []
    observed_sources: list[str] = []

    @contextmanager
    def fake_deploy(target):
        deployed_targets.append((target["scenario"], target["failure"]))
        yield "shared-fallback-sid"

    monkeypatch.setattr(live, "deployed", fake_deploy)
    monkeypatch.setattr(
        session_mod.Session,
        "load_running_session",
        lambda self, session_id: SimpleNamespace(session_id=session_id),
    )
    monkeypatch.setattr(
        fault_inject,
        "prepare_failure",
        lambda *a, **k: SimpleNamespace(
            failure=SimpleNamespace(
                runtime=SimpleNamespace(), net_env=SimpleNamespace()
            )
        ),
    )
    monkeypatch.setattr(
        oracle_checks,
        "capture_provenance",
        lambda *a, **k: provenance.AdmissionProvenance(
            git_commit=COMMIT,
            git_dirty=False,
            started_at="start",
            completed_at=None,
            session_id="shared-fallback-sid",
        ),
    )
    monkeypatch.setattr(
        live, "_lab_stage", lambda name, _env: StageResult(stage=name, status="pass")
    )
    monkeypatch.setattr(
        fault_inject, "inject_prepared_failure", lambda *a, **k: {"verified": True}
    )
    monkeypatch.setattr(
        live,
        "cross_observation",
        lambda sid, src: (
            observed_sources.append(src["failure"])
            or StageResult(stage="neighbor_oracle", status="pass")
        ),
    )
    src1 = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "failure": "bgp_asn_misconfig",
        "inject": {"host_name": "leaf1"},
    }
    src2 = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "failure": "bgp_acl_block",
        "inject": {"host_name": "leaf1"},
    }
    shared_target = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "failure": "link_down",
        "inject": {"host_name": "leaf1"},
    }
    outcomes = oracle_checks.run_fallback_batch(
        [("req1", src1, shared_target), ("req2", src2, shared_target)]
    )
    assert len(deployed_targets) == 1
    assert observed_sources == ["bgp_asn_misconfig", "bgp_acl_block"]
    tkey = identity_from_row(shared_target).key()
    assert outcomes[("req1", tkey)].status == "pass"
    assert outcomes[("req2", tkey)].status == "pass"

    # 3. run_matrix(..., retry_failed=True) re-runs only the failed case on rerun.
    image = IMAGES["nika/router:test"]
    rows, static_file = _healthy_matrix(
        monkeypatch, tmp_path, {"s": image, "m": image}, scenarios=("dc_clos",)
    )
    executed: list[str] = []
    fail_first_m = [True]
    base_runner = matrix.run_admission_row

    def tracked_run(row):
        executed.append(row["topo_size"])
        rec = base_runner(row)
        if row["topo_size"] == "m" and fail_first_m[0]:
            fail_first_m[0] = False
            failed_case = CaseResult.model_validate(rec["result"])
            failed_case.stages[0].status = "fail"
            rec["result"] = failed_case.model_dump()
            rec["diagnosis"] = "fail"
        return rec

    monkeypatch.setattr(matrix, "run_admission_row", tracked_run)
    out = tmp_path / "retry-receipt.json"
    assert not matrix.run_matrix(rows=rows, static=static_file, output=out, jobs=1)
    assert sorted(executed) == ["m", "s"]
    executed.clear()
    assert matrix.run_matrix(
        rows=rows, static=static_file, output=out, jobs=1, retry_failed=True
    )
    assert executed == ["m"]


def test_static_gate_deduplicates_stored_configs_and_propagates_failure(
    monkeypatch, tmp_path
):
    rows = [
        {"scenario": "campus_lan", "topo_size": "s", "failure": "healthy"},
        {"scenario": "campus_lan", "topo_size": "m", "failure": "healthy"},
        {"scenario": "dc_clos", "topo_size": "s", "failure": "healthy"},
        {"scenario": "dc_clos", "topo_size": "m", "failure": "healthy"},
    ]
    monkeypatch.setattr(static_gate, "stores_configs", lambda _: True)
    monkeypatch.setattr(static_gate, "read_git_commit", lambda: (COMMIT, False))
    shards = static_gate.shard_rows(rows, 2)
    owners = [static_gate.owned_config_scenarios(rows, 2, idx) for idx in range(2)]
    assert owners[0] is not None and owners[1] is not None
    assert owners[0] | owners[1] == {"campus_lan", "dc_clos"}
    assert not (owners[0] & owners[1])

    rendered: list[str] = []

    def fake_render(*, scenario, check):
        rendered.extend(scenario)
        if "campus_lan" in scenario:
            typer.echo("stale campus_lan config", err=True)
            raise typer.Exit(1)

    monkeypatch.setattr(static_gate, "env_render", fake_render)
    monkeypatch.setattr(
        static_gate,
        "verify_case",
        lambda *a, **k: {"static_fault": "Healthy"},
    )
    shard_files = []
    for idx, shard in enumerate(shards):
        sdir = tmp_path / f"s{idx}"
        static_gate.run_static(
            shard,
            sdir,
            owned_scenarios=owners[idx],
        )
        shard_files.append(sdir / "static.json")
    assert sorted(rendered) == ["campus_lan", "dc_clos"]
    merged = static_gate.merge_records(shard_files, rows, tmp_path / "merged")
    for row in rows:
        expected = "fail" if row["scenario"] == "campus_lan" else "pass"
        assert merged["cases"][case_id(row)]["stages"]["config"] == expected


def test_collect_images_for_cases_includes_telemetry_collector():
    from nika.net_env.utils.kathara.docker_files.docker_images import nika_image

    plain = catalog.collect_images_for_cases(
        [{"scenario": "dc_clos", "topo_size": "s"}]
    )
    with_telemetry = catalog.collect_images_for_cases(
        [{"scenario": "dc_clos", "topo_size": "s", "telemetry": True}]
    )
    assert nika_image("telemetry-collector") not in plain
    assert nika_image("telemetry-collector") in with_telemetry


def test_anchored_persistence_timer_subtracts_post_inject_stage_time(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    from nika.execution import fault_inject
    from nika.net_env import net_env_pool
    from nika.utils import session as session_mod
    from scripts.release_admission import agent_view, leak_scan

    clock = [1000.0]
    sleeps: list[float] = []

    def fake_monotonic():
        return clock[0]

    def fake_sleep(sec: float):
        sleeps.append(round(sec, 1))
        clock[0] += sec

    monkeypatch.setattr(live.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(live.time, "sleep", fake_sleep)

    fake_session = SimpleNamespace(
        scenario_name="dc_clos",
        scenario_params={"topo_size": "s"},
        session_dir=tmp_path,
        session_id="sid-1",
    )
    monkeypatch.setattr(
        session_mod.Session,
        "load_running_session",
        lambda self, session_id: fake_session,
    )
    fake_env = SimpleNamespace(
        backend="kathara",
        device_profile="frr",
        get_runtime=lambda: SimpleNamespace(),
        get_validation_contract=lambda: None,
    )
    monkeypatch.setattr(net_env_pool, "get_net_env_instance", lambda *a, **k: fake_env)
    monkeypatch.setattr(live, "capture_provenance", lambda *a, **k: None)
    monkeypatch.setattr(
        live, "_lab_stage", lambda name, _env: StageResult(stage=name, status="pass")
    )
    monkeypatch.setattr(
        agent_view,
        "run_agent_view",
        lambda *a, during_gap=None, **k: (
            (during_gap() if during_gap else None)
            or {"violated_count": 0, "checks": {"connectivity": [{}]}}
        ),
    )
    monkeypatch.setattr(
        leak_scan,
        "leak_scan_for",
        lambda *a: SimpleNamespace(
            capture_before=lambda: None,
            capture_after_and_diff=lambda: (
                clock.__setitem__(0, clock[0] + 10.0)
                or {"flagged_count": 0, "nodes_scanned": 2, "unreadable_nodes": []}
            ),
        ),
    )
    fake_failure = SimpleNamespace(runtime=SimpleNamespace(), net_env=fake_env)
    monkeypatch.setattr(
        fault_inject,
        "prepare_failure",
        lambda *a, **k: SimpleNamespace(failure=fake_failure, params={}),
    )
    monkeypatch.setattr(
        fault_inject,
        "inject_prepared_failure",
        lambda *a, **k: {"verified": True, "details": {}},
    )
    monkeypatch.setattr(
        live,
        "_custom_baseline_stage",
        lambda *a: StageResult(stage="baseline_path", status="pass"),
    )
    monkeypatch.setattr(
        live,
        "resolve_probe_path",
        lambda *a, **k: SimpleNamespace(
            peer_host=None, src_host="c1", dst_ip="10.0.0.1", http_url=None
        ),
    )
    monkeypatch.setattr(
        live,
        "run_probe_snapshot",
        lambda *a, **k: SimpleNamespace(
            ping_ok=True, as_dict=lambda: {"ping_ok": True}
        ),
    )
    symptom_calls = [0]

    def fake_eval_symptom(*a, **k):
        symptom_calls[0] += 1
        # Sham (1) runs before inject; post-inject symptom (2) takes 15s; persistence (3) takes 5s.
        if symptom_calls[0] == 2:
            clock[0] += 15.0
        elif symptom_calls[0] == 3:
            clock[0] += 5.0
        return (symptom_calls[0] > 1), {"sample": symptom_calls[0]}

    monkeypatch.setattr(live, "evaluate_symptom", fake_eval_symptom)
    monkeypatch.setattr(
        live,
        "_sham_oracle_stage",
        lambda *a, **k: StageResult(stage="sham_oracle", status="pass"),
    )
    monkeypatch.setattr(
        live,
        "_oracle_stage",
        lambda *a, **k: (
            clock.__setitem__(0, clock[0] + 8.0)
            or StageResult(stage="oracle", status="pass")
        ),
    )
    monkeypatch.setattr(
        live,
        "recheck_artifact_with_retry",
        lambda *a, **k: {"present": True, "evidence": {"ok": True}},
    )
    monkeypatch.setattr(live, "neighbor_rows", lambda *a: ([], {}))

    row = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "failure": "link_down",
        "inject": {},
    }
    res = live.check_open_session("sid-1", row, defer_neighbors=False)
    assert res.admission() == "pass", [
        (s.stage, s.status, s.reason) for s in res.stages
    ]
    # Post-inject stages used 10s (leak) + 15s (symptom) + 8s (oracle) = 33s before persistence (+60s),
    # then 5s during persistence before final (+120s): sleeps are 27s and 55s instead of 60s + 60s.
    assert sleeps == [27.0, 55.0]


def test_k8s_warning_events_before_the_fence_are_startup_history():
    from nika.runtime.spec import NodeIdentity, NodeRole
    from scripts.release_admission.agent_view import AgentViewProbe

    fence = "2026-12-25T10:00:00Z"
    # NS KIND NAME REASON COUNT LAST SERIES EVENT CREATED
    rows = [
        "app Pod db-0 Unhealthy 3 2026-12-25T09:58:00Z <none> <none> 2026-12-25T09:50:00Z",
        "app Pod web-0 Unhealthy 1 2026-12-25T10:00:00Z <none> <none> 2026-12-25T10:00:00Z",
        # A recurring Warning refreshes its series time past the fence.
        "app Pod lb-0 Unhealthy 4 <none> 2026-12-25T10:01:02.000001Z "
        "2026-12-25T09:30:00.123456Z 2026-12-25T09:30:00Z",
    ]
    commands: list[str] = []

    def exec_cmd(node, command, _timeout):
        commands.append(f"{node}: {command}")
        if command.startswith("date -u"):
            return fence + "\n"
        return "\n".join(rows)

    controller = NodeIdentity(NodeRole.CONTROLLER, ("k3s",))
    probe = AgentViewProbe(
        exec_cmd,
        machines={"controller": controller, "worker": controller},
        endpoints=[],
        backend="kathara",
        isolated=lambda _a, _b: False,
        zone_files={},
    )
    probe.prepare()
    assert probe.k8s_fence_utc == fence
    checks, evidence = probe._k8s_round()
    assert set(checks) == {
        "k8s no Warning event: app Pod web-0 Unhealthy",
        "k8s no Warning event: app Pod lb-0 Unhealthy",
    }
    assert evidence["warnings_before_fence"] == 1
    assert all(cmd.startswith("controller: ") for cmd in commands)

    # Without a readable fence every Warning counts; unreadable output is not a pass.
    probe.k8s_fence_utc = ""
    assert len(probe._k8s_round()[0]) == 3
    probe.exec = lambda *_: "The connection to the server was refused"
    assert probe._k8s_round()[0] == {"k8s warning events readable": None}


@pytest.mark.parametrize(
    ("evidence", "status"),
    [
        ({"error_count": 2}, "no_evidence"),
        ({"pingmesh_enabled": True, "pingmesh_calibrated_paths": 0}, "no_evidence"),
        ({"pingmesh_enabled": True, "pingmesh_calibrated_paths": 6}, "pass"),
        ({"pingmesh_enabled": False}, "pass"),
    ],
)
def test_healthy_agent_view_requires_complete_evidence(evidence, status):
    measured = {"violated_count": 0, "checks": {"ping4": 2}, **evidence}
    stage = live._agent_view_stage(
        "agent_view", lambda: measured, require_complete_evidence=True
    )
    assert stage.status == status
    # Fault baselines keep reporting unmeasured checks without failing on them.
    assert live._agent_view_stage("baseline_agent_view", lambda: measured).status == (
        "pass"
    )


def test_leak_scan_rejects_unread_p4runtime_tables():
    from scripts.release_admission.leak_scan import LeakScan

    complete = "@@@files\n" + "a" * 32 + "  /etc/a\n@@@done\n"
    reads = iter([RuntimeError("grpc down"), "table 1", RuntimeError("x"), "t"])

    def p4_read():
        item = next(reads)
        if isinstance(item, Exception):
            raise item
        return item

    scan = LeakScan(
        lambda *_: complete, machines={"s1": None}, fault="link_down", p4_read=p4_read
    )
    scan.capture_before()
    assert scan.before["p4runtime"] is not None
    assert live._leak_stage(scan.capture_after_and_diff).status == "pass"

    def unreadable():
        raise RuntimeError("grpc down")

    scan.p4_read = unreadable
    result = live._leak_stage(scan.capture_after_and_diff)
    assert result.status == "no_evidence"
    assert result.evidence["p4runtime_unreadable"] is True


def _record_priors(monkeypatch) -> list[str]:
    from scripts.release_admission import leak_scan

    priors: list[str] = []
    build = leak_scan.snapshot_script

    def record(pattern, capabilities, prior=""):
        priors.append(prior)
        return build(pattern, capabilities, prior)

    monkeypatch.setattr(leak_scan, "snapshot_script", record)
    return priors


def test_leak_scan_reuses_checksums_of_unchanged_files(tmp_path, monkeypatch):
    import subprocess

    from scripts.release_admission import leak_scan
    from scripts.release_admission.leak_scan import UNCHANGED

    root = tmp_path / "etc"
    root.mkdir()
    (tmp_path / "home").mkdir()
    same, edited = root / "same.conf", root / "edited.conf"
    same.write_text("hostname r1\n")
    edited.write_text("interface eth0\n")
    monkeypatch.setattr(leak_scan, "SCAN_DIRS", (str(root),))
    monkeypatch.setattr(leak_scan, "HOME_HISTORY_DIR", str(tmp_path / "home"))
    priors = _record_priors(monkeypatch)
    outputs: list[str] = []

    def shell_exec(_node, command, timeout):
        files = command.partition("echo '@@@processes'")[0]
        outputs.append(
            subprocess.run(
                ["/bin/sh", "-c", files + "echo '@@@done'"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=True,
            ).stdout
        )
        return outputs[-1]

    scan = leak_scan.LeakScan(shell_exec, machines={"r": None}, fault="link_down")
    scan.capture_before()
    edited.write_text("interface eth0\n shutdown # nika fault\n")

    result = scan.capture_after_and_diff()
    assert priors[0] == "" and priors[1]
    assert UNCHANGED not in outputs[0]
    assert f"{UNCHANGED}  {same}" in outputs[1]
    assert f"{UNCHANGED}  {edited}" not in outputs[1]
    assert [item["path"] for item in result["flagged"]] == [str(edited)]
    assert result["changes"]["r"]["files_changed"] == [str(edited)]


def test_leak_scan_rereads_fully_when_an_unchanged_file_has_no_checksum(
    monkeypatch,
):
    from scripts.release_admission.leak_scan import UNCHANGED, LeakScan

    priors = _record_priors(monkeypatch)

    times = "@@@file_times\n1.0\t1.0\t4\t/etc/a\n"
    full = f"@@@files\n{'a' * 32}  /etc/a\n{times}@@@done\n"
    skipped = f"@@@files\n{UNCHANGED}  /etc/b\n{times}@@@done\n"
    seen: list[str] = []

    def exec_cmd(_node, script, _timeout):
        seen.append(script)
        return full if len(seen) != 2 else skipped

    scan = LeakScan(exec_cmd, machines={"r": None}, fault="link_down")
    scan.capture_before()
    result = live._leak_stage(scan.capture_after_and_diff)
    assert len(seen) == 3
    assert priors[0] == "" and priors[1] and priors[2] == ""
    assert result.status == "pass"


def test_serial_cases_report_leaked_lab_resources(monkeypatch):
    from scripts.release_admission import admission

    inventories = iter(
        [
            {"containers": ["other"], "networks": []},
            {"containers": ["other", "kathara_x_r1"], "networks": ["kathara_x_net"]},
            {"containers": ["other"], "networks": []},
            {"containers": ["other"], "networks": []},
        ]
    )
    monkeypatch.setattr(admission, "docker_inventory", lambda: next(inventories))

    def execute(row, **_kwargs):
        return {
            "plan": "p",
            "result": CaseResult(
                identity=identity_from_row(row),
                stages=[StageResult(stage="baseline_lab", status="pass")],
            ).model_dump(mode="json"),
            "diagnosis": "",
            "elapsed_sec": 1.0,
            "error": None,
            "resource_class": "light",
        }

    stored: list[dict] = []
    monkeypatch.setattr(matrix, "_execute_admission_row", execute)
    monkeypatch.setattr(matrix, "_store", lambda _r, _n, record: stored.append(record))
    rows = [
        {"scenario": "dc_clos", "failure": "healthy", "topo_size": size}
        for size in ("s", "m")
    ]
    matrix._run_deployment_batch_serial([(row, 0) for row in rows])

    leaked, clean = (CaseResult.model_validate(r["result"]) for r in stored)
    assert stored[0]["resource_leaks"] == {
        "containers": ["kathara_x_r1"],
        "networks": ["kathara_x_net"],
    }
    assert leaked.stages[-1].stage == "resource_cleanup"
    assert leaked.admission() == "fail"
    assert "resource_leaks" not in stored[1]
    assert [s.stage for s in clean.stages] == ["baseline_lab"]
    assert admission.leaked_resources(None, {"containers": ["x"]}) == {}


@pytest.mark.parametrize("configured,expected", [(None, 255.0), (8, 125.0)])
def test_healthy_residence_counts_configured_pingmesh_pages(
    monkeypatch, configured, expected
):
    from nika.telemetry import pingmesh
    from nika.utils.session_store import SessionStore
    from scripts.release_admission import agent_view

    # topology_plan endpoints carry no address or management address yet.
    names = [f"h{i}" for i in range(9)]
    endpoints = {
        name: {
            "group": "s1",
            "interfaces": ["eth0"],
            "service": None,
            "http": False,
            "http_path": "/",
            "pod_image": None,
        }
        for name in names
    }
    meta = {"session_id": "sid", "scenario_params": {"telemetry": ["pingmesh"]}}
    if configured is not None:
        versions = {name: "blackbox" for name in names[:configured]}
        meta["metadata"] = {
            "telemetry": {"kinds": {"pingmesh": {"versions": versions}}}
        }
    monkeypatch.setattr(SessionStore, "__init__", lambda _self: None)
    monkeypatch.setattr(SessionStore, "get_session", lambda _self, _sid: meta)
    monkeypatch.setattr(
        pingmesh,
        "topology_plan",
        lambda _env: {
            "pod_controller": None,
            "endpoints": endpoints,
            "isolation_partitions": [],
        },
    )
    monkeypatch.setattr(agent_view, "_live_pingmesh_coverage_sec", lambda _sid: 0.0)
    # Nine endpoints probe 144 targets (two pages); eight probe 112 (one page).
    assert agent_view.healthy_residence_sec("sid", object(), 60.0) == expected


def test_healthy_residence_honors_live_coverage_when_budget_is_shared(monkeypatch):
    from nika.telemetry import pingmesh
    from nika.utils.session_store import SessionStore
    from scripts.release_admission import agent_view

    endpoints = {
        f"h{i}": {
            "group": "s1",
            "interfaces": ["eth0"],
            "service": None,
            "http": False,
            "http_path": "/",
            "pod_image": None,
        }
        for i in range(8)
    }
    meta = {"session_id": "sid", "scenario_params": {"telemetry": ["pingmesh"]}}
    monkeypatch.setattr(SessionStore, "__init__", lambda _self: None)
    monkeypatch.setattr(SessionStore, "get_session", lambda _self, _sid: meta)
    monkeypatch.setattr(
        pingmesh,
        "topology_plan",
        lambda _env: {
            "pod_controller": None,
            "endpoints": endpoints,
            "isolation_partitions": [],
        },
    )
    monkeypatch.setattr(agent_view, "_live_pingmesh_coverage_sec", lambda _sid: 180.0)
    assert agent_view.healthy_residence_sec("sid", object(), 60.0) == 735.0


def test_privileged_exec_elevates_docker_runtimes_and_falls_back_on_mocks(monkeypatch):
    from unittest.mock import MagicMock

    from nika.runtime.kathara import runtime as kathara_mod
    from scripts.release_admission import leak_evidence

    mock_rt = MagicMock()
    mock_rt.exec.return_value = "mock-ok"
    assert leak_evidence.privileged_exec(mock_rt, "n1", "echo hi", 10.0) == "mock-ok"
    mock_rt.exec.assert_called_once_with("n1", "echo hi", timeout=10.0)

    calls = []

    class FakeContainer:
        def exec_run(self, cmd, *, privileged=False, demux=False):
            calls.append((cmd, privileged, demux))
            return 0, (b"elevated-ok\n", b"")

    fake_kathara = object.__new__(kathara_mod.KatharaRuntime)
    monkeypatch.setattr(
        kathara_mod.KatharaRuntime,
        "get_container",
        lambda _self, _node: FakeContainer(),
    )
    monkeypatch.setattr(
        "nika.runtime.shared.containers.isolated_container_pid", lambda _c: 1234
    )
    out = leak_evidence.privileged_exec(fake_kathara, "web", "echo hi", 15.0)
    assert out == "elevated-ok"
    assert len(calls) == 1
    cmd, privileged, demux = calls[0]
    assert privileged is True
    assert demux is True
    assert "nice -n -20" in cmd[2]
    assert "echo hi" in cmd[4]


def test_collect_images_and_workflow_plan_include_tc_bpf_and_skopeo(tmp_path):
    from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
    from nika.release.catalog import collect_images_for_cases
    from scripts.release_admission.plan import build_workflow_plan

    direct_imgs = collect_images_for_cases(
        [
            {"scenario": "k8s_lab", "failure": "healthy"},
            {
                "scenario": "dc_clos",
                "topo_size": "s",
                "failure": "device_forwarding_packet_corruption",
            },
        ]
    )
    assert nika_image("skopeo") in direct_imgs
    assert nika_image("tc-bpf") in direct_imgs

    cand = tmp_path / "benchmark/candidates/0.3.0"
    cand.mkdir(parents=True)
    row_yaml = (
        "cases:\n"
        "  - scenario: enterprise_branch\n"
        "    topo_size: m\n"
        "    failure: link_packet_corruption\n"
        "    inject:\n"
        "      host_name: br1_edge\n"
        "      intf_name: eth0\n"
    )
    (cand / "dev.yaml").write_text(row_yaml, encoding="utf-8")
    (cand / "test.yaml").write_text("cases: []\n", encoding="utf-8")
    plan = build_workflow_plan(
        candidate_rel="benchmark/candidates/0.3.0",
        repo=tmp_path,
        event="workflow_dispatch",
        requested_mode="full",
    )
    assert nika_image("tc-bpf") in plan["local_images"].split()


def test_helper_images_recorded_in_provenance_satisfy_receipt(monkeypatch):
    from types import SimpleNamespace

    from nika.net_env.utils.kathara.docker_files.docker_images import (
        docker_image_ref,
        nika_image,
    )
    from scripts.release_admission.provenance import (
        AdmissionProvenance,
        case_helper_images,
        record_helper_images,
        record_image_ids,
    )

    k8s_row = {"scenario": "k8s_lab", "failure": "healthy"}
    bpf_row = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "failure": "device_forwarding_packet_corruption",
    }
    skopeo_ref = docker_image_ref(nika_image("skopeo"))
    bpf_ref = docker_image_ref(nika_image("tc-bpf"))
    assert skopeo_ref in case_helper_images(k8s_row)
    assert bpf_ref in case_helper_images(bpf_row)

    digests = {
        skopeo_ref: "sha256:" + "a" * 64,
        bpf_ref: "sha256:" + "b" * 64,
    }

    class FakeImages:
        def get(self, ref: str):
            return SimpleNamespace(id=digests[ref], attrs={"RepoDigests": []})

    monkeypatch.setattr(
        "nika.runtime.shared.containers.docker_client",
        lambda: SimpleNamespace(images=FakeImages()),
    )
    prov = AdmissionProvenance(
        git_commit="a" * 40,
        git_dirty=False,
        started_at="2026-12-28T00:00:00+00:00",
        completed_at="2026-12-28T00:01:00+00:00",
        session_id="sid-helper",
        images={},
    )
    record_helper_images(
        prov, (*case_helper_images(k8s_row), *case_helper_images(bpf_row))
    )
    merged: dict[str, str] = {}
    record_image_ids(prov, merged)
    assert merged[skopeo_ref] == digests[skopeo_ref]
    assert merged[bpf_ref] == digests[bpf_ref]
