"""SONiC failure operations and CLI access (no Docker)."""

from __future__ import annotations

import json

import pytest

from nika.net_env.utils.sonic.fault_ops import SonicFaultOps
from nika.service.containerlab.sonic_api import SONIC_MARKER, sonic_cli_command

pytestmark = pytest.mark.unit


class FakeRuntime:
    """Record commands and answer them from ``replies`` (substring -> output)."""

    def __init__(self, replies: dict[str, str] | None = None) -> None:
        self.replies = replies or {}
        self.commands: list[str] = []

    def exec(self, node: str, command: str, timeout: float = 30) -> str:
        self.commands.append(command)
        for needle, output in self.replies.items():
            if needle in command:
                return output
        return ""


RUNNING = """\
frr version 10.3
router bgp 65001
 neighbor 10.0.0.1 remote-as 65056
 address-family ipv4 unicast
  network 10.0.0.24/31
 exit-address-family
exit
!
router ospf
 network 10.0.0.0/31 area 0.0.0.0
exit
!
"""


def test_bgp_state_is_read_from_frr() -> None:
    runtime = FakeRuntime({"show running-config": RUNNING})
    ops = SonicFaultOps(runtime, "leaf1")
    assert ops.bgp_asn() == 65001
    assert ops.bgp_networks() == ["10.0.0.24/31"]
    ops.withdraw_bgp_network("10.0.0.24/31")
    assert any("no network 10.0.0.24/31" in cmd for cmd in runtime.commands)


def test_frr_faults_persist_without_backup_files() -> None:
    runtime = FakeRuntime({"show running-config": RUNNING})
    ops = SonicFaultOps(runtime, "leaf1")
    ops.withdraw_bgp_network("10.0.0.24/31")
    ops.renumber_ospf_area("0.0.0.0", "0.0.0.66")
    ops.add_blackhole_route("203.0.113.0/24")
    saves = [cmd for cmd in runtime.commands if "write memory" in cmd]
    assert len(saves) == 3
    assert all("rm -f /etc/frr/*.sav" in cmd for cmd in saves)


def test_originate_bgp_prefix_requires_loopback() -> None:
    missing = SonicFaultOps(FakeRuntime({"show running-config": RUNNING}), "leaf1")
    with pytest.raises(RuntimeError, match="Loopback1 on leaf1 did not get"):
        missing.originate_bgp_prefix("203.0.113.0/24")
    runtime = FakeRuntime(
        {
            "show running-config": RUNNING,
            "ip -4 addr show dev Loopback1": "present",
            "ip -j link show": "[]",
            "exists 'LOOPBACK_INTERFACE|Loopback1'": "1",
        }
    )
    ops = SonicFaultOps(runtime, "leaf1")
    saved = ops.save_config()
    ops.originate_bgp_prefix("203.0.113.0/24")
    assert any("network 203.0.113.0/24" in cmd for cmd in runtime.commands)
    assert any("write memory" in cmd for cmd in runtime.commands)
    assert (
        "ip route replace local 203.0.113.0/24 dev Loopback1 table local"
        in runtime.commands
    )
    ops.restore_config(saved)
    assert "ip route del local 203.0.113.0/24 table local" in runtime.commands
    removed = [cmd for cmd in runtime.commands if cmd.startswith("redis-cli -n 4 del")]
    assert removed == [
        "redis-cli -n 4 del 'LOOPBACK_INTERFACE|Loopback1|203.0.113.1/24'"
    ]


@pytest.mark.parametrize(
    ("present", "replies", "match"),
    [
        (True, {}, "did not appear"),
        (False, {"ip link show Ethernet0": "present"}, "did not disappear"),
    ],
)
def test_wait_port_raises_when_the_port_does_not_change(
    present: bool, replies: dict[str, str], match: str
) -> None:
    ops = SonicFaultOps(FakeRuntime(replies), "leaf1")
    with pytest.raises(RuntimeError, match=match):
        ops._wait_port("Ethernet0", present=present)


class _ReattachRuntime:
    """CONFIG_DB rows plus a TAP that follows PORT delete/restore."""

    _PORT = (
        "admin_status\nup\nalias\neth1\nindex\n0\n"
        "lanes\n1,2,3,4\nmtu\n9100\nspeed\n40000"
    )
    _INTERFACE = "NULL\nNULL"

    def __init__(self, *, kernel_present: bool = True) -> None:
        self.commands: list[str] = []
        self.kernel_present = kernel_present
        self.tap_present = True

    def exec(self, node: str, command: str, timeout: float = 30) -> str:
        del node, timeout
        self.commands.append(command)
        if "ip link show eth1" in command:
            return "present" if self.kernel_present else ""
        if "keys 'PORT|Ethernet0'" in command:
            return "PORT|Ethernet0"
        if "keys 'INTERFACE|Ethernet0|*'" in command:
            return "INTERFACE|Ethernet0|10.0.0.0/31"
        if "keys 'INTERFACE|Ethernet0'" in command:
            return "INTERFACE|Ethernet0"
        if "hgetall 'PORT|Ethernet0'" in command:
            return self._PORT
        if "hgetall" in command:
            return self._INTERFACE
        if command.startswith("redis-cli -n 4 del 'PORT|Ethernet0'"):
            self.tap_present = False
            return ""
        if command.startswith("redis-cli -n 4 hset 'PORT|Ethernet0'"):
            self.tap_present = True
            return ""
        if "ip link show Ethernet0" in command or "ip link show 'Ethernet0'" in command:
            return "present" if self.tap_present else ""
        return ""


def test_reattach_recreates_config_db_port_when_the_veth_is_back() -> None:
    runtime = _ReattachRuntime()
    SonicFaultOps(runtime, "leaf1").reattach_interface("eth1")
    assert runtime.tap_present
    deletes = [cmd for cmd in runtime.commands if cmd.startswith("redis-cli -n 4 del ")]
    restores = [
        cmd for cmd in runtime.commands if cmd.startswith("redis-cli -n 4 hset ")
    ]
    assert [cmd.split()[4] for cmd in deletes] == [
        "'INTERFACE|Ethernet0|10.0.0.0/31'",
        "'INTERFACE|Ethernet0'",
        "'PORT|Ethernet0'",
    ]
    assert [cmd.split()[4] for cmd in restores] == [
        "'PORT|Ethernet0'",
        "'INTERFACE|Ethernet0'",
        "'INTERFACE|Ethernet0|10.0.0.0/31'",
    ]
    assert "admin_status" in restores[0] and "up" in restores[0]


def test_reattach_raises_when_the_veth_is_missing() -> None:
    runtime = _ReattachRuntime(kernel_present=False)
    with pytest.raises(RuntimeError, match="eth1 on leaf1 is missing"):
        SonicFaultOps(runtime, "leaf1").reattach_interface("eth1")
    assert not any("redis-cli -n 4 del " in cmd for cmd in runtime.commands)


def test_ospf_interfaces_are_named_by_container_interface() -> None:
    interfaces = {
        "interfaces": {
            "Ethernet4": {
                "ipAddress": "10.0.0.0",
                "networkType": "NBMA",
                "timerMsecs": 10000,
                "timerDeadSecs": 40,
            }
        }
    }
    neighbors = {
        "neighbors": {
            "30.0.0.3": [{"nbrState": "Full/-", "ifaceName": "Ethernet4:10.0.0.0"}]
        }
    }
    runtime = FakeRuntime(
        {
            "show ip ospf interface json": json.dumps(interfaces),
            "show ip ospf neighbor json": json.dumps(neighbors),
        }
    )
    ops = SonicFaultOps(runtime, "leaf1")
    assert ops.ospf_interfaces() == ["eth2"]
    assert ops.ospf_neighbor_interfaces() == ["eth2"]
    assert ops.ospf_interface_timers("eth2") == (10, 40)
    assert ops.ospf_network_type("eth2") == "non-broadcast"


def test_port_mtu_goes_to_config_db_and_must_reach_the_kernel() -> None:
    runtime = FakeRuntime({"hget 'PORT|Ethernet4' mtu": "500", "/mtu": "500"})
    ops = SonicFaultOps(runtime, "leaf1")
    ops.set_interface_mtu("eth2", 500)
    assert "hset 'PORT|Ethernet4' mtu 500" in runtime.commands[0]
    assert ops.interface_mtu("eth2") == 500
    stale = FakeRuntime({"hget 'PORT|Ethernet4' mtu": "500", "/mtu": "9100"})
    assert SonicFaultOps(stale, "leaf1").interface_mtu("Ethernet4") is None


def test_frag_needed_filter_covers_every_chain() -> None:
    runtime = FakeRuntime({"iptables -C": "present"})
    ops = SonicFaultOps(runtime, "leaf1")
    ops.block_icmp_frag_needed()
    assert [cmd.split()[2] for cmd in runtime.commands] == [
        "INPUT",
        "FORWARD",
        "OUTPUT",
    ]
    assert all("fragmentation-needed" in c and "-j DROP" in c for c in runtime.commands)
    assert ops.icmp_frag_needed_blocked()
    assert not SonicFaultOps(FakeRuntime(), "leaf1").icmp_frag_needed_blocked()


@pytest.mark.parametrize(
    ("command", "line"),
    [
        ("show interfaces status", "show interfaces status"),
        (
            'vtysh -c "show ip bgp | include 10."',
            "vtysh -c 'show ip bgp | include 10.'",
        ),
        ("show $(reboot)", "show '$(reboot)'"),
    ],
)
def test_sonic_cli_runs_one_quoted_command_on_sonic_only(
    command: str, line: str
) -> None:
    script = sonic_cli_command(command)
    assert script.startswith(f"if [ ! -e {SONIC_MARKER} ]")
    assert script.endswith(f"; {line}")


@pytest.mark.parametrize(
    ("command", "error"),
    [
        ("ls /", "start with one of"),
        ("", "start with one of"),
        ("show ip route | grep 10", "without shell operators"),
        ("show version ; reboot", "without shell operators"),
        ("show 'unterminated", "Cannot parse"),
    ],
)
def test_sonic_cli_rejects_other_programs_and_shell_operators(
    command: str, error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        sonic_cli_command(command)


def test_routing_probe_addresses_follow_provider_contract() -> None:
    addresses = [
        {
            "ifname": "eth0",
            "addr_info": [{"family": "inet", "local": "172.20.0.2", "prefixlen": 24}],
        },
        {
            "ifname": "Ethernet0",
            "addr_info": [
                {"family": "inet", "local": "192.0.2.1", "prefixlen": 31},
                {"family": "inet6", "local": "fe80::1", "prefixlen": 64},
            ],
        },
        {
            "ifname": "Loopback0",
            "addr_info": [
                {"family": "inet", "local": "198.51.100.1", "prefixlen": 32},
            ],
        },
        {
            "ifname": "lo",
            "addr_info": [
                {"family": "inet", "local": "127.0.0.1", "prefixlen": 8},
            ],
        },
    ]
    ops = SonicFaultOps(
        FakeRuntime({"ip -j -4 address show": json.dumps(addresses)}), "r1"
    )
    assert ops.ipv4_addresses() == {"192.0.2.1", "198.51.100.1"}


@pytest.mark.parametrize(
    "reload_output",
    ["configuration error", "failed to connect to bgpd\nNIKA_RECOVERY_COMMAND_OK\n"],
)
def test_routing_restart_rejects_failed_configuration_reload(reload_output):
    ops = SonicFaultOps(
        FakeRuntime(
            {"supervisorctl status": "zebra STOPPED", "vtysh -b": reload_output}
        ),
        "r1",
    )
    with pytest.raises(
        RuntimeError, match="Recovery command failed|configuration reload failed"
    ):
        ops.start_routing_process({"zebra": True})


@pytest.mark.parametrize(
    ("token", "expected"),
    [("POINTOMULTIPOINT", "point-to-multipoint"), ("POINTOPOINT", "point-to-point")],
)
def test_ospf_network_types(token, expected):
    runtime = FakeRuntime(
        {
            "show ip ospf interface json": json.dumps(
                {"interfaces": {"Ethernet0": {"networkType": token}}}
            )
        }
    )
    assert SonicFaultOps(runtime, "r1").ospf_network_type("eth1") == expected


@pytest.mark.parametrize("token", ["LOOPBACK", "UNKNOWN"])
def test_ospf_network_types_that_cannot_be_configured_raise_clear_errors(token):
    runtime = FakeRuntime(
        {
            "show ip ospf interface json": json.dumps(
                {"interfaces": {"Ethernet0": {"networkType": token}}}
            )
        }
    )
    with pytest.raises(
        ValueError, match=f"Unsupported OSPF network type '{token}'.*r1:eth1"
    ):
        SonicFaultOps(runtime, "r1").ospf_network_type("eth1")


@pytest.mark.parametrize("output", ["{}", '{"interfaces": {}}'])
def test_port_without_ospf_has_a_clear_error(output):
    ops = SonicFaultOps(FakeRuntime({"show ip ospf interface json": output}), "r1")
    with pytest.raises(ValueError, match="OSPF does not run on r1:eth1"):
        ops.ospf_interface_timers("eth1")


@pytest.mark.parametrize("hello_ms", [0, 250, 1500])
def test_ospf_fractional_or_zero_hello_is_not_truncated(hello_ms):
    runtime = FakeRuntime(
        {
            "show ip ospf interface json": json.dumps(
                {
                    "interfaces": {
                        "Ethernet0": {"timerMsecs": hello_ms, "timerDeadSecs": 1}
                    }
                }
            )
        }
    )
    with pytest.raises(
        ValueError, match=f"Unsupported OSPF hello interval {hello_ms} ms"
    ):
        SonicFaultOps(runtime, "r1").ospf_interface_timers("eth1")


def test_bgp_hijack_recovery_removes_the_local_origin() -> None:
    from types import SimpleNamespace

    from nika.failures.security.bgp import BGPHijacking, BGPHijackingParams

    path = {"sourced": True, "bestpath": {"overall": True}}
    runtime = FakeRuntime(
        {
            "show running-config": RUNNING,
            "ip -4 addr show dev Loopback1": "present",
            "ip -j link show": "[]",
            "show bgp ipv4 unicast": json.dumps(
                {"paths": [path], "advertisedTo": {"10.0.0.1": {}}}
            ),
        }
    )
    runtime.backend = "containerlab"
    failure = BGPHijacking(None)
    failure.runtime = runtime
    failure.net_env = SimpleNamespace(
        backend="containerlab",
        machine_identities={"leaf1": SimpleNamespace(capabilities=["sonic"])},
    )
    params = BGPHijackingParams(host_name="leaf1", target_network="203.0.113.0/24")
    failure.inject_fault(params)
    runtime.commands.clear()
    assert failure.recover_fault(params)["verified"]
    commands = "\n".join(runtime.commands)
    assert "ip route del local 203.0.113.0/24 table local" in commands
    assert (
        "redis-cli -n 4 del 'LOOPBACK_INTERFACE|Loopback1|203.0.113.1/24'" in commands
    )


@pytest.mark.parametrize(
    "output", ["", "[TIMEOUT] Command 'vtysh' on 'leaf1' exceeded 30s."]
)
def test_unreadable_configuration_is_not_an_empty_one(output) -> None:
    ops = SonicFaultOps(FakeRuntime({"show running-config": output}), "leaf1")
    with pytest.raises(RuntimeError, match="Cannot read the FRR configuration"):
        ops.bgp_networks()


def test_networks_of_a_router_without_bgp_are_not_an_empty_list() -> None:
    output = "Exiting: failed to connect to any daemons."
    ops = SonicFaultOps(FakeRuntime({"show running-config": output}), "leaf1")
    with pytest.raises(RuntimeError, match="No BGP configuration"):
        ops.bgp_networks()
