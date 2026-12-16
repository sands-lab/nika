from __future__ import annotations

import re
import sys

import pytest

# Device-visible paths and markers in Python literals and staged files.
NODE_TOOL_MARKER = re.compile(
    r"(?:/tmp|/var/tmp|/var/run|/var/lib|/run|/etc|/opt|/root|/home|/usr)/\S*nika[\w.-]*"
    r"|(?<![\w.])/nika[-_/\w]*|\[nika-|NIKA_STAGE",
    re.IGNORECASE,
)


def ready_node_count(output: str) -> int:
    ready = 0
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "Ready":
            ready += 1
    return ready


def assert_verify_success(result: dict) -> None:
    evidence = {
        "checks": result["checks"],
        "collection": result.get("details", {}).get("collection"),
    }
    assert result["verified"], evidence
    assert all(result["checks"].values()), evidence


# Unit scenario fixtures supply observations; the batch transport itself is
# exercised with a real shell in test_verify_collection.py.


@pytest.fixture
def stub_verify_collection(monkeypatch):
    import nika.probes.collection as probe_collection
    from nika.probes.collection import (
        CommandResult,
        VerifyCollection,
        collect_verify_commands,
    )
    from nika.runtime.base import LabRuntime

    def collect(runtime, commands, *, nodes=None):
        if isinstance(runtime, (LabRuntime, VerifyCollection)):
            return collect_verify_commands(runtime, commands, nodes=nodes)
        results = {}
        for command in commands:
            key = command.node, command.command
            if key not in results:
                output = runtime.exec(
                    command.node, command.command, timeout=command.timeout
                )
                error = output if output.startswith("[TIMEOUT]") else None
                results[key] = CommandResult(
                    output, 124 if error else 0, error, required=command.required
                )
        if nodes is None:
            nodes = (
                runtime.list_nodes()
                if hasattr(runtime, "list_nodes")
                else sorted({command.node for command in commands})
            )
        return VerifyCollection(results, nodes, 0)

    monkeypatch.setattr(probe_collection, "collect_verify_commands", collect)
    for name, module in list(sys.modules.items()):
        if (
            name.startswith(("nika.net_env.", "nika.probes."))
            and getattr(module, "collect_verify_commands", None)
            is collect_verify_commands
        ):
            monkeypatch.setattr(module, "collect_verify_commands", collect)


def target_topology(links):
    """Index fake ``(link, endpoints)`` rows the way an offline environment records them."""
    from nika.failures.rca.inventory import _TargetTopology

    by_endpoint: dict[str, list[tuple[str, ...]]] = {}
    for _, members in links:
        for endpoint in set(members):
            by_endpoint.setdefault(endpoint, []).append(members)
    return _TargetTopology(
        pairs=(),
        links=tuple(links),
        by_endpoint={key: tuple(value) for key, value in by_endpoint.items()},
    )
