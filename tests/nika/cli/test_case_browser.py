"""User-facing case discovery, keyboard navigation, and portable YAML exports."""

import json
from pathlib import Path

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from typer.testing import CliRunner

from nika.cli.main import app
from nika.cli.prompts import choose
from nika.config import BENCHMARK_DIR
from nika.release.load_config import load_benchmark_input
from nika.task_identity import task_id_for_row

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ("SECOND\r", "b"),
        ("\x1b[B\r", "b"),
        ("\x1b", None),
    ],
)
def test_searchable_choices(keys: str, expected: str | None) -> None:
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text(keys)
            assert (
                choose("Choose", [("a", "First preset"), ("b", "Second preset")])
                == expected
            )


def test_choice_cancel() -> None:
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text("\x03")
            with pytest.raises(KeyboardInterrupt):
                choose("Choose", [("a", "First preset")])


def test_task_id_lookup_skips_unrelated_files_and_generation(tmp_path, monkeypatch):
    from nika.workflows import case

    def fail(*args, **kwargs):
        pytest.fail("a catalog hit must not trigger generation")

    monkeypatch.setattr(
        "nika.workflows.benchmark.generate.iter_failure_case_specs", fail
    )
    monkeypatch.setattr("nika.workflows.benchmark.generate.build_failure_cases", fail)
    monkeypatch.setattr(case, "BENCHMARK_POOL_DIR", tmp_path)
    for env, failure in (
        ("dc_clos", "host_missing_ip"),
        ("isp_abilene_ebgp_rpki", "link_down"),
    ):
        source = BENCHMARK_DIR / "working" / "pool" / env / f"{failure}.yaml"
        row = case.load_example_cases(source)[0]
        directory = tmp_path / env
        directory.mkdir()
        (directory / source.name).write_bytes(source.read_bytes())
        (directory / "unrelated.yaml").write_text("broken: [")
        key = task_id_for_row(row)
        assert case.load_example_cases(task_id=key) == [row]
        assert case.load_example_cases(tmp_path, task_id=key + "__t02") == [row]


def test_case_export_preserves_task_identity_and_ground_truth(tmp_path: Path) -> None:
    runner = CliRunner()
    catalog = BENCHMARK_DIR / "working" / "pool" / "dc_clos" / "host_missing_ip.yaml"
    listing = runner.invoke(
        app,
        [
            "case",
            "browse",
            "--catalog",
            str(catalog),
            "--env",
            "dc_clos",
            "--failure",
            "host_missing_ip",
            "--json",
        ],
    )
    assert listing.exit_code == 0, listing.output
    entries = json.loads(listing.output)
    assert {
        (row["topo_size"], row.get("backend"), row.get("device_profile"))
        for row in entries
    } == {
        ("s", None, None),
        ("s", None, "iosxr"),
        ("s", None, "routeros"),
        ("s", "containerlab", "sonic"),
        ("m", None, None),
        ("m", "containerlab", "sonic"),
        ("l", None, None),
        ("l", "containerlab", "sonic"),
    }
    assert all(row["e2e_verification"] == "not_recorded" for row in entries)
    row = entries[0]
    output = tmp_path / "case with spaces.yaml"
    args = [
        "case",
        "browse",
        "--catalog",
        str(catalog),
        "--task-id",
        row["task_id"],
        "--output",
        str(output),
    ]
    exported = runner.invoke(app, args)
    assert exported.exit_code == 0, exported.output
    reloaded = load_benchmark_input(output)
    assert len(reloaded) == 1
    assert task_id_for_row(reloaded[0]) == row["task_id"]
    assert reloaded[0]["inject"] == row["inject"]
    assert reloaded[0]["root_causes"] == row["root_causes"]
    original = output.read_bytes()
    duplicate = runner.invoke(app, args)
    assert duplicate.exit_code != 0
    assert output.read_bytes() == original


def test_noninteractive_browse_requires_selection() -> None:
    catalog = BENCHMARK_DIR / "working" / "pool" / "dc_clos" / "host_missing_ip.yaml"
    result = CliRunner().invoke(app, ["case", "browse", "--catalog", str(catalog)])
    assert result.exit_code != 0
    assert "--json" in result.output
    assert "--task-id" in result.output


def test_case_run_rejects_empty_task_id_before_loading_catalog(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app, ["case", "run", "", "--catalog", str(tmp_path / "unused.yaml")]
    )
    assert result.exit_code == 2
    assert "Task id must be a non-empty string" in result.output


def test_incompatible_case_is_not_offered(tmp_path: Path) -> None:
    catalog = tmp_path / "cases.yaml"
    catalog.write_text(
        "cases:\n- scenario: dc_clos\n  topo_size: s\n  failure: k8s_coredns_isolated\n  inject:\n    host_name: client_1_1\n"
    )
    result = CliRunner().invoke(
        app, ["case", "browse", "--catalog", str(catalog), "--json"]
    )
    assert result.exit_code != 0
    assert "No matching" in result.output


def test_conflicting_preset_ids_are_rejected_before_selection(tmp_path):
    task = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "failure": "host_missing_ip",
        "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
    }
    catalog = tmp_path / "presets.yaml"
    other = {
        **task,
        "root_causes": [
            {
                "fault_type": "host_missing_ip",
                "resource": {"kind": "node", "node": "client_1_2"},
            }
        ],
    }
    catalog.write_text(json.dumps({"cases": [task, other]}))
    for options in ([], ["--task-id", task_id_for_row(task)]):
        result = CliRunner().invoke(
            app, ["case", "browse", "--catalog", str(catalog), "--json", *options]
        )
        assert result.exit_code == 2 and "Duplicate task_id" in result.output


@pytest.mark.parametrize("command", ["browse", "run"])
def test_malformed_catalog_reports_cli_error(tmp_path: Path, command: str) -> None:
    catalog = tmp_path / "broken.yaml"
    catalog.write_text("cases: [\n", encoding="utf-8")
    args = ["case", command]
    if command == "run":
        args.append("invalid-task")
    result = CliRunner().invoke(app, [*args, "--catalog", str(catalog)])
    assert result.exit_code == 2, result.output
    assert "Invalid value" in result.output


def test_experimental_cases_outside_pool_can_be_discovered_and_exported(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "case",
            "browse",
            "--env",
            "iosxr_simple_bgp",
            "--failure",
            "bgp_asn_misconfig",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    entries = json.loads(result.output)
    assert {row["inject"]["host_name"] for row in entries} == {"router1", "router2"}
    assert all(
        row["experimental"] and row["case_source"] == "generated" for row in entries
    )
    row = entries[0]
    assert row["task_label"] == "iosxr_simple_bgp_bgp_asn_misconfig"
    output = tmp_path / "experimental.yaml"
    exported = runner.invoke(
        app, ["case", "browse", "--task-id", row["task_id"], "--output", str(output)]
    )
    assert exported.exit_code == 0, exported.output
    assert "experimental" in exported.output
    reloaded = load_benchmark_input(output)[0]
    assert task_id_for_row(reloaded) == row["task_id"]
    assert reloaded["root_causes"] == row["root_causes"]


def test_interactive_discovery_loads_only_the_chosen_pair(monkeypatch, capsys):
    from nika.cli.commands import case

    # Visit an empty pair, return to the failure menu, then choose a valid pair.
    selections = iter(["iosxr_simple_bgp", "empty", "bgp_asn_misconfig", "commands"])
    events = []

    def choose(title, choices, **kwargs):
        value = next(selections)
        assert value in dict(choices)
        events.append(value)
        return value

    def load_rows(*, env, failure):
        assert (env, failure) == (events[0], events[-1])
        if failure == "empty":
            return []
        return [
            {
                "scenario": env,
                "failure": failure,
                "inject": {"host_name": "router1"},
                "task_id": "chosen",
            }
        ]

    monkeypatch.setattr(case, "load_example_cases", load_rows)
    monkeypatch.setattr(
        case,
        "discover_case_failures",
        lambda **kw: {kw["env"]: {"bgp_asn_misconfig", "empty"}},
    )
    monkeypatch.setattr("nika.cli.prompts.choose", choose)
    monkeypatch.setattr(case.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(case.sys.stdout, "isatty", lambda: True)
    case.case_browse(
        env=None,
        failure=None,
        catalog=None,
        task_id=None,
        output=None,
        as_json=False,
        result_dir=None,
    )
    output = capsys.readouterr().out
    assert "nika case run chosen" in output
    assert "No valid presets for iosxr_simple_bgp/empty" in output
