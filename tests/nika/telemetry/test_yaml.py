"""Benchmark YAML selects telemetry kinds on a case row."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from nika.release.load_config import load_benchmark_yaml
from nika.run_config.loader import load_run_config

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("entry", ["nika.telemetry", "nika.agents.mcp_config"])
def test_telemetry_imports_in_a_fresh_process(entry, tmp_path):
    repo = Path(__file__).resolve().parents[3]
    code = (
        f"import importlib; importlib.import_module({entry!r}); "
        "from nika.telemetry import telemetry_for_session; "
        "assert telemetry_for_session({'scenario_params': "
        "{'telemetry': ['pingmesh']}}) == ('pingmesh',)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(repo / "src")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


_CASES = """\
cases:
  - scenario: sdn_l3_clos
    failure: healthy
    topo_size: s
    telemetry: [netflow, prometheus, syslog]
    inject: {}
  - scenario: p4_dc_fabric
    failure: healthy
    topo_size: s
    telemetry: [prometheus, syslog]
    inject: {}
  - scenario: p4_dc_gateway
    failure: healthy
    topo_size: s
    telemetry: [prometheus, syslog]
    inject: {}
  - scenario: dc_clos
    backend: containerlab
    device_profile: nokia_srlinux
    failure: healthy
    telemetry: [netflow, prometheus, syslog]
    inject: {}
  - scenario: dc_clos
    device_profile: iosxr
    failure: healthy
    telemetry: [prometheus, syslog]
    inject: {}
  - scenario: dc_clos
    device_profile: routeros
    failure: healthy
    telemetry: [netflow, prometheus, syslog]
    inject: {}
"""


def test_case_yaml_keeps_telemetry_on_sdn_p4_and_containerlab(tmp_path: Path) -> None:
    path = tmp_path / "cases.yaml"
    path.write_text(_CASES)
    rows = {
        (row["scenario"], row.get("device_profile")): row
        for row in load_benchmark_yaml(path)
    }
    assert rows[("sdn_l3_clos", None)]["telemetry"] == [
        "netflow",
        "prometheus",
        "syslog",
    ]
    assert rows[("p4_dc_fabric", None)]["telemetry"] == ["prometheus", "syslog"]
    assert rows[("p4_dc_gateway", None)]["telemetry"] == ["prometheus", "syslog"]
    assert rows[("dc_clos", "nokia_srlinux")]["telemetry"] == [
        "netflow",
        "prometheus",
        "syslog",
    ]
    assert rows[("dc_clos", "iosxr")]["telemetry"] == ["prometheus", "syslog"]
    assert rows[("dc_clos", "routeros")]["telemetry"] == [
        "netflow",
        "prometheus",
        "syslog",
    ]


def test_run_config_warns_and_ignores_deprecated_telemetry_section(
    tmp_path: Path,
) -> None:
    path = tmp_path / "nika.yaml"
    path.write_text("nika:\n  telemetry:\n    subnet: 172.26.0.0/16\n")
    with pytest.warns(UserWarning, match=r"nika\.telemetry"):
        load_run_config(path)
