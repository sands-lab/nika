"""NetFlow kind: pmacct on FRR, OVS NetFlow on SDN switches."""

from __future__ import annotations

import pytest

from nika.telemetry import netflow

pytestmark = pytest.mark.unit


def test_probe_prefers_pmacct_over_ovs(stub_runtime) -> None:
    runtime = stub_runtime(
        {
            "pmacctd -V": "Promiscuous Mode Accounting Daemon, pmacctd 1.7.7-git",
            "ovs-vsctl --version": "ovs-vsctl (Open vSwitch) 3.1.0",
        }
    )
    assert netflow.probe(runtime, "r1") == "1.7.7-git"


def test_probe_falls_back_to_ovs(stub_runtime) -> None:
    runtime = stub_runtime({"ovs-vsctl --version": "ovs-vsctl (Open vSwitch) 3.1.0\n"})
    assert netflow.probe(runtime, "leaf_1") == "ovs-3.1.0"


def test_probe_returns_none_without_exporters(stub_runtime) -> None:
    assert netflow.probe(stub_runtime({}), "pc1") is None


def test_probe_falls_back_to_srl(stub_runtime) -> None:
    runtime = stub_runtime(
        {
            "command -v sr_cli": "/usr/bin/sr_cli",
            "show version": "Software Version: v24.10.1",
        }
    )
    assert netflow.probe(runtime, "leaf1") == "srl-24.10.1"
    assert (
        netflow.device_files({}, "172.26.0.1", "172.26.255.254", version="srl-24.10.1")
        == {}
    )
    assert netflow.device_lines({}, "172.26.0.1", version="srl-24.10.1") == []


def test_probe_falls_back_to_routeros(stub_runtime) -> None:
    runtime = stub_runtime(
        {
            "command -v sshpass": "/usr/bin/sshpass",
            "/system resource print": "version: 7.21.5\nuptime: 1m",
        }
    )
    assert netflow.probe(runtime, "router1") == "ros-7.21.5"
    assert (
        netflow.device_files({}, "172.28.0.1", "172.28.255.254", version="ros-7.21.5")
        == {}
    )
    assert netflow.device_lines({}, "172.28.0.1", version="ros-7.21.5") == []


def test_probe_skips_iosxr_for_netflow(stub_runtime) -> None:
    runtime = stub_runtime(
        {
            "test -x /pkg/bin/xr_cli": "xr_cli",
            "command -v python3": "/usr/bin/python3",
            "show version": "Cisco IOS XR Software, Version 26.2.1",
        }
    )
    assert netflow.probe(runtime, "router1") is None


def test_ovs_netflow_script_exports_to_collector() -> None:
    script = netflow.ovs_netflow_script("172.28.0.254", "172.28.0.3")
    assert "nika" not in script.lower()
    assert 'targets=\\"172.28.0.254:9995\\"' in script
    assert "create NetFlow" in script
    assert "active_timeout=10" in script
    assert "172.28.0.3" in script
    files = netflow.device_files(
        {"data_ifaces": ["eth0"]},
        "172.28.0.3",
        "172.28.0.254",
        version="ovs-3.1.0",
    )
    assert files == {netflow.NETFLOW_SCRIPT: script}
    assert netflow.device_lines({}, "172.28.0.3", version="ovs-3.1.0") == [
        f"sh {netflow.NETFLOW_SCRIPT}"
    ]


@pytest.mark.parametrize(
    ("importer", "prometheus", "ready"),
    [
        ("ready", "13", True),
        ("curl: (7) Failed to connect to 127.0.0.1 port 9102", "13", False),
        ("ready", "[TIMEOUT] Command 'pgrep -x prometheus' exceeded 10s.", False),
    ],
)
def test_running_requires_working_flow_metrics(
    stub_runtime, importer, prometheus, ready
) -> None:
    runtime = stub_runtime(
        {
            "pgrep -x nfcapd": "12",
            "pgrep -x prometheus": prometheus,
            "curl -fsS": importer,
            "pgrep -x pmacctd": "",
            "list NetFlow": 'targets : ["172.28.0.254:9995"]\n',
        }
    )
    running = netflow.running(runtime, "telemetry_collector", {"leaf_1": "172.28.0.3"})
    assert bool(running) is ready


def test_pmacct_path_unchanged_without_version() -> None:
    files = netflow.device_files(
        {"data_ifaces": ["eth0", "eth1"]}, "172.28.0.3", "172.28.0.254"
    )
    assert set(files) == {
        netflow.pmacct_conf_path("eth0"),
        netflow.pmacct_conf_path("eth1"),
    }
    lines = netflow.device_lines({"data_ifaces": ["eth0"]}, "172.28.0.3")
    assert "pmacctd" in lines[0]


@pytest.mark.parametrize(
    ("version", "outputs", "expected"),
    [
        ("1.7.7", {"ip -o link": "42: eth0@if9: <UP> mtu 1500"}, {"42": "eth0"}),
        (
            "ovs-3.1.0",
            # OVSDB rows, read without OpenFlow so OpenFlow13-only bridges work.
            {"list Interface": "7,eth3\n65534,leaf_1\n-1,eth9\n"},
            {"7": "eth3", "65534": "leaf_1"},
        ),
        (
            "srl-24.10.1",
            {
                "info from state interface": '{"interface":[{"name":"ethernet-1/1","ifindex":8192}]}'
            },
            {"8192": "ethernet-1/1"},
        ),
        (
            "ros-7.21.5",
            {
                "/interface print terse": "0 R name=ether2 type=ether",
                "/interface print oid": "0 R name=.1.3.6.1.2.1.2.2.1.2.7",
            },
            {"7": "ether2"},
        ),
    ],
)
def test_interface_enrichment_uses_each_exporters_native_index_space(
    stub_runtime, version, outputs, expected
):
    assert netflow.interface_map(stub_runtime(outputs), "device", version) == expected


def test_inventory_joins_native_interface_names_to_topology_peers(monkeypatch):
    import json

    maps = {
        "sonic1": {"5": "Ethernet4"},
        "srl1": {"7": "ethernet-1/1.0"},
        "ros1": {"4": "ether3"},
    }
    monkeypatch.setattr(netflow, "interface_map", lambda _rt, name, _v: maps[name])
    plan = {
        "devices": {
            "sonic1": {"interface_aliases": {"Ethernet4": "eth2"}},
            "srl1": {},
            # A RouterOS scenario node: no converted port map, ether<N+1> is ethN.
            "ros1": {"data_ifaces": ["eth0", "eth1", "eth2"]},
            "xrd1": {},
        },
        "link_peers": {
            "sonic1": {"eth2": ["spine:eth1"]},
            "srl1": {"e1-1": ["spine:e1-2"]},
            "ros1": {"eth2": ["pc1:eth0"]},
        },
    }
    inventory = json.loads(
        netflow.snapshot_inventory(
            None,
            plan,
            {"sonic1": "1.7.7", "srl1": "srl-24.10.1", "ros1": "ros-7.21.5"},
            {"sonic1": "172.28.0.2", "srl1": "172.28.0.3", "ros1": "172.28.0.4"},
        )
    )
    assert inventory["sonic1"]["interfaces"]["5"] == {
        "name": "Ethernet4",
        "link_peers": ["spine:eth1"],
    }
    assert inventory["srl1"]["interfaces"]["7"]["link_peers"] == ["spine:e1-2"]
    assert inventory["ros1"]["interfaces"]["4"] == {
        "name": "ether3",
        "link_peers": ["pc1:eth0"],
    }
    assert inventory["xrd1"] == {"supported": False, "address": None, "interfaces": {}}
