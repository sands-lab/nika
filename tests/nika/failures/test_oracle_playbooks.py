"""Contracts for the oracle solver's reference playbooks and submission rule."""

from __future__ import annotations

import json

import pytest

from nika.agents.oracle.agent import FaultVerdict, OracleAgent, StepResult
from nika.failures.base import Failure
from nika.failures.registry import failure_classes
from nika.failures.support.oracle import healthy_playbook

CAUSE = {"resource_id": "node/r1", "fault_type": "routing_service_down"}
CONTEXT = {"resources": [{"id": "node/r1", "kind": "node"}]}


def _step(passed: bool | None, *, evidence: bool = True) -> StepResult:
    return StepResult(1, "", "exec_shell", {}, evidence, None, passed, 1, "")


def _verdict(*steps: StepResult, anomaly: bool = True) -> FaultVerdict:
    causes = [CAUSE] if anomaly else []
    return FaultVerdict("x", "", anomaly, causes, steps=list(steps))


def _submission(*verdicts: FaultVerdict) -> dict:
    agent = OracleAgent.__new__(OracleAgent)
    agent.verdicts = list(verdicts)
    return agent._submission(CONTEXT)


@pytest.mark.contract
def test_every_failure_defines_an_oracle_playbook() -> None:
    missing = sorted(
        name
        for name, cls in failure_classes().items()
        if cls.oracle_playbook is Failure.oracle_playbook
    )
    assert not missing, f"failures without oracle_playbook(): {missing}"


@pytest.mark.unit
def test_submission_requires_confirmed_evidence_for_faults_and_controls():
    for anomaly in (True, False):
        confirmed = _verdict(_step(None, evidence=False), _step(True), anomaly=anomaly)
        assert _submission(confirmed) == {
            "is_anomaly": anomaly,
            "root_causes": [CAUSE] if anomaly else [],
        }
        assert _submission(_verdict(_step(False), anomaly=anomaly)) is None
        assert (
            _submission(_verdict(_step(None, evidence=False), anomaly=anomaly)) is None
        )


@pytest.mark.unit
def test_healthy_check_requires_recorded_probes_without_violations() -> None:
    step = healthy_playbook().steps[0]
    assert step.tool == "prometheus_query"
    assert step.expect(json.dumps({"value": 0}))
    assert step.expect(json.dumps([{"value": 0}]))
    assert not step.expect(json.dumps({"value": 1}))
    assert not step.expect("[]")
    assert not step.expect("tool_error: timeout")


@pytest.mark.contract
@pytest.mark.parametrize("profile", ["nokia_srlinux", "sonic"])
def test_min3clos_oracle_covers_slow_flaps_and_declared_tcp_service(profile) -> None:
    from nika.failures.registry import get_failure_class
    from nika.net_env.min3clos.lab import ContainerlabMin3Clos
    from nika.workflows.benchmark.inject_resolve import resolve_inject_params

    options = {"backend": "containerlab", "device_profile": profile}
    for failure in ("link_flap", "device_forwarding_packet_corruption"):
        cls = get_failure_class(failure)
        instance = cls(
            "min3clos",
            topology_file=ContainerlabMin3Clos(**options).topology_template(),
            **options,
        )
        params = instance.parse_params(
            resolve_inject_params(
                failure, "min3clos", "", seed=1, deploy_options=options
            )
        )
        playbook = instance.oracle_playbook(params)
        if failure == "link_flap":
            period = params.down_time + params.up_time
            evidence = [step for step in playbook.steps if step.evidence]
            up, down, loss = evidence
            tool = "sonic_exec_cli" if profile == "sonic" else "srl_exec_cli"
            assert up.tool == down.tool == tool
            for state in (up, down):
                assert state.attempts * state.interval_sec >= 2 * period
            assert loss.tool == "exec_shell"
            assert loss.args["timeout"] > 3 * period
            assert f"+{3 * period}" in loss.args["command"]
            assert "-W 0.1" in loss.args["command"]
        else:
            assert instance.net_env.servers["web"] == ["client2"]
            address = playbook.steps[0]
            assert address.args["host_name"] == "client2"
            assert "dev eth1 scope global" in address.args["command"]
            checksum = next(step for step in playbook.steps if step.evidence)
            assert (
                "before=131"
                in checksum.args({"corrupt_before": "TcpInCsumErrors 131 0.0"})[
                    "command"
                ]
            )
            assert checksum.expect("TcpInCsumErrorsDelta 5")
            assert not checksum.expect("TcpInCsumErrorsDelta 0")
            with pytest.raises(ValueError, match="baseline"):
                checksum.args({})


@pytest.mark.contract
def test_srl_area_oracle_compares_isolated_interfaces_on_the_same_link():
    from nika.agents.oracle.plan import fault_plan

    plan = fault_plan(
        "ospf_area_misconfiguration",
        "isp_dfn-bwin",
        {"backend": "containerlab", "device_profile": "nokia_srlinux", "igp": "ospf"},
        {"host_name": "hannover"},
        offline=True,
    )

    def reply(port, area="0.0.0.0", **fields):
        binding = {
            "interface-name": port,
            "admin-state": "enable",
            "oper-state": "point-to-point",
            "neighbor-count": len(fields.get("neighbor", [])),
            **fields,
        }
        instance = {"area": [{"area-id": area, "interface": [binding]}]}
        protocols = {"ospf": {"instance": [instance]}}
        return json.dumps(
            {"network-instance": [{"name": "default", "protocols": protocols}]}
        )

    *local, peer = plan.playbook.steps
    outputs = {}
    for step in local:
        port = step.args["command"].split("interface ")[1].split()[0]
        assert step.tool == "srl_exec_cli" and port != "*"
        outputs[step.save_as] = (
            reply(port, "0.0.0.66")
            if port == "ethernet-1/2.0"
            else "<warning>truncated"
        )
    args = peer.args(outputs)
    assert args["device_name"] == "frankfurt"
    assert "interface ethernet-1/3.0 " in args["command"]
    port = "ethernet-1/3.0"
    assert peer.evidence and peer.expect(reply(port), outputs)
    assert peer.expect(reply(port, neighbor=[{"adjacency-state": "init"}]), outputs)
    for invalid in (
        reply(port, "0.0.0.66"),
        reply("ethernet-1/4.0"),
        reply(port, passive=True),
        reply(port, **{"oper-state": "down"}),
        reply(port, **{"neighbor-count": 1}),
        reply(port, neighbor=[{}]),
        reply(port, **{"admin-state": "disable"}),
        reply(port, neighbor=[{"adjacency-state": "full"}]),
        "<warning>truncated",
    ):
        assert not peer.expect(invalid, outputs)
    for step in local:
        port = step.args["command"].split("interface ")[1].split()[0]
        outputs[step.save_as] = reply(port, neighbor=[{"adjacency-state": "full"}])
    with pytest.raises(ValueError, match="No isolated"):
        peer.args(outputs)


@pytest.mark.unit
def test_oracle_uses_latest_successful_injection_target(monkeypatch):
    from types import SimpleNamespace

    import nika.agents.oracle.agent as module
    from nika.utils.session_store import SessionStore

    trial_session_id = "p4_dc_gateway__p4_tcam_entry_corruption__t01"

    def record(host, status="injected"):
        return {
            "problem_name": "p4_tcam_entry_corruption",
            "status": status,
            "injection_params": {"resolved_params": {"host_name": host}},
        }

    def list_failure_injections(_store, *, session_id):
        assert session_id == trial_session_id
        return [
            record("failed", "inject_failed"),
            record("spine_1"),
            record("gateway_1"),
        ]

    monkeypatch.setattr(
        SessionStore, "list_failure_injections", list_failure_injections
    )
    selected = []

    def plan(name, scenario, options, params, **kwargs):
        selected.append(params["host_name"])
        return SimpleNamespace(playbook=healthy_playbook(), root_causes=[])

    monkeypatch.setattr(module, "fault_plan", plan)
    agent = OracleAgent.__new__(OracleAgent)
    agent.session_id = "20261207-120000-a-abcdef"
    agent.scenario_name = "p4_dc_gateway"
    agent.session = SimpleNamespace(
        session_id=trial_session_id,
        problem_names=["p4_tcam_entry_corruption"],
        scenario_params={"backend": "kathara"},
        backend="kathara",
    )
    assert len(agent._faults()) == 1
    assert selected == ["spine_1"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "profile,tool,key",
    [
        ("iosxr", "iosxr_exec", "router_name"),
        ("routeros", "routeros_exec", "router_name"),
        ("nokia_srlinux", "srl_exec_cli", "device_name"),
    ],
)
def test_native_peer_observation_requires_its_own_command(profile, tool, key):
    from types import SimpleNamespace

    from nika.failures.support.oracle import router_cli

    env = SimpleNamespace(
        machine_identities={"peer": SimpleNamespace(capabilities=(profile,))}
    )
    with pytest.raises(ValueError, match="No .* command"):
        router_cli(env, "peer", "Read peers.", frr="vtysh -c 'show bgp summary'")
    commands = {
        "iosxr": "show bgp summary",
        "routeros": "/routing bgp session print",
        "nokia_srlinux": "show network-instance default protocols bgp summary",
    }
    step = router_cli(
        env,
        "peer",
        "Read peers.",
        frr="vtysh -c 'show bgp summary'",
        iosxr_command=commands["iosxr"],
        routeros_command=commands["routeros"],
        srl_command=commands["nokia_srlinux"],
        evidence=True,
        attempts=3,
        interval_sec=0.5,
        save_as="peers",
    )
    assert step.tool == tool and step.args == {
        key: "peer",
        "command": commands[profile],
    }
    assert step.evidence and step.save_as == "peers"
    assert (step.attempts, step.interval_sec) == (3, 0.5)


@pytest.mark.unit
def test_sonic_peer_oracle_uses_native_cli():
    from types import SimpleNamespace

    from nika.failures.support.oracle import router_cli

    env = SimpleNamespace(
        backend="containerlab",
        machine_identities={"peer": SimpleNamespace(capabilities=("sonic",))},
    )
    step = router_cli(
        env, "peer", "Read peer adjacencies.", frr="vtysh -c 'show bgp summary'"
    )
    assert step.tool == "sonic_exec_cli"
    assert step.args["command"] == "vtysh -c 'show bgp summary'"


@pytest.mark.contract
def test_sonic_netmask_oracle_confirms_the_provisioned_subnet_on_the_gateway():
    from nika.agents.oracle.plan import fault_plan

    plan = fault_plan(
        "host_incorrect_netmask",
        "dc_clos",
        {"backend": "containerlab", "device_profile": "sonic", "topo_size": "s"},
        {"host_name": "client_3_2", "netmask_prefix": "8"},
        offline=True,
    )
    host, gateway = plan.playbook.steps
    observed = (
        "eth0 inet 10.0.3.13/8 scope global eth0\n"
        "--- boot config\n+ ip addr add 10.0.3.13/24 dev eth0\nlease=none"
    )
    connected = "C>* 10.0.3.0/24 is directly connected, Vlan100, weight 1, 00:00:33"
    assert host.evidence and host.expect(observed)
    assert not host.expect(observed.replace("/8", "/24"))
    assert gateway.evidence and gateway.tool == "sonic_exec_cli"
    saved = {host.save_as: observed}
    assert gateway.expect(connected, saved)
    assert not gateway.expect(connected.replace("10.0.3.", "10.0.2."), saved)
    assert not gateway.expect(connected.replace("C>*", "B>*"), saved)
    assert not gateway.expect(connected, {})


@pytest.mark.unit
def test_incorrect_ip_oracle_uses_the_lease_of_a_dhcp_host():
    from nika.agents.oracle.plan import fault_plan

    step = fault_plan(
        "host_incorrect_ip",
        "campus_lan",
        {"backend": "kathara", "topo_size": "s"},
        {"host_name": "pc_1_1_1_1"},
        offline=True,
    ).playbook.steps[0]
    observed = (
        "66: eth0    inet 10.1.1.11/24 scope global eth0\n"
        "--- boot config\ndhclient=running\n  fixed-address 10.1.1.10;\n"
        "  option subnet-mask 255.255.255.0;"
    )
    assert "fixed-address" in step.args["command"]
    assert step.expect(observed)
    assert not step.expect(observed.replace("inet 10.1.1.11", "inet 10.1.1.10"))
    assert not step.expect(observed.split("dhclient")[0] + "lease=none")


@pytest.mark.unit
def test_oracle_reports_unknown_failure(monkeypatch):
    from types import SimpleNamespace

    from nika.utils.session_store import SessionStore

    name = "unknown_failure"
    monkeypatch.setattr(
        SessionStore,
        "list_failure_injections",
        lambda *args, **kwargs: [{"problem_name": name, "status": "injected"}],
    )
    agent = OracleAgent.__new__(OracleAgent)
    agent.session_id = "20261207-120000-a-abcdef"
    agent.scenario_name = "unknown_scenario"
    agent.session = SimpleNamespace(
        session_id="unknown-trial",
        problem_names=[name],
        backend="kathara",
    )
    agent.verdicts = agent._faults()
    assert (
        "Installed oracle could not build the playbook for unknown_failure: KeyError: 'unknown_failure'"
        in agent._report()
    )
    assert agent._submission(CONTEXT) is None


@pytest.mark.contract
@pytest.mark.parametrize(
    ("scenario", "server", "name"),
    [
        ("dc_clos", "web_1", "web-1.fabric"),
        ("campus_lan", "dns_server", "web0.local"),
    ],
)
def test_dns_latency_oracle_requires_a_successful_slow_local_answer(
    scenario, server, name
):
    from nika.agents.oracle.plan import fault_plan

    playbook = fault_plan(
        "dns_lookup_latency",
        scenario,
        {"backend": "kathara", "topo_size": "s"},
        {"host_name": server},
        offline=True,
    ).playbook
    step = next(step for step in playbook.steps if "@127.0.0.1" in step.args["command"])
    assert name in step.args["command"]
    assert step.evidence
    answer = f"{name}. 3600 IN A 192.0.2.1\n"

    def lookups(*times):
        return "".join(
            f";; ->>HEADER<<- status: NOERROR\n{answer};; Query time: {ms} msec\n"
            for ms in times
        )

    assert step.expect(lookups(1, 1, 1000, 1000))
    assert not step.expect(lookups(1, 1, 1, 1000))
    assert not step.expect(lookups(1, 1000, 1000))
    assert not step.expect(lookups(1000, 1000, 1000, 1000))
    wrong_authority = lookups(1, 1000, 1000, 1000).replace("192.0.2.1", "192.0.2.9", 1)
    assert not step.expect(wrong_authority)
    authority = next(
        s for s in playbook.steps if s.args["command"].startswith("dig +norecurse")
    )
    assert authority.evidence
    assert authority.expect(answer + ";; Query time: 1 msec")
    assert not authority.expect(answer + ";; Query time: 1000 msec")


@pytest.mark.contract
def test_incast_oracle_checks_the_selected_queue_with_a_rate_override():
    from nika.agents.oracle.plan import fault_plan

    playbook = fault_plan(
        "incast_traffic_network_limitation",
        "p4_dc_fabric",
        {"backend": "kathara", "topo_size": "s"},
        {"host_name": "web_2", "port_rate": "18mbit"},
        offline=True,
    ).playbook
    check = next(s.expect for s in playbook.steps if "tc -j" in s.args["command"])

    def queue(dev, rate, limit):
        return {
            "kind": "tbf",
            "root": True,
            "dev": dev,
            "options": {"rate": rate, "burst": 2048, "limit": limit},
        }

    shallow = queue("eth0", 2250000, 16384)
    normal = queue("eth1", 2500000, 262144)
    assert check(json.dumps([normal, shallow]))
    assert not check(
        json.dumps([{**shallow, "dev": "eth1"}, {**normal, "dev": "eth0"}])
    )


@pytest.mark.unit
@pytest.mark.parametrize("platform", ["linux", "frr", "ovs", "bmv2"])
def test_shell_observation_retains_tool_and_arguments(platform):
    from types import SimpleNamespace

    from nika.failures.support.oracle import shell
    from nika.failures.support.oracle_access import native_step

    env = SimpleNamespace(
        machine_identities={"device": SimpleNamespace(capabilities=(platform,))}
    )
    step = shell("device", "ip -s link", "Read interface counters.")
    assert native_step(step, env) is step


@pytest.mark.unit
def test_sonic_observations_require_a_supported_cli_command():
    from types import SimpleNamespace

    from nika.failures.support.oracle import shell
    from nika.failures.support.oracle_access import native_step
    from nika.runtime.base import RuntimeCapabilityError

    env = SimpleNamespace(
        machine_identities={"leaf": SimpleNamespace(capabilities=("sonic",))}
    )
    step = shell(
        "leaf", "vtysh -c 'show bgp summary'", "Read BGP peer states.", evidence=True
    )
    native = native_step(step, env)
    assert native.tool == "sonic_exec_cli" and native.evidence
    assert native.args == {"device_name": "leaf", "command": step.args["command"]}
    with pytest.raises(RuntimeCapabilityError, match="No native CLI observation"):
        native_step(shell("leaf", "cat /proc/net/snmp", "Read kernel counters."), env)


@pytest.mark.unit
def test_silent_egress_oracle_compares_kernel_probe_counts() -> None:
    from nika.agents.oracle.plan import fault_plan

    plan = fault_plan(
        "silent_egress_packet_loss",
        "p4_dc_gateway",
        {"topo_size": "s"},
        {"host_name": "gateway_1", "intf_name": "eth1", "bmv2_port": 2},
        offline=True,
    )

    def capture(received: int, unread: int = 0, dropped: int = 0) -> str:
        return (
            f"{received - unread} packets captured\n"
            f"{received} packets received by filter\n"
            f"{dropped} packets dropped by kernel"
        )

    evidence = plan.playbook.steps[-1].expect
    observations = {
        "port_loss:gateway_1:eth1:out": capture(1000, unread=15),
        "port_loss:gateway_1:eth2:out": capture(1000, unread=11),
        "port_loss:spine_2:eth0:in": capture(1000, unread=1),
    }
    assert evidence(capture(980), observations)
    assert not evidence(capture(1000), observations)
    assert not evidence(
        capture(980), {**observations, "port_loss:spine_2:eth0:in": capture(981)}
    )
    with pytest.raises(ValueError, match="incomplete packet capture"):
        evidence(capture(980, dropped=20), observations)
    with pytest.raises(ValueError, match="incomplete packet capture"):
        evidence("980 packets captured\n0 packets dropped by kernel", observations)
