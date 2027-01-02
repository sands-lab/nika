"""Benchmark contract: what an agent can read in a lab does not name NIKA.

Agents read the task brief and inspect devices with shell tools. Neither the
brief nor the files NIKA puts on devices (startup scripts, configs, manifests,
image contents) may name the benchmark. Image names, Docker labels, and build
arguments stay on the host and are not checked.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from nika.net_env.net_env_pool import (
    get_net_env_instance,
    list_all_net_envs,
    scenario_requires_topo_size,
)
from nika.telemetry import management, pingmesh
from tests.support.net_env import NODE_TOOL_MARKER

pytestmark = pytest.mark.contract

# Match benchmark identifiers, including NikaAgent and nika-prefixed paths,
# while preserving real topology names such as Thessalonika and Carnikava.
_HOST_NAME = re.compile(r"(?<![a-z])nika", re.IGNORECASE)
_NET_ENV = Path(__file__).resolve().parents[3] / "src" / "nika" / "net_env"
# Dockerfile lines that never reach the image filesystem.
_HOST_ONLY_DOCKERFILE_LINE = re.compile(r"^\s*(#|FROM |ARG |LABEL )")


def test_device_files_do_not_name_the_host() -> None:
    leaks = []
    topologies = _NET_ENV.parent / "topology/data"
    # This solver input is uploaded to a development container only.
    solver = _NET_ENV / "synthesis/netcomplete_adapter.py2"
    for root in (_NET_ENV, _NET_ENV.parent / "service"):
        for path in root.rglob("*"):
            if path.suffix in {".py", ".pyc"} or not path.is_file():
                continue
            # Agent instruction files describe the code and never reach a node.
            if path.name in {"AGENTS.md", "CLAUDE.md"}:
                continue
            script = path.suffix in {".startup", ".sh", ".conf"}
            device = (
                root == _NET_ENV
                and path != solver
                and not path.is_relative_to(topologies)
            )
            if not (script or device):
                continue
            text = path.read_text(
                encoding="utf-8", errors="strict" if script else "replace"
            )
            if text.isascii() and "nika" not in text.lower():
                continue
            # Check command paths even on lines that also select an image.
            if script and NODE_TOOL_MARKER.search(text):
                leaks.append(path)
            elif device:
                lines = text.splitlines()
                if path.name == "lab.conf":
                    lines = [line for line in lines if "[image]=" not in line]
                if path.name.startswith("Dockerfile"):
                    lines = [
                        line
                        for line in lines
                        if not _HOST_ONLY_DOCKERFILE_LINE.match(line)
                    ]
                if any(_HOST_NAME.search(line) for line in lines):
                    leaks.append(path)
    assert not leaks


def test_telemetry_device_side_does_not_name_the_host() -> None:
    net_env = get_net_env_instance("dc_clos", backend="kathara", topo_size="s")
    kinds = tuple(management.KINDS)
    plan = management.attach(net_env, kinds)
    collector, prefixlen, addresses = management.address_plan(
        plan["subnet"], list(plan["devices"])
    )
    device_side = [
        net_env.lab.fs.readtext(f"{node}.startup")
        for node in (management.TELEMETRY_SWITCH, management.TELEMETRY_COLLECTOR)
    ]
    device_side += [management.SCRIPT, management.LOG]
    for name, device in plan["devices"].items():
        device = {**device, "probe_address": "10.0.0.1"}
        device_side += management.setup_lines(
            mgmt_iface=device["mgmt_iface"],
            address=addresses[name],
            prefixlen=prefixlen,
            collector=collector,
        )
        for kind in management.KINDS.values():
            for version in ("", "ovs-3.1.0", "1.5.0+p4"):
                files = kind.device_files(
                    device, addresses[name], collector, version=version
                )
                device_side += [*files, *files.values()]
                device_side += kind.device_lines(
                    device, addresses[name], version=version
                )
    for kind in management.KINDS.values():
        files = kind.collector_files({} if kind is pingmesh else addresses)
        device_side += [*files, *files.values(), *kind.collector_lines()]
    assert [text for text in device_side if _HOST_NAME.search(text)] == []


_ISP_FIELDS = (
    "Network Description:",
    "PCs:",
    "Routers (",
    "Topology:",
    "SNDlib topology:",
    "IGP:",
    "constant_metric:",
    "BGP mode:",
    "device_profile:",
    "Inventory nodes:",
    "Edge stubs:",
)


@pytest.mark.parametrize(
    ("scenario", "backend"),
    [
        (name, backend)
        for name, spec in sorted(list_all_net_envs().items())
        for backend in spec.supported_backends
    ],
)
def test_agent_brief(scenario, backend, monkeypatch):
    """Check the agent-visible contract on one offline build per deployment."""
    isp = scenario.startswith("isp_")
    if isp and backend == "containerlab":
        monkeypatch.setattr(
            "nika.net_env.utils.containerlab.mgmt_subnet._docker_subnets",
            lambda: pytest.fail("Offline ISP inventory queried Docker"),
        )
    size = {"topo_size": "s"} if scenario_requires_topo_size(scenario) else {}
    env = get_net_env_instance(scenario, backend=backend, **size)
    info = env.get_info()
    assert not _HOST_NAME.search(info)
    if scenario == "min3clos" and backend == "containerlab":
        assert "leaf1" in info and "Topology:" in info
    if not isp:
        return
    missing = [key for key in _ISP_FIELDS if key not in info]
    assert not missing, f"{scenario}/{backend} missing {missing}"
    assert env.inventory["link_count"] + len(env.inventory.get("hosts") or []) > 0
    # Topology line must list endpoint pairs, not counts only.
    topo_section = info.split("Topology:", 1)[1]
    assert "(" in topo_section and ")" in topo_section
    if backend == "containerlab":
        assert [
            link.endpoints for link in env.get_lab_spec().links
        ] == env.get_topology()
        assert "Routers (Nokia SR Linux):" in info
        assert "device_profile: nokia_srlinux" in info
    else:
        assert "Routers (FRRRouting):" in info
        assert "device_profile: frr" in info
