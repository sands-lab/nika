"""Injected artifacts must not name the tool or leave pre-fault copies on nodes."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.support.net_env import NODE_TOOL_MARKER

pytestmark = pytest.mark.contract

SRC = Path(__file__).resolve().parents[3] / "src" / "nika"
FAILURES = SRC / "failures"
PLATFORMS = SRC / "platforms"

# The cache location in error messages stays on the host.
_HOST_SIDE = {
    SRC / "net_env/utils/k8s_workload_cache.py",
}


def _node_markers(path: Path):
    # Parse literals so adjacent strings and escapes cannot hide a path.
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for match in NODE_TOOL_MARKER.finditer(node.value):
                yield f"{path.relative_to(SRC)}:{node.lineno}", match[0]


def test_failure_artifact_paths_do_not_name_the_tool() -> None:
    # The image ships runtime tools under /opt/nika.
    offenders = [
        (where, marker)
        for root in (FAILURES, PLATFORMS)
        for path in root.rglob("*.py")
        for where, marker in _node_markers(path)
        if marker != "/opt/nika"
    ]
    assert not offenders


def test_lab_and_service_node_paths_do_not_name_the_tool() -> None:
    offenders = [
        hit
        for root in (SRC / "net_env", SRC / "service")
        for path in root.rglob("*.py")
        if path not in _HOST_SIDE
        for hit in _node_markers(path)
    ]
    assert not offenders


def test_frr_config_is_saved_only_through_the_shared_helper() -> None:
    # A bare ``write memory`` leaves frr.conf.sav, which diffs to the fault.
    offenders = [
        str(path.relative_to(SRC))
        for root in (FAILURES, PLATFORMS)
        for path in root.rglob("*.py")
        if path != PLATFORMS / "frr/common.py" and "write memory" in path.read_text()
    ]
    assert not offenders
