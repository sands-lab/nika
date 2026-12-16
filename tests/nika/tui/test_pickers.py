"""Unit tests for TUI parameter pickers and registry sourcing."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nika.agents.registry import BUILTIN_AGENTS
from nika.tui import pickers
from nika.tui.pickers import resolve_param_provider

pytestmark = pytest.mark.unit


class _RecordingHost:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[tuple[Any, str]], Any]] = []

    def pick(
        self,
        title: str,
        choices: list[tuple[Any, str]],
        current: Any = None,
        *,
        custom: bool = True,
        unset: bool = True,
    ) -> Any:
        self.calls.append((title, choices, current))
        return choices[0][0] if choices else None


def test_agent_type_picker_uses_registry_without_cli_command_import() -> None:
    host = _RecordingHost()
    form = SimpleNamespace(path=["agent", "run"], values={})
    param = SimpleNamespace(name="agent_type", multiple=False)

    provider = resolve_param_provider(host, form, param)  # type: ignore[arg-type]
    assert provider is not None
    picked = provider(form, param, "byo.langgraph")  # type: ignore[arg-type]

    expected = tuple(sorted(spec.id for spec in BUILTIN_AGENTS if spec.id != "mock"))
    assert len(host.calls) == 1
    title, choices, current = host.calls[0]
    assert title == "Agent type"
    assert choices == [(agent_id, agent_id) for agent_id in expected]
    assert current == "byo.langgraph"
    assert picked == expected[0]

    tree = ast.parse(Path(pickers.__file__).read_text(encoding="utf-8"))
    cli_command_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            cli_command_imports.extend(
                a.name for a in node.names if a.name.startswith("nika.cli.commands")
            )
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith("nika.cli.commands")
        ):
            cli_command_imports.append(node.module)
    assert cli_command_imports == []
