"""Benchmark contract: nothing NIKA copies into an agent sandbox names NIKA.

The host copies the ``agent`` package, the e2b tunnel relay, and the frozen
requirement sets into every agent workspace. Agents must not be able to tell
which benchmark runs them, so none of these files may contain the word, and
the agent package must not import host code. In the other direction, the host
imports only the agent runtime contract.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

import agent
import nika
from nika.agents.sandbox import tunnel_relay
from nika.agents.sandbox.wheels import REQUIREMENTS_DIR

pytestmark = pytest.mark.contract

_HOST_NAME = re.compile(rb"nika", re.IGNORECASE)


def _sandbox_files() -> list[Path]:
    package = Path(agent.__file__).resolve().parent
    files = [
        path
        for path in package.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]
    files.append(Path(tunnel_relay.__file__).resolve())
    files.extend(REQUIREMENTS_DIR.glob("*.txt"))
    return files


def test_sandbox_files_do_not_name_the_host() -> None:
    root = Path(agent.__file__).resolve().parents[1]
    leaks = [
        str(path.relative_to(root.parent))
        for path in _sandbox_files()
        if _HOST_NAME.search(path.name.encode()) or _HOST_NAME.search(path.read_bytes())
    ]
    assert leaks == []


# Agent modules the host may import: the runtime contract, and the package
# itself to locate and copy it. The mock and oracle agents stored under
# ``src/nika`` also build on the agent base class and its trace logger.
_HOST_IMPORTS = {
    "agent",
    "agent.protocols",
    "agent.runtime.contract",
    "agent.runtime.task",
}
_IN_TREE_AGENT_IMPORTS = {"agent.base", "agent.utils.loggers"}
_IN_TREE_AGENT_DIRS = ("agents/mock/", "agents/oracle/")


def _agent_imports(path: Path) -> set[str]:
    source = path.read_text(encoding="utf-8")
    # Non-ASCII identifiers can normalize to ASCII during parsing.
    if "agent" not in source and source.isascii():
        return set()
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "agent":
                modules.update(f"agent.{alias.name}" for alias in node.names)
            else:
                modules.add(node.module)
    return {m for m in modules if m == "agent" or m.startswith("agent.")}


def test_host_imports_only_the_agent_runtime_contract() -> None:
    root = Path(nika.__file__).resolve().parent
    violations = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        allowed = set(_HOST_IMPORTS)
        if relative.startswith(_IN_TREE_AGENT_DIRS):
            allowed |= _IN_TREE_AGENT_IMPORTS
        violations.extend(
            f"{relative}: {module}" for module in sorted(_agent_imports(path) - allowed)
        )
    assert violations == []
