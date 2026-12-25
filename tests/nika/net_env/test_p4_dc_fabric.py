"""Unit tests for p4_dc_fabric topology model and forwarding intent."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nika.failures.forwarding_encapsulation_policy.p4_runtime_helpers import (
    _BLACKHOLE_P4,
)
from nika.mcp.registry import select_diagnosis_servers
from nika.net_env.net_env_pool import list_all_net_envs
from nika.net_env.p4_dc_fabric.fabric_manager.intent import (
    build_forwarding_intent,
)
from nika.net_env.p4_dc_fabric.topology_model import (
    VIRTUAL_ROUTER_MAC,
    build_clos_fabric_model,
)
from nika.net_env.p4_dc_gateway import apply as gateway_apply
from nika.net_env.utils.kathara import p4_fabric
from nika.net_env.utils.kathara.p4_fabric import (
    _COMPILE_OK,
    SWITCH_IMAGE,
    compile_pipeline_cmd,
    compile_pipeline_on_switch,
)
from tests.support.prerequisites import docker_image_available


@pytest.mark.unit
def test_wait_for_grpc_matches_the_name_linux_keeps() -> None:
    """``pgrep -x`` sees 15 characters of a name and only warns about longer ones."""
    model = build_clos_fabric_model("s")
    seen: list[str] = []
    stopped: set[str] = set()

    def pgrep(name: str, command: str, **_kwargs) -> str:
        seen.append(name)
        if len(command.removeprefix("pgrep -x ")) > 15:
            return "pgrep: pattern that searches for process name longer than 15 characters will result in zero matches"
        running = command == "pgrep -x simple_switch_g" and name not in stopped
        return "1" if running else ""

    runtime: Any = SimpleNamespace(exec=pgrep)
    p4_fabric.wait_for_switch_grpc(runtime, model, timeout_sec=5)
    assert sorted(seen) == sorted(model.fabric_switches())
    stopped.add("leaf_1")
    with pytest.raises(RuntimeError, match="leaf_1"):
        p4_fabric.wait_for_switch_grpc(runtime, model, timeout_sec=0.1)


@pytest.mark.unit
def test_switch_inventory_and_forwarding_intent_scale_together() -> None:
    for size in ("s", "m", "l"):
        model = build_clos_fabric_model(size)
        assert len(model.expected_device_ids()) == model.spine_count + model.leaf_count
        leaf_name = model.leaves[0]
        assert all(
            p.bmv2_port == int(p.name.replace("eth", "")) + 1
            for p in model.ports[leaf_name]
        )
        assert model.switch_info[leaf_name].oob_ip.startswith("172.31.0.")

        intent = build_forwarding_intent(model)
        leaf = intent["switches"]["leaf_1"]
        remote = [g for g in leaf["groups"] if g["kind"] == "ecmp"]
        assert len(remote) == model.leaf_count - 1
        for group in remote:
            assert group["member_ids"]
            assert len(group["member_ids"]) == model.spine_count
        prefixes = {e["prefix"] for e in leaf["ipv4_lpm"]}
        assert f"{model.endpoints_on_leaf(1)[0].ip}/32" in prefixes
        assert "10.0.2.0/24" in prefixes
        spine = intent["switches"]["spine_1"]
        assert len(spine["ipv4_lpm"]) == model.leaf_count
        local = [m for m in leaf["members"] if m["role"] == "host"]
        assert local
        assert all(m["src_mac"] == VIRTUAL_ROUTER_MAC for m in local)


@pytest.mark.unit
def test_scenario_registered() -> None:
    specs = list_all_net_envs()
    assert "p4_dc_fabric" in specs
    spec = specs["p4_dc_fabric"]
    assert spec.topo_size == ["s", "m", "l"]
    assert "p4_runtime" in spec.tags
    assert "http" in spec.tags
    model = build_clos_fabric_model("s")
    assert model.web_urls
    assert "10.0.1." in model.web_urls[0]


@pytest.mark.unit
def test_p4rt_exec_is_live_only() -> None:
    from unittest.mock import patch

    from nika.service.kathara.bmv2_api import KatharaBMv2API

    api = KatharaBMv2API.__new__(KatharaBMv2API)

    def switch_exec(host: str, command: str, timeout: float = 15) -> str:
        if "read --switch" in command:
            return '{"ok": true, "switches": {"leaf_1": {"pipeline": {"ok": true}, "ipv4_lpm": []}}}'
        return "1: lo: <LOOPBACK>"

    with patch.object(KatharaBMv2API, "exec_cmd", side_effect=switch_exec):
        state = json.loads(api.p4rt_exec("read --switch leaf_1"))

    assert "switches" in state
    assert state["switches"]["leaf_1"]["pipeline"] == {"ok": True}
    blob = json.dumps(state)
    assert "intended" not in blob
    assert "expected" not in blob
    assert "p4_table_entry_missing" not in blob
    assert "fault_type" not in blob
    servers = select_diagnosis_servers("p4_dc_fabric", backend="kathara")
    assert "kathara_bmv2_mcp_server" in servers
    assert "kathara_sdn_mcp_server" not in servers


@pytest.mark.unit
def test_compile_pipeline_on_switch_requires_ok_marker(monkeypatch) -> None:
    monkeypatch.setattr(
        p4_fabric,
        "switch_exec",
        lambda runtime, host, cmd, timeout=60.0: (
            "cp: '/tmp/blackhole.p4' and '/tmp/blackhole.p4' are the same file"
        ),
    )
    with pytest.raises(RuntimeError, match="p4c failed"):
        compile_pipeline_on_switch(
            object(),
            "leaf_1",
            "/tmp/blackhole.p4",
            "blackhole.p4info.txt",
            "blackhole.json",
        )


@pytest.mark.unit
def test_compile_pipeline_cmd_skips_same_path_copy() -> None:
    cmd = compile_pipeline_cmd(
        "/tmp/blackhole.p4", "blackhole.p4info.txt", "blackhole.json"
    )
    assert "cp /tmp/blackhole.p4 /tmp/blackhole.p4" not in cmd
    assert cmd.startswith("(true &&")
    assert _COMPILE_OK in cmd


@pytest.mark.unit
def test_compile_pipeline_cmd_copies_relative_source() -> None:
    cmd = compile_pipeline_cmd("fabric.p4", "fabric.p4info.txt", "fabric.json")
    assert "cp fabric.p4 /tmp/fabric.p4" in cmd
    assert _COMPILE_OK in cmd


@pytest.mark.unit
def test_configure_switch_queues_widens_every_bmv2_switch() -> None:
    model = build_clos_fabric_model("s")
    calls: list[tuple[str, str]] = []
    runtime: Any = SimpleNamespace(
        exec=lambda host, cmd, **_kwargs: calls.append((host, cmd)) or ""
    )
    p4_fabric.configure_switch_queues(runtime, model)
    assert sorted(host for host, _ in calls) == sorted(model.fabric_switches())
    assert all(
        f"set_queue_depth {p4_fabric.BMV2_QUEUE_DEPTH}" in cmd for _, cmd in calls
    )


@pytest.mark.integration
@pytest.mark.usefixtures("docker_daemon")
def test_blackhole_p4_compiles_with_inject_command() -> None:
    if not docker_image_available(SWITCH_IMAGE):
        pytest.skip(f"{SWITCH_IMAGE} image not available")
    cmd = compile_pipeline_cmd(
        "/tmp/blackhole.p4", "blackhole.p4info.txt", "blackhole.json"
    )
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{Path(_BLACKHOLE_P4).resolve()}:/tmp/blackhole.p4:ro",
            SWITCH_IMAGE,
            "bash",
            "-lc",
            f"{cmd} && test -s /tmp/blackhole.json && test -s /tmp/blackhole.p4info.txt",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _COMPILE_OK in result.stdout


@pytest.mark.integration
@pytest.mark.usefixtures("docker_daemon")
def test_gateway_pipeline_names_no_fault_hooks(tmp_path) -> None:
    if not docker_image_available(SWITCH_IMAGE):
        pytest.skip(f"{SWITCH_IMAGE} image not available")
    source = Path(gateway_apply.PIPELINE_SOURCE)
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{source}:/src/gateway.p4:ro",
            "-v",
            f"{tmp_path}:/out",
            SWITCH_IMAGE,
            "bash",
            "-lc",
            "cd /out && p4c --std p4-16 --p4runtime-files gw.p4info.txt "
            "/src/gateway.p4 && chmod a+r /out/*",
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # Switches load this P4Info too, so GetForwardingPipelineConfig on any
    # switch must not name a fault hook either.
    p4info = (tmp_path / "gw.p4info.txt").read_text().lower()
    device = (tmp_path / "gateway.json").read_text().lower()
    assert "ipv4_lpm" in p4info and "ipv4_lpm" in device
    for word in ("internal_fault", "_hw", "inject", "nika", "tcam", "corrupt"):
        assert word not in p4info
        assert word not in device
