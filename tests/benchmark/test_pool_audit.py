from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from nika.failures.rca import canonical_root_causes
from nika.failures.rca.inventory import load_offline_net_env
from nika.failures.rca.materialize import ground_truth_for_case
from nika.release.candidate_context import (
    collapse_candidates,
    pool_context_key,
)
from nika.release.load_config import load_candidate_catalog
from nika.workflows.benchmark.pool_audit import audit_candidate_pool
from nika.workflows.benchmark.select_catalog import write_selected_catalog

pytestmark = pytest.mark.contract


def _link_down_case(host_name: str, intf_name: str = "eth0") -> dict:
    net_env = load_offline_net_env("dc_clos", "s")
    inject = {"host_name": host_name, "intf_name": intf_name}
    truth = ground_truth_for_case(
        failure="link_down",
        params=inject,
        scenario="dc_clos",
        topo_size="s",
        net_env=net_env,
    )
    return {
        "topo_size": "s",
        "inject": inject,
        "root_causes": canonical_root_causes(truth.root_causes),
    }


def _write_mini_catalog(tmp_path: Path) -> Path:
    pool_dir = tmp_path / "pool"
    candidate = pool_dir / "dc_clos" / "link_down.yaml"
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_text(
        yaml.safe_dump(
            {
                "scenario": {"name": "dc_clos"},
                "failure": {
                    "fault_type": "link_down",
                    "cases": [
                        _link_down_case("client_1_1"),
                        _link_down_case("spine_1", "eth2"),
                    ],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    healthy = pool_dir / "dc_clos" / "healthy.yaml"
    healthy.write_text(
        yaml.safe_dump(
            {
                "scenario": {"name": "dc_clos"},
                "healthy": {"variants": [{"topo_size": "s"}]},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return pool_dir


def test_collapse_candidates_keeps_one_per_context(tmp_path: Path) -> None:
    pool_dir = _write_mini_catalog(tmp_path)
    rows = load_candidate_catalog(pool_dir)
    collapsed = collapse_candidates(rows)
    failure_rows = [row for row in collapsed if row["failure"] == "link_down"]
    assert len(failure_rows) == 1
    assert (
        len({pool_context_key(row) for row in rows if row["failure"] == "link_down"})
        == 1
    )
    assert collapsed == collapse_candidates(list(reversed(rows)))
    assert {
        row["inject"]["host_name"]
        for seed in range(16)
        for row in collapse_candidates(rows, seed=seed)
        if row["failure"] == "link_down"
    } == {"client_1_1", "spine_1"}


def test_audit_mini_catalog_passes(tmp_path: Path) -> None:
    pool_dir = _write_mini_catalog(tmp_path)
    report, candidates = audit_candidate_pool(str(pool_dir))
    assert report["summary"]["total_rows"] == 3
    assert report["summary"]["collapsed_contexts"] == len(candidates) == 2
    assert report["eligible_for_selection"] is True


def test_extra_originated_prefix_does_not_weight_the_device_draw() -> None:
    def case(node, prefix):
        return {
            "scenario": "isp_abilene",
            "failure": "bgp_missing_route_advertisement",
            "inject": {"host_name": node, "prefix": prefix},
            "root_causes": [{"resource": {"kind": "node", "node": node}}],
        }

    rows = [case("a", "192.0.2.0/24"), case("b", "198.51.100.0/24")]
    extra_prefix = case("a", "203.0.113.0/24")
    for seed in range(16):
        (original,) = collapse_candidates(rows, seed=seed)
        (expanded,) = collapse_candidates([*rows, extra_prefix], seed=seed)
        assert original["inject"]["host_name"] == expanded["inject"]["host_name"]


def test_selection_rejects_unsafe_output_and_invalid_input_even_without_audit(tmp_path):
    pool = _write_mini_catalog(tmp_path)
    source = pool / "dc_clos/link_down.yaml"
    original = source.read_bytes()
    output = tmp_path / "selected.yaml"
    output.symlink_to(source)
    alias = tmp_path / "alias"
    alias.symlink_to(pool / "dc_clos")
    for path in (source, pool / "selected.yaml", output, alias / source.name):
        with pytest.raises(ValueError, match="output file"):
            write_selected_catalog(pool=pool, output=path, skip_audit=True)
    assert source.read_bytes() == original
    assert not (pool / "selected.yaml").exists()
    output.unlink()
    write_selected_catalog(pool=pool, output=output, skip_audit=True)
    saved = output.read_bytes()
    assert len(yaml.safe_load(saved)["cases"]) == 2

    data = yaml.safe_load(original)
    del data["failure"]["cases"][0]["root_causes"][0]["resource"]
    source.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match=r"Failure case 0 .*link_down.yaml.*resource"):
        write_selected_catalog(pool=pool, output=output, skip_audit=True)
    source.unlink()
    with pytest.raises(ValueError, match="No fault candidates"):
        write_selected_catalog(pool=pool, output=output, skip_audit=True)
    assert output.read_bytes() == saved
