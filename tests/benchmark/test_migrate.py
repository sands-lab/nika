from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from nika.failures.rca import UnresolvedRootCauseError
from nika.workflows.benchmark.migrate import migrate_benchmark_yaml

pytestmark = pytest.mark.contract


def _write_yaml(path: Path, payload: dict) -> None:
    path.write_text(yaml.dump(payload, sort_keys=False), encoding="utf-8")


def test_migration_only_replaces_output_after_success_or_explicit_opt_in(tmp_path):
    src, task, out, report = (
        tmp_path / name
        for name in ("matrix.yaml", "task.yaml", "out.yaml", "report.yaml")
    )
    args = dict(input_path=src, output_path=out, report_path=report)
    _write_yaml(src, {"selection": {"seed": 42}, "cases": [task.name]})
    row = {
        "scenario": "simple_bgp",
        "failure": "link_down",
        "inject": {"host_name": "pc1", "intf_name": "eth0"},
    }
    _write_yaml(task, row)
    result = migrate_benchmark_yaml(**args)
    assert result["unresolved_count"] == 0
    original = out.read_bytes()
    document = yaml.safe_load(original)
    assert document["seed"] == 42
    assert document["cases"][0]["root_causes"] == [
        {
            "fault_type": "link_down",
            "resource": {"kind": "link", "name": "pc1:eth0--router1:eth1"},
        }
    ]
    _write_yaml(task, dict(row, failure="not_a_fault"))
    with pytest.raises(UnresolvedRootCauseError):
        migrate_benchmark_yaml(**args)
    assert out.read_bytes() == original
    dumped = yaml.safe_load(report.read_bytes())
    assert dumped["unresolved_count"] == 1
    assert dumped["unresolved"][0]["failure"] == "not_a_fault"
    assert migrate_benchmark_yaml(**args, allow_unresolved=True) == dumped
    assert (
        yaml.safe_load(out.read_bytes())["cases"][0]["root_causes_status"]
        == "unresolved"
    )


def test_migration_rejects_collisions_before_writing(tmp_path):
    src, task, out, alias = (
        tmp_path / name for name in ("matrix.yaml", "task.yaml", "out.yaml", "alias")
    )
    _write_yaml(src, {"cases": [task.name]})
    _write_yaml(task, {"scenario": "simple_bgp", "failure": "healthy"})
    alias.symlink_to(task)
    before = [f.read_bytes() for f in (src, task)]
    for target, report in [(out, out), (out, src), (out, alias), (task, out)]:
        with pytest.raises(ValueError, match="separate path|referenced task"):
            migrate_benchmark_yaml(
                input_path=src, output_path=target, report_path=report
            )
        assert not out.exists() and alias.is_symlink()
        assert [f.read_bytes() for f in (src, task)] == before


@pytest.mark.parametrize(
    "fields, message",
    [
        ({"failure": "healthy", "failures": ["link_down"]}, "Declare either"),
        ({"problem": "link_down"}, "requires failure"),
    ],
)
def test_invalid_task_is_neither_migrated_nor_frozen(tmp_path, fields, message):
    from nika.release.freeze import freeze_release

    source = tmp_path / "source.yaml"
    destination = tmp_path / "result"
    row = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "inject": {"host_name": "client_1_1", "intf_name": "eth0"},
        **fields,
    }
    _write_yaml(source, {"cases": [row]})
    with pytest.raises(ValueError, match=message):
        migrate_benchmark_yaml(
            input_path=source,
            output_path=destination,
            report_path=tmp_path / "report.yaml",
            allow_unresolved=True,
        )
    assert not destination.exists()
    with pytest.raises(ValueError, match="Unknown task fields|Declare either"):
        freeze_release(version="candidate", source_cases=source, out_dir=destination)
    assert not destination.exists()
