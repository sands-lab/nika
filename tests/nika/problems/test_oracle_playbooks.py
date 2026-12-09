"""Contracts for the oracle solver's reference playbooks and submission rule."""

from __future__ import annotations

import json

import pytest

from nika.agents.oracle.agent import FaultVerdict, OracleAgent, StepResult, _observed
from nika.problems.base import ProblemBase
from nika.problems.registry import list_avail_problem_instances
from nika.problems.support.oracle import healthy_playbook, lacks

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
def test_confirmed_fault_submits_its_root_cause() -> None:
    verdict = _verdict(_step(None, evidence=False), _step(True))
    assert _submission(verdict) == {"is_anomaly": True, "root_causes": [CAUSE]}


def _repeated_link_agent():
    from types import SimpleNamespace

    from nika.problems.combinations import get_combination
    from nika.workflows.benchmark.load_config import normalize_benchmark_row

    row = normalize_benchmark_row(
        get_combination("redundant_links_both_lost").rows()[0]
    )
    agent = OracleAgent.__new__(OracleAgent)
    agent.session = SimpleNamespace(
        session_id="oracle-repeated",
        problem_names=list(row["problems"]),
        scenario_params={"topo_size": "s", "backend": "kathara"},
    )
    agent.scenario_name = row["scenario"]
    return agent, row


@pytest.mark.contract
def test_planned_repeated_faults_keep_both_placements():
    from nika.problems.combinations import task_placement

    agent, row = _repeated_link_agent()
    agent.planned = task_placement(row)
    verdicts = agent._faults()
    assert len(verdicts) == 2
    assert all(v.fault_type == "link_down" and v.error is None for v in verdicts)
    assert verdicts[0].root_causes != verdicts[1].root_causes


@pytest.mark.contract
def test_confirmed_repeated_faults_read_each_injection_record(monkeypatch):
    from nika.utils import session_store

    agent, row = _repeated_link_agent()
    agent.planned = None
    records = [
        {
            "status": "injected",
            "problem_name": "link_down",
            "injection_params": {"instance_key": key, "resolved_params": params},
        }
        for key, params in row["inject"].items()
    ]
    monkeypatch.setattr(
        session_store.SessionStore,
        "list_failure_injections",
        lambda self, **kw: list(reversed(records)),
    )
    verdicts = agent._faults()
    assert [v.error for v in verdicts] == [None, None]
    causes = [v.root_causes for v in verdicts]
    assert causes[0] != causes[1]
    # Placement keys stay in the controller's records, not in tool arguments.
    for verdict in verdicts:
        assert verdict.playbook is not None and verdict.playbook.steps
        for step in verdict.playbook.steps:
            if not callable(step.args):
                assert "link_down[" not in json.dumps(step.args, default=str)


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
    check = healthy_playbook(release="0.2.0").steps[0].expect

    def snapshot(anomalies: int, pairs: int = 6) -> str:
        return json.dumps(
            {"summary": {"total_pairs": pairs, "anomaly_count": anomalies}}
        )

    assert check(snapshot(0))
    assert not check(snapshot(2))
    assert not check(snapshot(0, pairs=0))
    assert not check("tool_error: timeout")


@pytest.mark.unit
def test_gateway_denial_cannot_confirm_an_absence_check() -> None:
    assert not _observed(lacks("Full"), "Access denied: shell_role_not_allowed")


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
            assert len(evidence) == 2
            assert evidence[0].args["timeout"] > 2 * period
            assert evidence[1].args["timeout"] > 3 * period
            assert f"+{3 * period}" in evidence[1].args["command"]
            assert "-W 0.1" in evidence[1].args["command"]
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
def test_sonic_peer_oracle_uses_frr_shell():
    from types import SimpleNamespace
    from nika.problems.support.oracle import router_cli

    env = SimpleNamespace(
        backend="containerlab",
        machine_identities={"peer": SimpleNamespace(capabilities=("sonic",))},
    )
    step = router_cli(
        env, "peer", "Read peer adjacencies.", frr="vtysh -c 'show bgp summary'"
    )
    assert step.tool == "exec_shell"
    assert step.args["command"] == "vtysh -c 'show bgp summary'"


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

    assert step.expect(lookups(1, 1000, 1000))
    assert not step.expect(lookups(1, 1, 1000))
    assert not step.expect(lookups(1000, 1000))
    assert not step.expect(";; Query time: 1000 msec")
    authority = next(s for s in playbook.steps if "+norecurse" in s.args["command"])
    assert authority.evidence
    assert authority.expect(answer + ";; Query time: 1 msec")
    assert not authority.expect(answer + ";; Query time: 1000 msec")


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
        session_id="host-trial",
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
