"""Vendor dispatch of failure operations (no Docker)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nika.net_env.net_env_pool import get_net_env_instance
from nika.platforms.fault_ops import RouterFaultOps, router_fault_ops
from nika.runtime.base import RuntimeCapabilityError

pytestmark = pytest.mark.unit


def test_dispatch_follows_node_device_profile() -> None:
    env = get_net_env_instance("campus_lan", topo_size="s", device_profile="iosxr")
    failure = SimpleNamespace(net_env=env, runtime=object())
    ops = router_fault_ops(failure, "router_core_1")
    assert ops is not None and ops.profile == "iosxr"
    assert ops.node == "router_core_1"
    # FRR nodes keep the failure's default implementation.
    assert router_fault_ops(failure, "router_dist_1_1") is None
    frr = SimpleNamespace(net_env=get_net_env_instance("dc_clos", topo_size="s"))
    assert router_fault_ops(frr, "leaf_router_0_0") is None


def test_min3clos_srlinux_keeps_default_failure_ops() -> None:
    """``nokia_srlinux`` on min3clos is for VM sizing, not fault-ops dispatch."""
    srl = get_net_env_instance("min3clos", device_profile="nokia_srlinux")
    sonic = get_net_env_instance("min3clos", device_profile="sonic")
    assert srl.machine_identities["leaf1"].capabilities == (
        "bgp",
        "linux",
        "nokia_srlinux",
        "srl",
    )
    assert sonic.machine_identities["leaf1"].capabilities == ("bgp", "linux", "sonic")
    failure_srl = SimpleNamespace(net_env=srl, runtime=object())
    failure_sonic = SimpleNamespace(net_env=sonic, runtime=object())
    assert router_fault_ops(failure_srl, "leaf1") is None
    ops = router_fault_ops(failure_sonic, "leaf1")
    assert ops is not None and ops.profile == "sonic"


def test_unimplemented_operation_is_a_capability_error() -> None:
    with pytest.raises(RuntimeCapabilityError, match="not supported on native"):
        RouterFaultOps(object(), "r1").set_bgp_asn(65000)


@pytest.mark.parametrize("profile", ["iosxr", "routeros"])
def test_ospf_route_reads_reject_timeouts(profile):
    from nika.platforms.registry import require_platform

    runtime = SimpleNamespace(exec=lambda *args, **kwargs: "[TIMEOUT] command expired")
    factory = require_platform(profile).fault_ops_factory
    assert factory is not None
    ops = factory(runtime, "r1")
    with pytest.raises(RuntimeError, match="r1"):
        ops.ospf_routes()


@pytest.mark.parametrize(
    ("record", "port", "shared", "template_id"),
    [
        ("single", "ether2", False, "*B"),
        ("multiple", "ether3", True, "*C"),
        ("networks", "ether3", True, "*D"),
        ("networks", "ether3", False, "*D"),
    ],
)
@pytest.mark.parametrize("operation", ["network_type", "timers"])
def test_routeros_ospf_template_identity_and_isolation(
    record, port, shared, template_id, operation
):
    from pathlib import Path

    from nika.platforms.routeros.fault_ops import RouterOsFaultOps

    # RouterOS 7.21.5 output, including find IDs and terse rows, recorded in a lab.
    terse = (
        Path(__file__).parent / "fixtures" / f"routeros_ospf_{record}.terse"
    ).read_text()
    writes = []

    def execute(node, command, **kwargs):
        if ":foreach templateId" in command:
            return terse
        if "/ip/address/print terse where" in command:
            return f"0 address=10.0.0.3/31 network=10.0.0.2 interface={port}\n"
        if "/ip/address/print terse" in command:
            other = "ether2" if shared else port
            return (
                f"0 address=10.0.0.1/31 network=10.0.0.0 interface={other}\n"
                f"1 address=10.0.0.3/31 network=10.0.0.2 interface={port}\n"
            )
        writes.append(command)
        return ""

    ops = RouterOsFaultOps(SimpleNamespace(exec=execute), "r1")
    assert ops.ospf_network_type(port) == "point-to-point"
    assert ops.ospf_interface_timers(port) == (10, 40)
    change = (
        (lambda: ops.set_ospf_network_type(port, "non-broadcast"))
        if operation == "network_type"
        else lambda: ops.set_ospf_interface_timers(port, 5, 20)
    )
    if shared:
        with pytest.raises(RuntimeError, match="covers other interfaces"):
            change()
        assert writes == []
    else:
        change()
        assert len(writes) == 1
        expected = (
            "type=nbma"
            if operation == "network_type"
            else "hello-interval=5s dead-interval=20s"
        )
        assert (
            f"/routing ospf interface-template set {template_id} {expected}"
            in writes[0]
        )


def test_routeros_full_neighbor_matches_exact_port():
    from nika.platforms.routeros.fault_ops import RouterOsFaultOps

    rows = "0 state=Full interface=ether20%main address=10.0.0.9\n"
    ops = RouterOsFaultOps(SimpleNamespace(exec=lambda *a, **k: rows), "r1")
    assert not ops.ospf_interface_neighbor_full("ether2")
    assert ops.ospf_interface_neighbor_full("ether20")


def test_iosxr_empty_bgp_entry_is_withdrawn():
    from nika.platforms.iosxr.fault_ops import IosxrFaultOps

    # XRd 26.2.1 retains this header after withdrawing the last path.
    output = (
        "BGP routing table entry for 198.51.110.0/24\n"
        "Paths: (0 available, no best path)\n"
        "  Not advertised to any peer\n"
    )
    ops = IosxrFaultOps(SimpleNamespace(exec=lambda *a, **k: output), "r1")
    assert not ops.has_bgp_route("198.51.110.0/24")


@pytest.mark.parametrize(
    "output,expected",
    [
        ("MTU is 1514 (1500 is available to IP)", 1500),
        ("MTU is 1514 (500 is available to IP)", 500),
        ("IPv4 protocol is Down", None),
    ],
)
def test_iosxr_reads_ip_mtu_instead_of_frame_mtu(output, expected):
    from nika.platforms.iosxr.fault_ops import IosxrFaultOps

    ops = IosxrFaultOps(SimpleNamespace(exec=lambda *a, **k: output), "r1")
    assert ops.interface_mtu("eth3") == expected


@pytest.mark.parametrize(
    "failure", ["ospf_neighbor_missing", "ospf_hello_interval_mismatch"]
)
def test_ospf_recovery_retries_transient_observation_errors(monkeypatch, failure):
    from unittest.mock import Mock

    from nika.failures.registry import get_failure_class
    from nika.failures.routing_control_plane import ospf_neighbor
    from nika.failures.support import ospf
    from nika.platforms.fault_ops import OspfNeighbor
    from nika.utils.polling import wait_until

    monkeypatch.setattr(
        ospf_neighbor if failure == "ospf_neighbor_missing" else ospf,
        "wait_until",
        lambda predicate, timeout, **kwargs: wait_until(
            predicate, timeout, interval_s=0
        ),
    )
    cls = get_failure_class(failure)
    instance = cls.__new__(cls)
    instance.net_env = SimpleNamespace(backend="kathara")
    params = cls.Params(host_name="r1", intf_name="eth0")
    if failure == "ospf_neighbor_missing":
        neighbors = [OspfNeighbor("1.1.1.1", "10.0.0.2", "eth0", "Full")]
        ops = SimpleNamespace(
            restore_config=Mock(),
            ospf_neighbors=Mock(
                side_effect=[ValueError("daemon restarting"), neighbors]
            ),
        )
        monkeypatch.setattr(ospf_neighbor, "native_fault_ops", lambda *_: ops)
        instance._saved_config = "saved OSPF config"
        instance._native_neighbors = {("1.1.1.1", "10.0.0.2", "eth0")}
        instance._original_routes = {"192.0.2.0/24"}
        monkeypatch.setattr(
            ospf_neighbor, "ospf_route_prefixes", lambda *a, **k: {"192.0.2.0/24"}
        )
        reading = ops.ospf_neighbors
    else:
        instance._original_timers = (10, 40)
        instance._healthy_link = {
            "r1": {"full": True, "interface_up": True, "routes": ["192.0.2.0/24"]}
        }
        instance._set_timers = Mock()
        instance._timers = lambda *_: (10, 40)
        instance.link_health = Mock(
            side_effect=[ValueError("daemon restarting"), instance._healthy_link]
        )
        reading = instance.link_health
    assert instance.recover_fault(params)["verified"]
    assert reading.call_count == 2


@pytest.mark.parametrize("status", [0, 255])
def test_routeros_cli_separates_empty_tables_from_silent_ssh_failure(
    monkeypatch, status
):
    import subprocess

    from nika.platforms.routeros import fault_ops

    monkeypatch.setattr(fault_ops, "CLI_COMMAND", f"exit {status}")

    def execute(node, command, **kwargs):
        return subprocess.run(
            ["sh", "-c", command], text=True, capture_output=True, check=True
        ).stdout

    ops = fault_ops.RouterOsFaultOps(SimpleNamespace(exec=execute), "r1")
    if status:
        with pytest.raises(RuntimeError, match="RouterOS command failed on r1"):
            ops.ospf_routes()
        with pytest.raises(RuntimeError, match="RouterOS command failed on r1"):
            ops.bgp_established_peers()
    else:
        assert ops.ospf_routes() == set()
        assert ops.bgp_established_peers() == set()


def test_sonic_containerlab_dispatch_uses_frr_for_fault_state():
    """Containerlab transport must not select SR Linux for a SONiC node."""
    import json

    from nika.failures.routing_control_plane.bgp.md5_password_mismatch import (
        BGPMd5PasswordMismatch,
    )
    from nika.failures.routing_control_plane.bgp.md5_probes import _received_prefixes
    from nika.failures.routing_control_plane.isis import (
        IsisAuthenticationMismatch,
        IsisCircuitLevelMismatch,
    )
    from nika.failures.routing_control_plane.ospf_duplicate_router_id import (
        OSPFDuplicateRouterId,
    )
    from nika.failures.support.oracle import router_cli
    from nika.failures.support.ospf import ospf_health
    from nika.failures.support.routing_state import isis_routes, ospf_routes

    replies = {
        "show bgp summary json": {
            "ipv4Unicast": {"peers": {"10.0.0.1": {"state": "Established"}}}
        },
        "show ip ospf json": {"routerId": "10.255.0.1"},
        "show ip ospf neighbor json": {"neighbors": {}},
        "show ip route ospf json": {"10.2.0.0/24": [{"selected": True}]},
        "neighbors 10.0.0.1 routes json": {"routes": {"10.3.0.0/24": {}}},
    }

    def execute(node, command, **kwargs):
        assert node == "r1"
        if "show running-config" in command:
            return "router isis CORE\n is-type level-2-only\nexit\n!\ninterface Ethernet0\n ip router isis CORE\nexit\n"
        if "ip -4 route show proto isis" in command:
            return "10.4.0.0/24 via 10.0.0.1 dev Ethernet0 proto isis\n"
        for key, value in replies.items():
            if key in command:
                return json.dumps(value)
        raise AssertionError(command)

    env = SimpleNamespace(
        backend="containerlab",
        machine_identities={"r1": SimpleNamespace(capabilities=("sonic",))},
    )
    runtime = SimpleNamespace(backend="containerlab", exec=execute)
    for cls, method, expected in [
        (BGPMd5PasswordMismatch, "_established", {"10.0.0.1"}),
        (IsisCircuitLevelMismatch, "_mode", "level-2-only"),
        (IsisAuthenticationMismatch, "_authentication", {"eth1": "none"}),
        (OSPFDuplicateRouterId, "_router_id", "10.255.0.1"),
    ]:
        failure = cls.__new__(cls)
        failure.net_env, failure.runtime = env, runtime
        assert getattr(failure, method)("r1") == expected
    assert ospf_routes(failure, "r1") == {"10.2.0.0/24"}
    assert ospf_health(failure, "r1")["routes"] == {"10.2.0.0/24"}
    assert isis_routes(failure, "r1") == {"10.4.0.0/24"}
    assert _received_prefixes(failure, "r1", "10.0.0.1") == {"10.3.0.0/24"}
    step = router_cli(
        env, "r1", "Read routing state.", frr="vtysh -c 'show running-config'"
    )
    assert step.tool == "sonic_exec_cli"
    assert step.args == {
        "device_name": "r1",
        "command": "vtysh -c 'show running-config'",
    }


def test_srl_area_move_preserves_other_areas_and_ignores_yang_list_order(monkeypatch):
    from copy import deepcopy
    from unittest.mock import Mock

    from nika.failures.routing_control_plane import ospf
    from nika.service.containerlab.adapters import LabRuntimeContainerlabAPI

    instance = {
        "name": "default",
        "area": [
            {
                "area-id": "0.0.0.0",
                "interface": [
                    {"interface-name": "ethernet-1/1.0", "metric": 10},
                    {"interface-name": "ethernet-1/2.0", "metric": 20},
                ],
            },
            {"area-id": "0.0.0.66", "interface": []},
            {"area-id": "0.0.0.99", "interface": []},
        ],
    }
    api = Mock(spec=LabRuntimeContainerlabAPI)
    api.srl_protocol_instance.return_value = instance
    api.srl_exec_cli.return_value = (
        "set / network-instance default protocols ospf instance default "
        "area 0.0.0.0 interface ethernet-1/1.0 metric 10"
    )
    failure = ospf.OSPFAreaMisconfig(None)
    failure.net_env = SimpleNamespace(backend="containerlab")
    failure.runtime = SimpleNamespace(backend="containerlab", lab_api=api)
    monkeypatch.setattr(ospf, "srl_cli", lambda *_: True)
    api.srl_ospf_neighbors.return_value = []
    api.srl_routes.return_value = set()
    params = failure.Params(host_name="r1")
    assert not failure.verify_fault(params)["verified"]
    failure.inject_fault(params)
    original, wrong = failure._area_move
    assert original == "0.0.0.0"
    assert wrong not in {area["area-id"] for area in instance["area"]}
    moved = deepcopy(instance)
    moved["area"][0]["area-id"] = wrong
    moved["area"][0]["interface"].reverse()
    moved["area"].reverse()
    api.srl_protocol_instance.return_value = moved
    assert failure.verify_fault(params)["verified"]
    moved["area"][-1]["interface"][0]["metric"] = 99
    assert not failure.verify_fault(params)["verified"]
    restored = deepcopy(instance)
    restored["area"][0]["interface"].reverse()
    restored["area"].reverse()
    api.srl_protocol_instance.return_value = restored
    assert failure.recover_fault(params)["verified"]


@pytest.mark.parametrize("configured_mtu", [None, 1200, 1500])
def test_xr_mtu_recovery_preserves_explicit_configuration(monkeypatch, configured_mtu):
    import json

    from nika.failures.forwarding_encapsulation_policy import mtu

    class RouterConfig:
        profile = "iosxr"

        def __init__(self):
            self.mtu = configured_mtu

        def interface_mtu(self, interface):
            return self.mtu if self.mtu is not None else 1500

        def set_interface_mtu(self, interface, value):
            self.mtu = value

        def save_config(self):
            return json.dumps({"ipv4 mtu": self.mtu})

        def restore_config(self, saved):
            self.mtu = json.loads(saved)["ipv4 mtu"]

    router = RouterConfig()
    monkeypatch.setattr(mtu, "native_fault_ops", lambda *_: router)
    failure = mtu.MtuMismatch(None)
    failure.net_env = SimpleNamespace(backend="kathara")
    failure.runtime = SimpleNamespace(backend="kathara")
    params = failure.Params(host_name="r1", intf_name="eth0")
    before = router.save_config()
    failure.inject_fault(params)
    assert router.interface_mtu("eth0") == 500
    assert failure.recover_fault(params)["verified"]
    assert router.save_config() == before
    assert failure.recover_fault(params)["verified"]
    assert router.save_config() == before


def test_bgp_ttl_security_partial_recovery_fails_and_full_removal_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial GTSM removal on FRR must fail recovery; full removal must pass."""
    import json

    from nika.failures.routing_control_plane.bgp import ttl_security_mismatch as mod
    from nika.failures.routing_control_plane.bgp.ttl_security_mismatch import (
        BGPTtlSecurityMismatch,
        BGPTtlSecurityMismatchParams,
    )
    from nika.platforms.frr import FrrFaultOps
    from nika.platforms.srlinux import SrLinuxFaultOps

    state = {
        "running_config": (
            "router bgp 65001\n"
            " neighbor 10.0.0.2 remote-as 65002\n"
            " neighbor 10.0.0.2 ttl-security hops 1\n"
            " neighbor 10.0.0.3 remote-as 65003\n"
            "!\n"
        )
    }

    def execute(node: str, command: str, **kwargs):
        assert node == "r1"
        if "show running-config" in command:
            return state["running_config"]
        if "show bgp neighbors json" in command:
            return json.dumps(
                {
                    "10.0.0.2": {"bgpState": "Established"},
                    "10.0.0.3": {"bgpState": "Established"},
                }
            )
        return ""

    runtime = SimpleNamespace(exec=execute)
    net_env = SimpleNamespace(
        backend="kathara",
        machine_identities={"r1": SimpleNamespace(capabilities=("frr", "bgp"))},
    )
    failure = BGPTtlSecurityMismatch()
    failure.net_env = net_env
    failure.runtime = runtime
    failure._healthy_peers = {"10.0.0.2", "10.0.0.3"}

    ops = FrrFaultOps(runtime, "r1")
    assert ops.bgp_ttl_security_enabled() is False
    assert ops.bgp_ttl_secured_neighbors() == {"10.0.0.2"}

    monkeypatch.setattr(mod, "wait_for_peers", lambda _est, _host, _base: True)
    monkeypatch.setattr(failure, "_established", lambda _host: {"10.0.0.2", "10.0.0.3"})

    params = BGPTtlSecurityMismatchParams(host_name="r1")
    partial = failure.recover_fault(params)
    assert partial["verified"] is False

    state["running_config"] = (
        "router bgp 65001\n"
        " neighbor 10.0.0.2 remote-as 65002\n"
        " neighbor 10.0.0.3 remote-as 65003\n"
        "!\n"
    )
    assert ops.bgp_ttl_secured_neighbors() == set()
    full = failure.recover_fault(params)
    assert full["verified"] is True

    SrLinuxFaultOps(SimpleNamespace(), "leaf1").check_tcp_md5_support()


def test_srlinux_set_isis_level_is_stateless_across_provider_instances() -> None:
    """Two fresh SrLinuxFaultOps instances round-trip level-2 statements via saved_config."""
    from unittest.mock import Mock

    from nika.platforms.srlinux import SrLinuxFaultOps

    api = Mock()
    api.srl_protocol_instance.side_effect = [
        {
            "name": "default",
            "interface": [
                {"interface-name": "ethernet-1/1.0", "level": [{"level-number": 2}]}
            ],
        },
        {
            "name": "default",
            "interface": [
                {"interface-name": "ethernet-1/1.0", "level": [{"level-number": 1}]}
            ],
        },
    ]
    api.srl_exec_cli.return_value = (
        "set / network-instance default protocols isis instance default "
        "interface ethernet-1/1.0 level 2 metric 10\n"
    )
    runtime = SimpleNamespace(lab_api=api)

    saved = SrLinuxFaultOps(runtime, "leaf1").set_isis_level("level-1")
    assert saved == (
        "/ network-instance default protocols isis instance default "
        "interface ethernet-1/1.0 level 2 metric 10",
    )
    restored_saved = SrLinuxFaultOps(runtime, "leaf1").set_isis_level(
        "level-2-only", saved_config=saved
    )
    assert restored_saved == ()
    restore_cmds = api.srl_configure.call_args_list[-1].args[1:]
    assert saved[0] in restore_cmds
    assert restore_cmds[-1].endswith("level-capability L2")
