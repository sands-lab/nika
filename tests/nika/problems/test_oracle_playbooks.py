"""Contracts for the oracle solver's reference playbooks and submission rule."""

from __future__ import annotations

import json

import pytest

from nika.agents.oracle.agent import FaultVerdict, OracleAgent, StepResult
from nika.agents.oracle.plan import oracle_can_plan
from nika.problems.base import ProblemBase
from nika.problems.registry import list_avail_problem_instances
from nika.problems.support.oracle import healthy_playbook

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
        for name, cls in list_avail_problem_instances().items()
        if cls.oracle_playbook is ProblemBase.oracle_playbook
    )
    assert not missing, f"failures without oracle_playbook(): {missing}"


@pytest.mark.unit
def test_oracle_plans_only_installed_environments_and_failures() -> None:
    assert oracle_can_plan("dc_clos", ["link_down"])
    assert oracle_can_plan("dc_clos", ["healthy"])
    assert not oracle_can_plan("dc_clos", ["no_such_failure"])
    # Release 0.1.0's environments run only on its pinned engine.
    assert not oracle_can_plan("p4_bloom_filter", ["bmv2_switch_down"], release="0.1.0")


@pytest.mark.unit
def test_confirmed_fault_submits_its_root_cause() -> None:
    verdict = _verdict(_step(None, evidence=False), _step(True))
    assert _submission(verdict) == {"is_anomaly": True, "root_causes": [CAUSE]}


@pytest.mark.unit
@pytest.mark.parametrize("steps", [(_step(False),), (_step(None, evidence=False),)])
def test_unconfirmed_fault_abstains(steps) -> None:
    assert _submission(_verdict(*steps)) is None


@pytest.mark.unit
def test_healthy_control_reports_healthy_only_when_confirmed() -> None:
    assert _submission(_verdict(_step(True), anomaly=False)) == {
        "is_anomaly": False,
        "root_causes": [],
    }
    assert _submission(_verdict(_step(False), anomaly=False)) is None


@pytest.mark.unit
def test_healthy_check_reads_pingmesh_summary() -> None:
    check = healthy_playbook().steps[0].expect

    def snapshot(anomalies: int, pairs: int = 6) -> str:
        return json.dumps(
            {"summary": {"total_pairs": pairs, "anomaly_count": anomalies}}
        )

    assert check(snapshot(0))
    assert not check(snapshot(2))
    assert not check(snapshot(0, pairs=0))
    assert not check("tool_error: timeout")


@pytest.mark.contract
@pytest.mark.parametrize("profile", ["nokia_srlinux", "sonic"])
def test_min3clos_oracle_covers_slow_flaps_and_declared_tcp_service(profile) -> None:
    from nika.net_env.min3clos.lab import ContainerlabMin3Clos
    from nika.problems.registry import get_problem_class
    from nika.workflows.benchmark.inject_resolve import resolve_inject_params

    options = {"backend": "containerlab", "device_profile": profile}
    for failure in ("link_flap", "device_forwarding_packet_corruption"):
        cls = get_problem_class(failure)
        problem = cls(
            "min3clos",
            topology_file=ContainerlabMin3Clos(**options).topology_template(),
            **options,
        )
        params = problem.parse_params(
            resolve_inject_params(failure, "min3clos", "", seed=1, isp_options=options)
        )
        playbook = problem.oracle_playbook(params)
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
            assert problem.net_env.servers["web"] == ["client2"]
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


@pytest.mark.unit
def test_oracle_uses_latest_successful_injection_target(monkeypatch):
    from types import SimpleNamespace
    from nika.utils.session_store import SessionStore
    import nika.agents.oracle.agent as module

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
def test_sonic_peer_oracle_uses_native_cli():
    from types import SimpleNamespace
    from nika.problems.support.oracle import router_cli

    env = SimpleNamespace(
        backend="containerlab",
        machine_identities={"peer": SimpleNamespace(capabilities=("sonic",))},
    )
    step = router_cli(
        env, "peer", "Read peer adjacencies.", frr="vtysh -c 'show bgp summary'"
    )
    assert step.tool == "sonic_exec_cli"
    assert step.args["command"] == "vtysh -c 'show bgp summary'"


@pytest.mark.unit
def test_oracle_reports_unavailable_archived_playbook(monkeypatch):
    from types import SimpleNamespace
    from nika.utils.session_store import SessionStore

    name = "archived_failure"
    monkeypatch.setattr(
        SessionStore,
        "list_failure_injections",
        lambda *args, **kwargs: [{"problem_name": name, "status": "injected"}],
    )
    agent = OracleAgent.__new__(OracleAgent)
    agent.session_id = "20261207-120000-a-abcdef"
    agent.scenario_name = "archived_scenario"
    agent.session = SimpleNamespace(
        session_id="archived-trial",
        problem_names=[name],
        benchmark_version="archived",
        backend="kathara",
    )
    agent.verdicts = agent._faults()
    assert (
        "Installed oracle could not build the playbook for archived_failure in release archived"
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

    from nika.problems.support.oracle import shell
    from nika.problems.support.oracle_access import native_step

    env = SimpleNamespace(
        machine_identities={"device": SimpleNamespace(capabilities=(platform,))}
    )
    step = shell("device", "ip -s link", "Read interface counters.")
    assert native_step(step, env) is step


@pytest.mark.unit
def test_sonic_observations_require_a_supported_cli_command():
    from types import SimpleNamespace

    from nika.problems.support.oracle import shell
    from nika.problems.support.oracle_access import native_step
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
