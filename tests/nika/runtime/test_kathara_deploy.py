"""Kathara interface preparation and host forwarding."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from Kathara.model.ExternalLink import ExternalLink
from Kathara.model.Lab import Lab
from Kathara.model.Link import BRIDGE_LINK_NAME

from nika.net_env.utils.kathara.docker_files import docker_images
from nika.runtime.base import RuntimeCapabilityError
from nika.runtime.kathara import runtime, wires

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_kathara_manager(monkeypatch):
    """Keep the runtime off the Docker daemon that Kathara's manager pings."""
    monkeypatch.setattr(runtime.Kathara, "get_instance", Mock)


def test_redeploy_keeps_every_link_off_the_sdk_default_driver() -> None:
    lab = Lab("drivers")
    for node in ("a", "b"):
        lab.new_machine(node, image="base")
        for link in ("data", "external", "management", "flooded"):
            lab.connect_machine_to_link(node, link)
    lab.links["external"].add_meta("external", [ExternalLink("uplink")])
    lab.links["management"].add_meta("type", "p2p")
    lab.links["flooded"].add_meta("type", "hub")
    backend = runtime.KatharaRuntime(SimpleNamespace(lab=lab))
    assert backend._prepare_links() == {"data"}
    # DockerLink.deploy_links appends this untyped link after the first deploy.
    lab.get_or_new_link(BRIDGE_LINK_NAME)
    assert backend._prepare_links() == {"data"}
    for name in ("data", "external", "flooded", BRIDGE_LINK_NAME):
        assert lab.links[name].is_bridge()
    assert lab.links["flooded"].meta["ageing_time"] == 0
    assert lab.links["management"].is_p2p()


def test_missing_mirred_leaves_the_bridge_intact(monkeypatch) -> None:
    lab = Lab("test_mirred")
    containers = []
    for node in ("a", "b"):
        lab.new_machine(node, image="base")
        lab.connect_machine_to_link(node, "wire")
        attachment = {
            "NetworkID": "a" * 64,
            "DriverOpts": {"kathara.iface": "0", "kathara.link": "wire"},
        }
        containers.append(
            SimpleNamespace(
                labels={"name": node, "lab_hash": lab.hash},
                attrs={"NetworkSettings": {"Networks": {"net": attachment}}},
            )
        )
    controller = Mock()
    controller.bridge_veths.return_value = (
        "1: near@if2: <UP> master kt-aaaaaaaaaaaa link-netnsid 1\n"
        "3: far@if4: <UP> master kt-aaaaaaaaaaaa link-netnsid 2\n"
    )
    controller._command.side_effect = RuntimeCapabilityError("mirred unavailable")
    monkeypatch.setattr(wires, "HostTcController", lambda _: controller)
    env = SimpleNamespace(_net_env=SimpleNamespace(lab=lab), lab_name=lab.name)
    wires.connect_wires(env, containers, {"wire"})
    controller.add_clsact.assert_called_once_with("near")
    controller.delete_clsact.assert_called_once_with("near")
    controller._command.assert_called_once()


@pytest.mark.parametrize("missing_ethtool", [False, True])
def test_docker_only_prepares_data_ports_and_skips_management(
    monkeypatch, missing_ethtool
) -> None:
    lab = Lab("test_tx")
    lab.new_machine("router", image="base")
    for port, kind in enumerate(("bridge", "p2p", "bridge")):
        name = f"link{port}"
        lab.connect_machine_to_link("router", name, machine_iface_number=port)
        lab.links[name].add_meta("type", kind)
    node = Mock(
        id="router-id",
        labels={"name": "router"},
        attrs={
            "HostConfig": {"NetworkMode": "none"},
            "State": {"Pid": 42},
            "NetworkSettings": {
                "SandboxID": "a" * 64,
                "SandboxKey": "/var/run/docker/netns/" + "a" * 12,
            },
        },
    )
    node.exec_run.return_value.exit_code = 127 if missing_ethtool else 0
    monkeypatch.setattr(runtime.shutil, "which", lambda name: name)
    denied = Mock(side_effect=RuntimeCapabilityError("no local privileges"))
    monkeypatch.setattr(runtime.HostTcController, "_run", denied)
    monkeypatch.setattr(docker_images, "ensure_nika_docker_images", Mock())
    monkeypatch.setattr(runtime, "docker_client", Mock())
    helper = Mock()
    monkeypatch.setattr(runtime, "run_labelled_helper", helper)

    env = SimpleNamespace(lab=lab, name=lab.name)
    runtime.KatharaRuntime(env)._prepare_interfaces([node])

    denied.assert_called_once()
    command = node.exec_run.call_args.args[0]
    assert set(command[-1].splitlines()) == {
        runtime._CONTAINER_RP_FILTER,
        "ethtool -K eth0 tx off",
        "ethtool -K eth2 tx off",
    }
    if missing_ethtool:
        assert helper.call_args.args[2] == command
        assert helper.call_args.kwargs["network_mode"] == "container:router-id"
        assert helper.call_args.kwargs["lab_name"] == lab.name
    else:
        helper.assert_not_called()


def test_rp_filter_change_stays_inside_each_node_namespace(monkeypatch) -> None:
    """The host batch refuses the host namespace and tolerates read-only sysctls."""
    import subprocess

    lab = Lab("rp_filter")
    lab.new_machine("pc", image="base")
    node = Mock(id="pc-id", labels={"name": "pc"})
    monkeypatch.setattr(runtime.shutil, "which", lambda name: name)
    monkeypatch.setattr(runtime, "isolated_container_pid", lambda _c: 42)
    monkeypatch.setattr(runtime, "sandbox_key", lambda _c: "/run/netns/pc")
    batch = Mock()
    monkeypatch.setattr(runtime.HostTcController, "_run", batch)
    runtime.KatharaRuntime(SimpleNamespace(lab=lab, name=lab.name))._prepare_interfaces(
        [node]
    )
    (args,) = [call.args for call in batch.call_args_list]
    assert "test ! /proc/self/fd/3 -ef /proc/1/ns/net" in args[2]
    assert args[-1] == runtime._CONTAINER_RP_FILTER
    # Under ``sh -e`` an unwritable sysctl must not abort the node's script.
    script = runtime._CONTAINER_RP_FILTER.replace(
        "/proc/sys/net/ipv4/conf/*/rp_filter", "/nonexistent/*/rp_filter"
    )
    assert subprocess.run(["sh", "-ec", script], check=False).returncode == 0
