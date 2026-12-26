"""Task layout, relative references, and portable benchmark materialization."""

import hashlib
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from nika.release.load_config import (
    frozen_catalog_row,
    load_benchmark_input,
    normalize_benchmark_row,
    snapshot_benchmark_document,
)
from nika.task_identity import (
    benchmark_row_fingerprint,
    task_id_for_row,
)
from nika.workflows.benchmark.migrate import migrate_benchmark_yaml

pytestmark = pytest.mark.contract


def _task():
    return {
        "scenario": "dc_clos",
        "topo_size": "s",
        "traffic": {"pattern": "incast", "incast_period_sec": 30},
        "schedule": {
            "agent_start": 0,
            "events": [
                {"traffic": "background", "at": 1},
                {
                    "failure": "link_down",
                    "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
                    "at": 5,
                    "duration": 5,
                },
            ],
        },
    }


def _write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


@pytest.mark.parametrize("layout", ["single", "inline", "referenced"])
def test_task_layout_preserves_traffic_schedule_and_identity(tmp_path, layout):
    raw = _task()
    path = tmp_path / "benchmark.yaml"
    if layout == "single":
        _write(path, raw)
    elif layout == "inline":
        _write(path, {"cases": [raw]})
    else:
        _write(tmp_path / "tasks" / "uplink.yaml", raw)
        _write(path, {"cases": ["tasks/uplink.yaml"]})
    loaded = load_benchmark_input(path)
    expected = normalize_benchmark_row(raw)
    assert loaded == [expected]
    assert benchmark_row_fingerprint(loaded[0]) == benchmark_row_fingerprint(expected)
    assert task_id_for_row(loaded[0]) == task_id_for_row(expected)


def test_references_resolve_from_the_benchmark_and_keep_order(tmp_path, monkeypatch):
    first = _task()
    second = {"scenario": "dc_clos", "topo_size": "s", "failure": "healthy"}
    third = deepcopy(first)
    third["schedule"]["agent_start"] = 6
    _write(tmp_path / "tasks" / "one.yaml", first)
    _write(tmp_path / "tasks" / "two.yaml", second)
    _write(tmp_path / "tasks" / "three.yaml", third)
    path = _write(
        tmp_path / "benchmark.yaml",
        {"cases": ["tasks/one.yaml", "tasks/two.yaml", "tasks/three.yaml"]},
    )
    monkeypatch.chdir(tmp_path.parent)
    assert load_benchmark_input(path) == [
        normalize_benchmark_row(row) for row in (first, second, third)
    ]


@pytest.mark.parametrize("layout", ["single", "referenced"])
def test_migration_materializes_a_portable_matrix_without_changing_sources(
    tmp_path, layout
):
    task = _write(tmp_path / "tasks" / "uplink.yaml", _task())
    path = (
        task
        if layout == "single"
        else _write(
            tmp_path / "benchmark.yaml", {"seed": 42, "cases": ["tasks/uplink.yaml"]}
        )
    )
    original = {p: p.read_text() for p in (path, task)}
    output = tmp_path / "materialized.yaml"
    report = migrate_benchmark_yaml(
        input_path=path, output_path=output, report_path=tmp_path / "report.yaml"
    )
    assert report["case_count"] == 1 and report["unresolved_count"] == 0
    materialized = yaml.safe_load(output.read_text())
    assert materialized["cases"][0]["schedule"]["events"][1]["root_causes"]
    assert materialized["seed"] == (42 if layout == "referenced" else None)
    assert benchmark_row_fingerprint(
        load_benchmark_input(output)[0]
    ) == benchmark_row_fingerprint(load_benchmark_input(path)[0])
    assert all(p.read_text() == text for p, text in original.items())


@pytest.mark.parametrize("task", [{"cases": ["another.yaml"]}, {"schedule": {}}])
def test_references_require_a_complete_task(tmp_path, task):
    _write(tmp_path / "tasks" / "incomplete.yaml", task)
    path = _write(tmp_path / "benchmark.yaml", {"cases": ["tasks/incomplete.yaml"]})
    with pytest.raises(ValueError, match="one complete task"):
        load_benchmark_input(path)


@pytest.mark.parametrize("references_first", [True, False])
def test_mixed_inline_tasks_and_references_are_rejected(tmp_path, references_first):
    cases = ["tasks/uplink.yaml", _task()]
    path = _write(
        tmp_path / "benchmark.yaml",
        {"cases": cases if references_first else cases[::-1]},
    )
    with pytest.raises(ValueError, match="mixed entries are unsupported"):
        load_benchmark_input(path)


@pytest.mark.parametrize("field", ["scenario", "traffic", "schedule", "topo_size"])
def test_benchmark_cannot_override_individual_tasks(tmp_path, field):
    for entry in ("task.yaml", _task()):
        path = _write(
            tmp_path / "benchmark.yaml", {field: _task()[field], "cases": [entry]}
        )
        with pytest.raises(ValueError, match=rf"Define task fields.*{field}"):
            load_benchmark_input(path)


def test_missing_referenced_file_reports_its_path(tmp_path):
    path = _write(tmp_path / "benchmark.yaml", {"cases": ["tasks/missing.yaml"]})
    with pytest.raises(FileNotFoundError, match="missing.yaml"):
        load_benchmark_input(path)


@pytest.mark.parametrize("entry", ["", None, 42])
def test_invalid_case_entries_fail_before_execution(tmp_path, entry):
    path = _write(tmp_path / "benchmark.yaml", {"cases": [entry]})
    with pytest.raises(ValueError):
        load_benchmark_input(path)


@pytest.mark.parametrize(
    "definition",
    [
        _task(),
        {"scenario": "min3clos", "failure": "healthy"},
        {"scenario": "k8s_lab", "failure": "healthy"},
        {"scenario": "isp_abilene_ebgp_rpki", "topo_size": "s", "failure": "healthy"},
        {
            "scenario": "campus_lan",
            "topo_size": "s",
            "failure": "healthy",
            "inject": {},
        },
        {
            "scenario": "dc_clos",
            "topo_size": "s",
            "failure": "link_down",
            "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
        },
    ],
)
def test_python_yaml_and_rollout_share_task_identity(tmp_path, definition):
    from nika.benchmark import Task
    from nika.rollout import RolloutRequest

    task = Task(**definition)
    payload = task.model_dump(mode="json")
    assert Task.model_validate_json(task.model_dump_json()) == task
    request = RolloutRequest(request_id="test", task=task, run_config={})
    assert request.model_dump(mode="json")["task"] == payload
    (row,) = load_benchmark_input(_write(tmp_path / "task.yaml", payload))
    assert row == task.to_row() == normalize_benchmark_row(definition)
    if task.failure == "healthy":
        assert row["failure"] == "healthy"
        assert row["inject"] == {} and row["root_causes"] == []
    assert row["topo_size"] == definition.get("topo_size", "")
    assert task.task_id == task_id_for_row(row)
    from nika.release.candidate_context import row_to_case

    assert normalize_benchmark_row(row_to_case(row)) == row


def test_distinct_task_and_agent_inputs():
    from nika.benchmark import Task

    with pytest.raises(ValueError, match="Unknown task fields"):
        Task(**_task(), agent="oracle")
    with pytest.raises(ValueError, match="schedule.events"):
        Task(**_task(), failure="healthy")


@pytest.mark.parametrize(
    "fields, message",
    [
        ({"scenario": "dc_clos_service"}, "dc_clos_service"),
        ({"scenario": "min3clos"}, "does not use topology sizes.*topo_size"),
        ({"topo_size": "xl"}, "Topology size"),
        (
            {"scenario": "ospf_enterprise_dhcp"},
            r"ospf_enterprise_dhcp.*not found in the pool",
        ),
        ({"workload": "service"}, "workload"),
        ({"inject": {"intf_name": "eth0"}}, "link_down"),
        ({"inject": {"host_name": ["pc1"], "intf_name": "eth0"}}, "scalar"),
        ({"inject": {"host_name": None, "intf_name": "eth0"}}, "scalar"),
        ({"failure": "healthy"}, "empty 'inject'"),
        ({"failure": "healthy", "inject": []}, "mapping"),
        ({"root_causes": {}}, "root_causes"),
        (
            {
                "failure": "healthy",
                "inject": {},
                "root_causes": [
                    {
                        "resource": {"kind": "node", "node": "pc1"},
                        "fault_type": "link_down",
                    }
                ],
            },
            "root_causes",
        ),
        (
            {"scenario": "isp_abilene", "failure": "healthy", "inject": {}},
            "explicit deploy options",
        ),
    ],
)
def test_invalid_task_fails_before_launch(fields, message):
    with pytest.raises(ValueError, match=message):
        normalize_benchmark_row(
            {
                "scenario": "dc_clos",
                "topo_size": "s",
                "failure": "link_down",
                "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
                **fields,
            }
        )


@pytest.mark.parametrize(
    "name",
    [
        "not_registered",
        "link_fragmentation_disabled",
        "frr_service_down",
        "host_vpn_membership_missing",
        "link_high_packet_corruption",
        "physical_link_corruption",
        "faulty_egress_interface",
    ],
)
def test_authored_tasks_require_registered_failure_names(name):
    from nika.task import Task

    with pytest.raises(ValueError, match=f"Unknown failure '{name}'"):
        Task(
            scenario="dc_clos",
            topo_size="s",
            failure=name,
            inject={"host_name": "spine_1"},
        )


def test_editing_exported_task_cannot_change_its_identity():
    from nika.benchmark import Task

    task = Task(
        scenario="dc_clos",
        topo_size="s",
        failures=["link_down", "link_flap"],
        inject={
            "link_down": {"host_name": "client_1_1", "intf_name": "eth0"},
            "link_flap": {"host_name": "client_1_2", "intf_name": "eth0"},
        },
    )
    identity = task.task_id
    task.to_row()["inject"]["link_down"]["intf_name"] = "eth1"
    assert Task.model_validate_json(task.model_dump_json()).task_id == identity
    payload = task.model_dump(mode="json")
    payload["inject"]["link_down"]["host_name"] = {"host": "pc1"}
    with pytest.raises(ValueError, match="scalar"):
        Task.model_validate(payload)


def test_validate_inject_values_rejects_booleans():
    from nika.task import validate_inject_values

    for bad in (True, False):
        with pytest.raises(ValueError, match="scalar"):
            validate_inject_values({"flag": bad}, "link_down")
    validate_inject_values({"host_name": "pc1", "delay_ms": 10, "loss": 0.5}, "link")


def test_schedule_keeps_its_published_id_and_rejects_runner_fields():
    raw = _task()
    del raw["traffic"]
    raw["schedule"] = {"events": raw["schedule"]["events"][1:]}
    for row in (normalize_benchmark_row(raw), frozen_catalog_row(raw)):
        assert task_id_for_row(row) == "dc_clos__link_down__s__h471c29d22d7f"
    from nika.task_identity import task_catalog_entry

    event = task_catalog_entry(row)["schedule"]["events"][0]
    assert event["problem"] == "link_down" and "failure" not in event
    with pytest.raises(ValueError, match="Unknown task fields"):
        normalize_benchmark_row({**raw, "agent": "mock"})


@pytest.mark.parametrize("failure", ["healthy", "link_down"])
def test_freeze_and_list_authored_failure(tmp_path, failure):
    from nika.release.catalog import load_release_from_dir
    from nika.release.freeze import freeze_release
    from nika.task_identity import task_catalog_entry

    raw = {"scenario": "dc_clos", "topo_size": "s", "failure": failure}
    if failure != "healthy":
        raw["inject"] = {"host_name": "client_1_1", "intf_name": "eth0"}
    path = _write(tmp_path / "task.yaml", raw)
    release = freeze_release(
        version="9.9.9", source_cases=path, out_dir=tmp_path / "9.9.9"
    )
    manifest = release.manifest
    manifest["engine"] = {"tag": "abcdef123456", "api": {"version": 1}}
    _write(release.cases_path, {"cases": [raw]})
    manifest["splits"]["dev"]["sha256"] = hashlib.sha256(
        release.cases_path.read_bytes()
    ).hexdigest()
    _write(release.root / "RELEASE.yaml", manifest)
    loaded = load_release_from_dir(release.root, split="dev")
    assert [task_catalog_entry(row) for row in loaded.cases] == [
        task_catalog_entry(row) for row in release.cases
    ]


@pytest.mark.parametrize(
    "conflict, message",
    [
        ({"failure": "healthy"}, "cannot be mixed"),
        ({"problems": ["healthy"]}, "conflicts"),
    ],
)
def test_conflicting_failure_fields_never_launch_a_different_task(conflict, message):
    row = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "problem": "link_down",
        "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
        **conflict,
    }
    with pytest.raises(ValueError, match="Unknown task fields"):
        normalize_benchmark_row(row)
    with pytest.raises(ValueError, match=message):
        frozen_catalog_row(row)


def test_authoring_rejects_catalog_and_ambiguous_incident_fields():
    raw = _task()
    event = raw["schedule"]["events"][-1]
    event["problem"] = event.pop("failure")
    with pytest.raises(ValueError, match="events.1.problem"):
        normalize_benchmark_row(raw)
    for fields, message in (
        ({"problem": "healthy"}, "Unknown task fields.*Rename problem to failure"),
        ({"problems": ["link_down"]}, "Unknown task fields"),
        ({"failures": ["link_down", "link_down"]}, "schedule.events"),
        ({"failure": "healthy", "failures": ["link_down"]}, "Declare either"),
    ):
        with pytest.raises(ValueError, match=message):
            normalize_benchmark_row({"scenario": "dc_clos", "topo_size": "s", **fields})


def test_pinning_preserves_implicit_isp_deployment_and_objectives(tmp_path):
    row = {
        "scenario": "isp_abilene_ebgp_rpki",
        "failure": "healthy",
        "slice": "healthy",
        "objectives": ["detection"],
    }
    path = _write(tmp_path / "dev.yaml", row)
    snapshot = yaml.safe_load(snapshot_benchmark_document(path, release="1.9.0"))
    frozen = frozen_catalog_row(snapshot["cases"][0])
    assert frozen == normalize_benchmark_row(row, release="1.9.0")
    assert frozen["objectives"] == ["detection"]
    assert task_id_for_row(frozen) == "isp_abilene_ebgp_rpki__healt__hd804f92641af"
