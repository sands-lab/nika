"""Containerlab runtime re-joins wires on reuse and keys inspect/destroy by name."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import ANY, patch

import pytest

from nika.runtime.containerlab.runtime import ContainerlabRuntime
from nika.runtime.containerlab.wires import write_wired_topology

pytestmark = pytest.mark.unit

_TOPO = """\
name: demo
topology:
  nodes:
    a: {}
    b: {}
  links:
    - endpoints: [a:eth1, b:eth1]
"""


def _runtime(tmp_path: Path) -> tuple[ContainerlabRuntime, list[tuple[str, str]]]:
    topo = tmp_path / "demo.clab.yml"
    topo.write_text(_TOPO, encoding="utf-8")
    _, wires = write_wired_topology(topo, "demo")
    return ContainerlabRuntime(lab_name="demo", topology_file=topo), wires


def test_deploy_rejoins_wires_from_wired_topology_when_lab_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, wires = _runtime(tmp_path)
    monkeypatch.setattr(runtime, "exists", lambda: True)
    monkeypatch.setattr(runtime, "_refresh_node_map", lambda: True)
    monkeypatch.setattr(
        runtime,
        "_run_clab",
        lambda *args: (_ for _ in ()).throw(AssertionError(args)),
    )
    with patch("nika.runtime.containerlab.wires.join_wires") as join:
        assert runtime.deploy() is False
    join.assert_called_once_with(wires, existing=ANY)
    assert join.call_args.kwargs["existing"].runtime is runtime


def test_inspect_and_destroy_key_by_lab_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, wires = _runtime(tmp_path)
    calls: list[tuple[str, ...]] = []

    def fake_clab(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(["clab", *args], 0, stdout="{}", stderr="")

    monkeypatch.setattr(runtime, "_run_clab", fake_clab)
    monkeypatch.setattr(
        "nika.runtime.shared.host_tc.HostTcController.cleanup_lab",
        lambda lab: None,
    )
    monkeypatch.setattr(
        "nika.runtime.shared.containers.remove_lab_helpers",
        lambda lab: None,
    )
    removed: list[str] = []
    monkeypatch.setattr(
        "nika.runtime.containerlab.wires.remove_leftover_wire_ends",
        lambda ends: removed.extend(ends) or list(ends),
    )
    assert runtime.inspect() == []
    runtime.destroy()
    assert calls[0][:3] == ("inspect", "--name", "demo")
    assert "-t" not in calls[0]
    assert calls[1][:3] == ("destroy", "--name", "demo")
    assert "-t" not in calls[1]
    assert set(removed) == {wires[0][0], wires[0][1]}


def test_exists_counts_only_running_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inspect by lab name lists stopped nodes; a lab with none running is absent."""
    from types import SimpleNamespace

    runtime, _ = _runtime(tmp_path)
    nodes = {
        "a": SimpleNamespace(status="exited"),
        "b": SimpleNamespace(status="exited"),
    }
    monkeypatch.setattr(runtime, "_inspect_node_map", lambda: dict(nodes))
    assert not runtime.exists()
    nodes["b"] = SimpleNamespace(status="running")
    assert runtime.exists()


def test_destroy_runs_clab_when_netns_dir_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mode-0700 /var/run/netns must not stop the lab from being destroyed."""
    from types import SimpleNamespace

    runtime, _ = _runtime(tmp_path)
    node = SimpleNamespace(name="clab-demo-a", id="c1", removed=False)
    node.remove = lambda **_: setattr(node, "removed", True)
    containers = SimpleNamespace(list=lambda **_: [] if node.removed else [node])
    monkeypatch.setattr(
        ContainerlabRuntime,
        "_docker",
        property(lambda self: SimpleNamespace(containers=containers)),
    )
    is_symlink = Path.is_symlink

    def unreadable_netns(path: Path) -> bool:
        if path.parent == Path("/var/run/netns"):
            raise PermissionError(13, "Permission denied", str(path))
        return is_symlink(path)

    monkeypatch.setattr(Path, "is_symlink", unreadable_netns)
    calls: list[tuple[str, ...]] = []

    def fake_clab(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(["clab", *args], 0, stdout="", stderr="")

    monkeypatch.setattr(runtime, "_run_clab", fake_clab)
    monkeypatch.setattr(
        "nika.runtime.shared.host_tc.HostTcController.cleanup_lab",
        lambda lab: None,
    )
    monkeypatch.setattr(
        "nika.runtime.shared.containers.remove_lab_helpers",
        lambda lab: None,
    )
    monkeypatch.setattr(
        "nika.runtime.containerlab.wires.remove_leftover_wire_ends",
        lambda ends: [],
    )
    runtime.destroy()
    assert calls[0][:3] == ("destroy", "--name", "demo")
    assert not runtime.has_leftover_resources()
