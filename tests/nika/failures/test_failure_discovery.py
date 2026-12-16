"""A frontend needs the full catalog even without any lab backend."""

import subprocess
import sys

import pytest

from nika.failures.registry import failure_names

pytestmark = pytest.mark.contract


def test_frontend_discovers_all_failures_without_lab_packages():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """import sys
sys.modules.update(docker=None, Kathara=None)
from nika.failures.registry import failure_classes
for name, failure in failure_classes().items():
    if failure.Params:
        failure.Params.model_json_schema()
    print(name)
""",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines() == failure_names()


def test_duplicate_failure_cannot_replace_a_registered_definition(tmp_path):
    (tmp_path / "duplicate.py").write_text(
        """from nika.failures.base import FailureDomain, Failure

class Duplicate(Failure):
    failure_domain = FailureDomain.LINK_INTERFACE
    root_cause_name = "link_down"
"""
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """import sys
from nika.failures import link_interface
link_interface.__path__.append(sys.argv[1])
import nika.failures.registry
""",
            str(tmp_path),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert "Duplicate failure ID 'link_down'" in result.stderr
    assert "Duplicate" in result.stderr and "LinkFailure" in result.stderr


def test_derived_compatible_columns_match_declared_capabilities():
    from nika.failures.support.compatible_columns import (
        LINUX_PMTU_COLUMNS,
        NON_K8S_HOST_COLUMNS,
    )

    assert LINUX_PMTU_COLUMNS == frozenset(
        {
            "dc_clos",
            "campus_lan",
            "enterprise_branch",
            "k8s_lab",
            "isp_abilene/isis",
            "isp_abilene/ospf",
            "isp_abilene/ibgp_rr",
            "isp_abilene_ebgp_rpki",
            "isp_geant_ebgp_rpki",
            "isp_abilene_ebgp_rtbh",
        }
    )
    assert NON_K8S_HOST_COLUMNS == frozenset(
        {
            "campus_lan",
            "dc_clos",
            "enterprise_branch",
            "p4_dc_fabric",
            "p4_dc_gateway",
            "sdn_l3_clos",
        }
    )
