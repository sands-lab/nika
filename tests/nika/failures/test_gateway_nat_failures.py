import pytest

from nika.failures.registry import get_failure_class
from nika.net_env.p4_dc_gateway.l4_lb import L4GatewayState, bucket_for
from nika.workflows.benchmark.inject_resolve import resolve_inject_params

pytestmark = pytest.mark.unit


def test_gateway_and_nat_failures_register() -> None:
    names = (
        "lb_pending_connection_update_race",
        "icmp_frag_needed_filter_misconfiguration",
        "snat_port_pool_exhaustion",
        "nat_mapping_removed_without_drain",
    )
    assert all(get_failure_class(name) is not None for name in names)


def test_l4_state_is_deterministic_and_capacity_bounded() -> None:
    flow_a = ("192.0.2.10", "20.0.0.1", 20000, 80, 6)
    flow_b = ("192.0.2.10", "20.0.0.1", 20001, 80, 6)
    assert bucket_for(flow_a) == bucket_for(flow_a)
    state = L4GatewayState(capacity=1)
    state.learn(flow_a, "10.0.1.11")
    assert state.learn(flow_b, "10.0.1.12") == flow_a
    assert state.occupancy == 1


def test_safe_update_pins_pending_flow_to_old_version() -> None:
    flow = ("192.0.2.10", "20.0.0.1", 20000, 80, 6)
    state = L4GatewayState()
    state.pending[flow] = state.pool_version
    state.safe_update()
    assert state.pool_version == 2
    assert state.version_for(flow) == 1


def test_nat_benchmark_params_use_routed_branch_aliases() -> None:
    params_s = resolve_inject_params(
        "nat_mapping_removed_without_drain", "enterprise_branch", "s", seed=1
    )
    assert params_s["nat_ip_a"] == "198.18.1.10"
    assert params_s["nat_ip_b"] == "198.18.1.11"
    assert params_s["wan_interface"] == "eth2"

    params_m = resolve_inject_params(
        "nat_mapping_removed_without_drain", "enterprise_branch", "m", seed=1
    )
    assert params_m["wan_interface"] == "eth3"


def test_gateway_benchmark_params_target_the_gateway() -> None:
    params = resolve_inject_params(
        "lb_connection_state_exhaustion", "p4_dc_gateway", "s", seed=1
    )
    assert params == {"host_name": "gateway_1", "max_connections": "4"}


def test_capped_learner_keeps_established_pins_and_refuses_new_ones(monkeypatch):
    from nika.failures.service_networking.gateway import LbConnectionStateExhaustion
    from nika.net_env.p4_dc_gateway import l4_lb

    problem = LbConnectionStateExhaustion("p4_dc_gateway", offline=True)
    # The learner status below stands in for the lab.
    problem.runtime = object()
    params = problem.resolve_params({"max_connections": 4})
    status = {"max_connections": 4, "age_sec": 1, "insert_failures": 12}
    monkeypatch.setattr(l4_lb, "learner_status", lambda *_: status)
    problem._insert_failures = 12
    # Keep-alive sessions learned before the cap stay pinned above it.
    for learned, failures, verified in (
        (16, 12, False),
        (16, 13, True),
        (4, 13, True),
        (3, 13, False),
    ):
        status.update(learned=learned, insert_failures=failures)
        assert problem.verify_fault(params)["verified"] is verified
    status["max_connections"] = 256
    assert problem.verify_fault(params)["verified"] is False


def test_capped_table_oracle_accepts_pins_above_the_cap():
    from nika.failures.registry import create_failure

    problem = create_failure(
        ["lb_connection_state_exhaustion"], "p4_dc_gateway", offline=True, topo_size="s"
    )
    params = problem.resolve_params({"host_name": "gateway_1", "max_connections": 4})
    steps = problem.oracle_playbook(params).steps
    assert "status.json" in steps[0].args["command"]
    assert steps[0].attempts == 1
    step = steps[-1]
    assert step.tool == "p4rt_exec"
    rows = ['"set_lb_dip"\n' * n for n in (0, 3, 4, 16)]
    assert [step.expect(row) for row in rows] == [False, False, True, True]


def test_lb_race_oracle_checks_config_and_starts_sessions_before_status_poll():
    import json

    from nika.failures.registry import create_failure

    problem = create_failure(
        ["lb_pending_connection_update_race"],
        "p4_dc_gateway",
        offline=True,
        topo_size="s",
    )
    params = problem.resolve_params(
        {"host_name": "gateway_1", "learning_delay_ms": 8000, "seed": 1}
    )
    steps = problem.oracle_playbook(params).steps
    config_step, session_step, status_step = steps[0], steps[1], steps[2]

    assert "config.json" in config_step.args["command"]
    assert config_step.evidence is True
    assert config_step.attempts == 1
    assert not config_step.expect(json.dumps({"learning_delay_ms": 5}))
    assert config_step.expect(json.dumps({"learning_delay_ms": 8000}))

    assert "portal-session" in session_step.args["command"]
    assert session_step.args["host_name"] == "client_1"

    assert "status.json" in status_step.args["command"]
    assert status_step.evidence is True
    assert status_step.attempts == 5
    assert status_step.interval_sec == 4
    # Pre-inject last_learn_ms=8 and healthy sham both fail status_check.
    assert not status_step.expect(
        json.dumps(
            {
                "learning_delay_ms": 8000,
                "last_learn_ms": 8,
                "learned": 2,
                "max_connections": 256,
            }
        )
    )
    assert not status_step.expect(
        json.dumps(
            {
                "learning_delay_ms": 5,
                "last_learn_ms": 8000,
                "learned": 2,
                "max_connections": 256,
            }
        )
    )
    assert status_step.expect(
        json.dumps(
            {
                "learning_delay_ms": 8000,
                "last_learn_ms": 8010,
                "learned": 2,
                "max_connections": 256,
            }
        )
    )
