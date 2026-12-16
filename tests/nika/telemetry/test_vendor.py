"""IOS XR and RouterOS telemetry parsers and setup scripts."""

from __future__ import annotations

import json
import subprocess

import pytest

from nika.telemetry import iosxr, prometheus, routeros, srl

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "probe", [srl.probe, routeros.probe, iosxr.probe, prometheus.probe]
)
def test_vendor_discovery_rejects_timeouts(probe):
    class TimedOutRuntime:
        def exec(self, host, command, *, timeout):
            return f"[TIMEOUT] Command '{command}' on '{host}' exceeded {timeout}s."

    with pytest.raises(TimeoutError, match="Discovery timed out"):
        probe(TimedOutRuntime(), "linux-host")


_XR_SHOW = """\
GigabitEthernet0/0/0/0 is up, line protocol is up
  Internet address is 193.10.11.1/24
     12 packets input, 1200 bytes, 0 total input drops
     8 packets output, 800 bytes, 0 total output drops
GigabitEthernet0/0/0/1 is up, line protocol is up
  Internet address is 195.11.14.1/24
     4 packets input, 400 bytes, 0 total input drops
     2 packets output, 200 bytes, 0 total output drops
MgmtEth0/RP0/CPU0/0 is up, line protocol is up
     1 packets input, 10 bytes, 0 total input drops
     1 packets output, 10 bytes, 0 total output drops
Loopback0 is up, line protocol is up
     0 packets input, 0 bytes, 0 total input drops
     0 packets output, 0 bytes, 0 total output drops
"""

_ROS_STATS = """\
Columns: NAME, RX-BYTE, TX-BYTE, RX-PACKET, TX-PACKET, RX-DROP, TX-DROP, RX-ERROR, TX-ERROR
ether1  99  88  7  6  0  0  0  0
ether2  123  456  10  11  1  0  2  0
ether4  1  2  3  4  0  0  0  0
0 R ether2
0   ether4
"""

_ROS_BGP = """\
0 remote.address=193.10.11.2 established=yes remote.as=2
1 remote.address=10.0.0.9 established=no remote.as=9
"""


_XR_BGP = """\
BGP router identifier 193.10.11.1, local AS number 1
Neighbor        Spk    AS MsgRcvd MsgSent   TblVer  InQ OutQ  Up/Down  St/PfxRcd
193.10.11.2       0     2      12      14        0    0    0 00:02:11          1
10.0.0.9          0     9       0       0        0    0    0 00:00:03       Idle
"""


def test_iosxr_exporter(scrape):
    text = scrape(iosxr.exporter_script(), _XR_SHOW, _XR_BGP)
    assert not any("MgmtEth" in line or "Loopback" in line for line in text)
    assert 'xr_interface_in_packets{device="GigabitEthernet0/0/0/0"} 12' in text
    assert 'xr_interface_up{device="GigabitEthernet0/0/0/0"} 1' in text
    assert 'xr_interface_in_drops{device="GigabitEthernet0/0/0/0"} 0' in text
    assert 'xr_interface_out_octets{device="GigabitEthernet0/0/0/1"} 200' in text
    assert 'xr_bgp_peer_up{neighbor="193.10.11.2"} 1' in text
    assert 'xr_bgp_peer_prefixes{neighbor="193.10.11.2"} 1' in text
    assert 'xr_bgp_peer_up{neighbor="10.0.0.9"} 0' in text


def test_routeros_exporter(scrape):
    text = scrape(routeros.exporter_script(), _ROS_STATS, _ROS_BGP, collector=True)
    assert not any('device="ether1"' in line for line in text)
    assert 'routeros_interface_rx_bytes{node="r1",device="ether2"} 123' in text
    assert 'routeros_interface_up{node="r1",device="ether2"} 1' in text
    assert 'routeros_interface_rx_drops{node="r1",device="ether2"} 1' in text
    assert 'routeros_interface_rx_errors{node="r1",device="ether2"} 2' in text
    assert 'routeros_interface_tx_packets{node="r1",device="ether4"} 4' in text
    assert 'routeros_interface_up{node="r1",device="ether4"} 0' in text
    assert 'routeros_bgp_peer_up{node="r1",neighbor="193.10.11.2"} 1' in text
    assert 'routeros_bgp_peer_up{node="r1",neighbor="10.0.0.9"} 0' in text


def test_routeros_bgp_flags_and_configured_peer_without_a_cached_session(scrape):
    output = "\n".join(
        [
            "0 name=primary remote.address=172.30.0.9/32",
            "1 name=standby remote.address=172.30.0.13/32",
            "2 name=dynamic remote.address=10.0.0.0/24",
            "0 E name=primary-1 remote.address=172.30.0.9@vrf_overlay",
        ]
    )
    text = scrape(routeros.exporter_script(), "", output, collector=True)
    assert [line for line in text if line.startswith("routeros_bgp_peer_up{")] == [
        'routeros_bgp_peer_up{node="r1",neighbor="172.30.0.9"} 1',
        'routeros_bgp_peer_up{node="r1",neighbor="172.30.0.13"} 0',
    ]


def test_srl_collect_interfaces_and_bgp(scrape) -> None:
    interfaces = json.dumps(
        [
            {
                "name": "ethernet-1/1",
                "oper-state": "up",
                "statistics": {
                    "in-octets": 10,
                    "in-error-packets": 1,
                    "in-discarded-packets": 2,
                },
            },
            {"name": "mgmt0", "oper-state": "up", "statistics": {"in-octets": 9}},
        ]
    )
    bgp = json.dumps({"peer-address": "10.0.0.2", "session-state": "established"})
    text = scrape(srl.exporter_script(), interfaces, bgp, collector=True)
    assert not any('device="mgmt0"' in line for line in text)
    assert 'srl_interface_up{node="r1",device="ethernet-1/1"} 1' in text
    assert 'srl_interface_in_errors{node="r1",device="ethernet-1/1"} 1' in text
    assert 'srl_bgp_peer_up{node="r1",neighbor="10.0.0.2"} 1' in text

    # A slow query loses only its own metrics.
    slow = subprocess.TimeoutExpired("gnmic", 10)
    text = scrape(srl.exporter_script(), slow, bgp, collector=True)
    assert 'srl_bgp_peer_up{node="r1",neighbor="10.0.0.2"} 1' in text


def test_linux_to_ether() -> None:
    assert routeros.linux_to_ether("eth0") == "ether1"
    assert routeros.linux_to_ether("eth3") == "ether4"


def test_routeros_setup_script_assigns_extra_ether_and_traffic_flow() -> None:
    script = routeros.setup_script(
        {"mgmt_iface": "eth3", "prefixlen": 16},
        "172.28.0.1",
        collector="172.28.255.254",
    )
    assert "nika" not in script.lower()
    assert "ether4" in script
    assert "172.28.0.1/16" in script
    assert "traffic-flow" in script
    assert "172.28.255.254" in script
    assert "9995" in script


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("enabled: yes\ninterfaces: all\n0\n", False),
        ("enabled: yes\ninterfaces: all\n1\n", True),
        ("enabled: no\ninterfaces: all\n1\n", False),
        ("enabled: yes\nsyntax error\n", False),
        ("", False),
    ],
)
def test_routeros_export_readiness_requires_a_target(output, expected):
    from types import SimpleNamespace

    runtime = SimpleNamespace(exec=lambda *_args, **_kwargs: output)
    assert routeros.traffic_flow_enabled(runtime, "router") is expected


def test_converted_router_telemetry_uses_its_declared_management_port():
    from nika.net_env.net_env_pool import get_net_env_instance
    from nika.telemetry import management

    env = get_net_env_instance(
        "enterprise_branch", topo_size="s", device_profile="routeros"
    )
    plan = management.attach(env, ("prometheus",))
    device = plan["devices"]["br1_edge"]
    assert device["mgmt_port"] == "ether6"
    assert env.lab.machines["br1_edge"].meta["envs"]["CLAB_INTFS"] == "5"
    assert "ip link set eth4 master bp5" in env.lab.fs.readtext("br1_edge.startup")
    script = routeros.setup_script(
        {**device, "prefixlen": 16},
        "172.28.0.2",
    )
    assert "interface=ether6" in script
    assert "interface=ether5" not in script


def test_prometheus_collector_adds_routeros_job() -> None:
    files = prometheus.collector_files(
        {"router1": "172.28.0.1", "pc1": "172.28.0.2"},
        versions={"router1": "ros-7.21.5", "pc1": "1.5.0"},
    )
    config = json.loads(files[prometheus.PROMETHEUS_CONFIG])
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    assert jobs["node"]["static_configs"][0]["labels"]["node"] == "pc1"
    assert jobs["routeros"]["static_configs"][0]["targets"] == [
        f"127.0.0.1:{routeros.EXPORTER_PORT}"
    ]
    assert routeros.EXPORTER in files
    lines = prometheus.collector_lines(
        {"router1": "172.28.0.1", "pc1": "172.28.0.2"},
        versions={"router1": "ros-7.21.5", "pc1": "1.5.0"},
        hidden="ether4",
    )
    joined = "\n".join(lines)
    assert routeros.EXPORTER in joined
    assert "ether4" in joined
    assert "prometheus --config.file" in joined or "--config.file=" in joined
