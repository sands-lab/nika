"""Recovery keeps original policy options and reports failed quota restoration."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nika.failures.endpoint_application import transport, transport_helpers
from nika.failures.routing_control_plane.bgp.asn_misconfig import (
    BGPAsnMisconfig,
    BGPAsnMisconfigParams,
)
from nika.failures.routing_control_plane.bgp.missing_route_advertisement import (
    BGPMissingAdvertise,
    BGPMissingAdvertiseParams,
)
from nika.failures.service_networking import gateway

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("original", [0, 1_000_000_000])
def test_cpu_quota_round_trip_preserves_unlimited_and_limited_containers(
    monkeypatch, original
):
    from nika.failures.support import cpu_quota_helpers as cpu

    config = {"NanoCpus": original, "CpuPeriod": 0, "CpuQuota": 0}
    container = SimpleNamespace(attrs={"HostConfig": config}, reload=lambda: None)
    container.update = lambda cpu_period, cpu_quota: config.update(
        CpuPeriod=cpu_period, CpuQuota=cpu_quota
    )
    runtime = SimpleNamespace(get_container=lambda _: container)

    def update_nano(_, data):
        # Docker ignores zero in a NanoCPUs update.
        if data["NanoCPUs"]:
            config["NanoCpus"] = data["NanoCPUs"]

    monkeypatch.setattr(cpu, "_update_container_resources", update_nano)
    cpu.set_nano_cpus(runtime, "host", 50_000_000)
    assert cpu.read_nano_cpus(runtime, "host") == 50_000_000
    cpu.set_nano_cpus(runtime, "host", original)
    assert cpu.read_nano_cpus(runtime, "host") == original


def test_bgp_recovery_retains_all_vrf_network_options(monkeypatch):
    config = (
        "router bgp 65000\n"
        " neighbor 203.0.113.1 remote-as 65001\n"
        " address-family ipv4 unicast\n"
        "  network 192.0.2.0/24 route-map EXPORT\n"
        " exit-address-family\n!\n"
        "router bgp 65000 vrf blue\n"
        " address-family ipv4 unicast\n"
        "  network 198.51.100.0/24 route-map LAN\n"
        " exit-address-family\n!\n"
    )
    runtime = SimpleNamespace(backend="kathara", exec=Mock(return_value=config))
    failure = object.__new__(BGPMissingAdvertise)
    failure.runtime = runtime
    failure.scenario_name = "dc_clos"
    failure._advertise_running = config
    monkeypatch.setattr(
        "nika.failures.routing_control_plane.bgp.missing_route_advertisement.router_fault_ops",
        lambda *args: None,
    )
    params = BGPMissingAdvertiseParams(host_name="edge")
    assert failure.recover_fault(params)["verified"]
    commands = [call.args[1] for call in runtime.exec.call_args_list]
    assert all("remote-as" not in cmd for cmd in commands)
    assert any("network 192.0.2.0/24 route-map EXPORT" in cmd for cmd in commands)
    assert any(
        "router bgp 65000 vrf blue" in cmd
        and "network 198.51.100.0/24 route-map LAN" in cmd
        for cmd in commands
    )


def test_snat_recovery_preserves_rules_added_before_and_after_injection(monkeypatch):
    old_rule = "ip protocol tcp ip saddr 10.1.40.0/24 snat to 198.18.1.10:40000-40063 # handle 4"
    new_rule = old_rule.replace("handle 4", "handle 9")
    later_rule = old_rule.replace("handle 4", "handle 15")
    runtime = SimpleNamespace(
        exec=Mock(
            side_effect=[
                old_rule,
                "",
                old_rule + "\n" + new_rule,
                old_rule + "\n" + new_rule + "\n" + later_rule,
                old_rule + "\n" + later_rule,
            ]
        )
    )
    failure = object.__new__(gateway.SnatPortPoolExhaustion)
    failure.runtime = runtime
    removed = []
    monkeypatch.setattr(gateway, "native_fault_ops", lambda *args: None)

    def checked(rt, host, cmd):
        if cmd.startswith("nft -a list chain"):
            return rt.exec(host, cmd)
        removed.append(cmd)

    monkeypatch.setattr(gateway, "checked_exec", checked)
    params = gateway.SnatPortPoolExhaustionParams(public_ip="198.18.1.10")
    gateway.SnatPortPoolExhaustion.inject_fault.__wrapped__(failure, params)
    assert failure.recover_fault(params)["verified"]
    assert removed == ["nft delete rule ip nat POSTROUTING handle 9"]


def test_receiver_quota_failure_is_reported_after_workload_cleanup(monkeypatch):
    failure = object.__new__(transport.ReceiverResourceContention)
    failure.scenario_name = "other"
    failure.runtime = object()
    failure._receiver_quota_applied = True
    failure._original_nano_cpus = 0
    failure._archive = {}
    cleanup = Mock()
    monkeypatch.setattr(
        transport,
        "set_nano_cpus",
        Mock(side_effect=RuntimeError("quota update rejected")),
    )
    monkeypatch.setattr(transport, "_remove_archive_job", cleanup)
    monkeypatch.setattr(transport, "container_commands", lambda *args: [])
    monkeypatch.setattr(transport.time, "sleep", lambda *args: None)
    params = transport.ReceiverResourceContentionParams(host_name="host")
    result = failure.recover_fault(params)
    assert result["verified"] is False
    assert result["details"]["workload_gone"] is True
    assert result["details"]["quota_error"] == "quota update rejected"
    cleanup.assert_called_once()


def test_sender_contention_presence_survives_stale_process_listing(monkeypatch):
    # docker top can return a PID list taken before every gzip worker turned
    # over; the long-lived driver still shows the batch is running.
    failure = object.__new__(transport.SenderResourceContention)
    failure.runtime = object()
    failure._injected_nano_cpus = 50_000_000
    listing = [
        f"python3 {transport._CPU_HTTP_SERVER} 80",
        f"python3 {transport_helpers._ARCHIVE_JOB} run --duration 0",
    ]
    monkeypatch.setattr(transport, "container_commands", lambda *args: listing)
    monkeypatch.setattr(transport, "read_nano_cpus", lambda *args: 50_000_000)
    params = transport.SenderResourceContentionParams(host_name="web")
    assert failure.verify_fault(params)["verified"] is True
    listing.pop()
    assert failure.verify_fault(params)["verified"] is False


def test_service_recovery_requires_own_injection_snapshot():
    from nika.failures.management_orchestration_plane.sdn import (
        SDNControllerCrash,
        SDNControllerCrashParams,
    )
    from nika.failures.routing_control_plane.node_services import (
        RoutingServiceDown,
        RoutingServiceDownParams,
    )

    for cls, params in (
        (RoutingServiceDown, RoutingServiceDownParams(host_name="router")),
        (SDNControllerCrash, SDNControllerCrashParams(host_name="onos")),
    ):
        failure = object.__new__(cls)
        failure.runtime = SimpleNamespace(exec=Mock())
        assert failure.recover_fault(params)["verified"] is False
        failure.runtime.exec.assert_not_called()


def test_asn_recovery_rejects_missing_original_vrf(monkeypatch):
    default = "router bgp 65000\n neighbor 192.0.2.1 remote-as 65001\n!\n"
    original = default + "router bgp 65000 vrf blue\n redistribute connected\n!\n"
    failure = object.__new__(BGPAsnMisconfig)
    failure.runtime = SimpleNamespace(
        backend="kathara", exec=Mock(return_value=default)
    )
    failure._orig_asn = 65000
    failure._asn_running_config = original
    failure._asn_config_files = {}
    failure._running_asn = lambda host: 65000
    monkeypatch.setattr(
        "nika.failures.routing_control_plane.bgp.asn_misconfig.router_fault_ops",
        lambda *args: None,
    )
    result = failure.recover_fault(BGPAsnMisconfigParams(host_name="edge"))
    assert result["verified"] is False


def _sdn_cap_stub(**overrides):
    """Build a test stub satisfying ``SdnFabricCapability`` with targeted overrides."""
    from nika.net_env.sdn_l3_clos.capabilities import SdnFabricAdapter

    adapter = SdnFabricAdapter(SimpleNamespace())
    for name, value in overrides.items():
        setattr(adapter, name, value)
    return adapter


@pytest.mark.parametrize("rediscovery_succeeds", [False, True])
def test_controller_recovery_restores_listeners_after_policy_replay(
    monkeypatch, rediscovery_succeeds
):
    from nika.failures.management_orchestration_plane import sdn
    from nika.net_env.sdn_l3_clos.topology_model import build_clos_fabric_model

    target = "tcp:172.31.0.100:6653"
    state = {"leaf_1": {"target": target, "is_connected": "true"}}
    failure = object.__new__(sdn.SDNControllerCrash)
    failure.runtime = object()
    failure.net_env = SimpleNamespace(model=build_clos_fabric_model("s"))
    failure._controller_was_running = True
    failure._controller_ports = [6633]
    failure._controller_policy = ([{"deviceId": "of:1"}], [])
    failure._controller_apps = set()
    failure._controller_switch_state = {
        "leaf_1": {"target": target, "is_connected": "false"}
    }
    restored_ports = []

    def command(runtime, node, text):
        if node == "leaf_1":
            state[node]["is_connected"] = "false"

    sdn_cap = _sdn_cap_stub(
        wait_for_onos=lambda *args, **kwargs: True,
        wait_for_of_sessions=lambda *args, **kwargs: rediscovery_succeeds,
        switch_controller_state=lambda *args: state,
        get_openflow_listen_ports=lambda runtime: [6633],
        set_openflow_listen_ports=lambda runtime, ports: restored_ports.append(ports),
    )
    failure.net_env = SimpleNamespace(
        model=build_clos_fabric_model("s"),
        sdn_fabric_capability=lambda: sdn_cap,
    )
    monkeypatch.setattr(sdn, "checked_exec", command)
    monkeypatch.setattr(sdn, "_rest_policy_present", lambda *args: False)
    monkeypatch.setattr(sdn, "_restore_rest_policy", lambda *args: True)
    monkeypatch.setattr(sdn, "_restore_onos_apps", lambda *args: True)
    monkeypatch.setattr(
        sdn,
        "_tcp_listening",
        lambda runtime, host, port: (
            port != 6653 and (port != 8181 or rediscovery_succeeds)
        ),
    )
    monkeypatch.setattr(
        sdn, "wait_until", lambda predicate, *args, **kwargs: bool(predicate())
    )
    result = failure.recover_fault(sdn.SDNControllerCrashParams(host_name="onos"))
    assert result["verified"] is rediscovery_succeeds
    assert restored_ports == [[6633, 6653], [6633]]
    assert state["leaf_1"]["is_connected"] == "false"
    assert state["leaf_1"]["target"] == target


def test_controller_recovery_replays_lost_groups_before_flows(monkeypatch):
    from nika.failures.management_orchestration_plane import sdn

    flow = {
        "deviceId": "of:1",
        "priority": 1000,
        "selector": {"criteria": []},
        "treatment": {"instructions": [{"type": "GROUP", "groupId": "1"}]},
    }
    group = {
        "deviceId": "of:1",
        "type": "SELECT",
        "appCookie": "0x1",
        "groupId": "1",
        "buckets": [],
    }
    saved = ([flow], [group])
    batches = []
    monkeypatch.setattr(sdn, "_saved_rest_policy", Mock(side_effect=[([], []), saved]))
    sdn_cap = SimpleNamespace(
        onos_batch_resilient=lambda runtime, ops, **kwargs: batches.extend(ops)
    )
    assert sdn._restore_rest_policy(object(), sdn_cap, saved)
    assert [path for method, path, body in batches] == [
        "/onos/v1/groups/of:1",
        "/onos/v1/flows/of:1",
    ]
    assert batches[0][2]["appCookie"] == "0x1"
    assert batches[1][2] == flow


@pytest.mark.parametrize("existing_af", [False, True])
def test_srl_recovery_removes_an_injected_neighbor_policy_override(existing_af):
    policy = "set / routing-policy policy BASE default-action policy-result accept"
    neighbor = "set / network-instance default protocols bgp neighbor 192.0.2.1 peer-group PEERS"
    original_bgp = neighbor
    if existing_af:
        original_bgp += "\nset / network-instance default protocols bgp neighbor 192.0.2.1 afi-safi ipv4-unicast admin-state enable"
    runtime = SimpleNamespace(
        backend="containerlab",
        exec=Mock(
            side_effect=[
                "set / routing-policy policy CLOS01-OUT default-action policy-result next-policy",
                "OK",
                policy,
                original_bgp,
            ]
        ),
    )
    failure = object.__new__(BGPMissingAdvertise)
    failure.runtime = runtime
    failure.net_env = SimpleNamespace(
        machine_identities={"leaf1": SimpleNamespace(capabilities=("nokia_srlinux",))}
    )
    failure._advertise_srl = {
        "routing-policy": (policy,),
        "network-instance default protocols bgp": tuple(
            sorted(original_bgp.splitlines())
        ),
    }
    result = failure.recover_fault(BGPMissingAdvertiseParams(host_name="leaf1"))
    assert result["verified"] is True
    script = runtime.exec.call_args_list[1].args[1]
    remove_override = (
        "delete /network-instance default protocols bgp neighbor 192.0.2.1 afi-safi ipv4-unicast"
        + (" export-policy" if existing_af else "")
    )
    assert remove_override in script.splitlines()
    assert script.index(remove_override) < script.index(
        "delete /routing-policy policy CLOS01-OUT"
    )


def test_nat_recovery_preserves_an_unrelated_rule_with_a_shared_handle_prefix(
    monkeypatch,
):
    unrelated = "ip saddr 10.2.0.0/24 snat to 198.18.2.10 # handle 10"
    owned = "ip saddr 10.1.40.0/24 snat to 198.18.1.10 # handle 1"
    chain = unrelated + "\n" + owned
    runtime = SimpleNamespace(exec=Mock(side_effect=["", chain, "", "", "", chain]))
    failure = object.__new__(gateway.NatMappingRemovedWithoutDrain)
    failure.runtime = runtime
    restored = []
    monkeypatch.setattr(gateway, "native_fault_ops", lambda *args: None)
    monkeypatch.setattr(
        gateway.IPv4Snapshot, "capture", lambda *args: SimpleNamespace(restore=Mock())
    )
    monkeypatch.setattr(
        gateway, "checked_exec", lambda rt, host, cmd: restored.append(cmd)
    )
    params = gateway.NatMappingRemovedWithoutDrainParams(
        nat_ip_a="198.18.1.10", nat_ip_b="198.18.1.11", wan_interface="eth0"
    )
    gateway.NatMappingRemovedWithoutDrain.inject_fault.__wrapped__(failure, params)
    assert failure.recover_fault(params)["verified"]
    assert restored == [
        "nft replace rule ip nat POSTROUTING handle 1 " + owned.split(" # handle")[0]
    ]


@pytest.mark.parametrize(
    ("observation", "stopped"),
    [
        ("pgrep_status=1", True),
        ("14 [karaf] <defunct>\npgrep_status=0", True),
        ("15 java -Dkaraf.home=/opt/onos\npgrep_status=0", False),
        ("pgrep: unavailable\npgrep_status=127", False),
        ("", False),
        (TimeoutError("controller unreachable"), False),
    ],
)
def test_controller_crash_requires_an_observed_process_exit(observation, stopped):
    from nika.failures.management_orchestration_plane import sdn

    failure = object.__new__(sdn.SDNControllerCrash)
    failure.runtime = SimpleNamespace(exec=Mock(side_effect=[observation]))
    result = failure.verify_fault(sdn.SDNControllerCrashParams(host_name="onos"))
    assert result["verified"] is stopped


def test_controller_already_down_does_not_require_rest_snapshots(monkeypatch):
    from nika.failures.management_orchestration_plane import sdn

    failure = object.__new__(sdn.SDNControllerCrash)
    failure.runtime = SimpleNamespace(exec=Mock())
    failure.net_env = SimpleNamespace(
        sdn_fabric_capability=lambda: _sdn_cap_stub(
            switch_controller_state=lambda *args: {}
        )
    )
    failure.verify_fault = Mock(return_value={"verified": True})
    policy = Mock(side_effect=AssertionError("The stopped controller has no REST API"))
    monkeypatch.setattr(sdn, "_saved_rest_policy", policy)
    params = sdn.SDNControllerCrashParams(host_name="onos")
    sdn.SDNControllerCrash.inject_fault.__wrapped__(failure, params)
    assert failure.recover_fault(params)["verified"]
    policy.assert_not_called()
    assert failure.runtime.exec.call_count == 1


def test_listener_recovery_preserves_an_existing_channel_block(monkeypatch):
    from nika.failures.management_orchestration_plane import sdn

    state = {"leaf_1": {"target": "tcp:172.31.0.100:6653", "is_connected": "false"}}
    failure = object.__new__(sdn.SouthboundPortMismatch)
    failure.runtime = object()
    sdn_cap = _sdn_cap_stub(
        switch_controller_state=lambda *args: state,
        set_openflow_listen_ports=lambda *args: None,
        get_openflow_listen_ports=lambda *args: [6633, 6653],
    )
    failure.net_env = SimpleNamespace(sdn_fabric_capability=lambda: sdn_cap)
    failure._original_listen_ports = [6633, 6653]
    failure._original_switch_state = state
    monkeypatch.setattr(sdn, "_tcp_listening", lambda *args: True)
    monkeypatch.setattr(
        sdn, "wait_until", lambda predicate, *args, **kwargs: bool(predicate())
    )
    assert failure.recover_fault(sdn.SouthboundPortMismatchParams(host_name="onos"))[
        "verified"
    ]
    assert state["leaf_1"]["is_connected"] == "false"


def test_asn_recovery_restores_the_config_when_the_change_stops_halfway(monkeypatch):
    class Router:
        profile = "routeros"
        asn = 65000

        def bgp_asn(self):
            return self.asn

        def save_config(self):
            return "saved"

        def set_bgp_asn(self, asn):
            if self.asn != 65000:
                self.asn = None
                raise RuntimeError("connection lost after removing the instance")
            self.asn = asn

        def restore_config(self, saved):
            assert saved == "saved"
            self.asn = 65000

    router = Router()
    failure = object.__new__(BGPAsnMisconfig)
    failure.logger = Mock()
    failure.runtime = SimpleNamespace(backend="kathara")
    monkeypatch.setattr(
        "nika.failures.routing_control_plane.bgp.asn_misconfig.router_fault_ops",
        lambda *args: router,
    )
    params = BGPAsnMisconfigParams(host_name="edge")
    failure._inject_asn_misconfig_native(params, router)
    assert failure.recover_fault(params)["verified"] is True
    assert router.asn == 65000
