"""Recovery ordering, retry, and registry contracts."""

from types import SimpleNamespace

import pytest

from nika.problems.multi import MultiFaultParams, MultiFaultProblem

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def environment_health(monkeypatch):
    monkeypatch.setattr(
        "nika.problems.support.recovery.verify_recovered_environment",
        lambda env: {"verified": True},
    )


def composite(faults):
    for fault in faults:
        fault.MULTI_INJECT_DWELL_SEC = 0
    problem = object.__new__(MultiFaultProblem)
    problem.net_env = SimpleNamespace()
    problem.sub_faults = faults
    problem.problem_names = [fault.root_cause_name for fault in faults]
    problem.root_cause_name = problem.problem_names
    problem._recovery_pending = []
    problem._recovery_health_pending = False
    problem._resolved_params = MultiFaultParams()
    problem.check_runtime_compatible = lambda **kw: None
    problem.check_native_targets = lambda *args, **kw: None
    return problem


def test_partial_injection_recovers_attempted_faults_in_reverse_order():
    events = []

    def fault(name, fail=False):
        def inject():
            events.append(f"inject {name}")
            if fail:
                raise RuntimeError("partial injection")

        def recover():
            events.append(f"recover {name}")
            return {"verified": True}

        return SimpleNamespace(
            root_cause_name=name, inject_fault=inject, recover_fault=recover
        )

    problem = composite([fault("first"), fault("second", fail=True), fault("third")])
    with pytest.raises(RuntimeError, match="partial injection"):
        problem.inject_fault()
    assert problem.recover_fault()["verified"]
    assert problem.recover_fault()["verified"]
    assert events == [
        "inject first",
        "inject second",
        "recover second",
        "recover first",
    ]


def test_failed_recovery_preserves_snapshot_order_for_retry():
    events = []
    attempts = iter([False, True])
    first = SimpleNamespace(
        root_cause_name="first",
        inject_fault=lambda: None,
        recover_fault=lambda: events.append("first") or {"verified": True},
    )
    second = SimpleNamespace(
        root_cause_name="second",
        inject_fault=lambda: None,
        recover_fault=lambda: events.append("second") or {"verified": next(attempts)},
    )
    problem = composite([first, second])
    problem.inject_fault()
    assert problem.recover_fault()["verified"] is False
    assert events == ["second"]
    assert problem.recover_fault()["verified"] is True
    assert events == ["second", "second", "first"]


def test_registered_and_legacy_failures_define_recovery():
    from nika.problems.registry import list_avail_problem_instances
    from nika.problems.base import ProblemBase
    from nika.problems.compat.v010 import (
        FAILURES,
        SCENARIO_FAILURE_OVERRIDES,
        RELEASE_FAILURE_OVERRIDES,
    )

    classes = set(list_avail_problem_instances().values())
    classes.update(FAILURES.values())
    classes.update(SCENARIO_FAILURE_OVERRIDES.values())
    classes.update(RELEASE_FAILURE_OVERRIDES.values())
    missing = sorted(
        cls.__name__
        for cls in classes
        if not callable(getattr(cls, "recover_fault", None))
        or cls.recover_fault is ProblemBase.recover_fault
    )
    assert missing == []


def test_pending_composite_injection_cannot_overwrite_recovery_snapshots():
    state = {"value": "healthy"}
    saved = {}

    def inject():
        saved["value"] = state["value"]
        state["value"] = "fault"

    def recover():
        state["value"] = saved["value"]
        return {"verified": True}

    child = SimpleNamespace(
        root_cause_name="fault", inject_fault=inject, recover_fault=recover
    )
    problem = composite([child])
    problem.inject_fault()
    with pytest.raises(RuntimeError, match="Recover pending injections"):
        problem.inject_fault()
    assert problem.recover_fault()["verified"]
    assert state["value"] == "healthy"
    problem.inject_fault()
    assert problem.recover_fault()["verified"]
    assert state["value"] == "healthy"


def test_combination_defers_health_until_both_artifacts_are_restored(monkeypatch):
    from nika.problems.support.recovery import recovery_checks_health

    active, order = set(), []

    def fault(name):
        def recover():
            assert not recovery_checks_health()
            active.remove(name)
            order.append(name)
            return {"verified": True}

        return SimpleNamespace(
            root_cause_name=name,
            inject_fault=lambda: active.add(name),
            recover_fault=recover,
        )

    def healthy(env):
        assert not active
        assert recovery_checks_health()
        order.append("healthy")
        return {"verified": True}

    monkeypatch.setattr(
        "nika.problems.support.recovery.verify_recovered_environment", healthy
    )
    problem = composite([fault("first"), fault("second")])
    problem.inject_fault()
    assert problem.recover_fault()["verified"]
    assert problem.recover_fault()["verified"]
    assert order == ["second", "first", "healthy"]


def test_failed_final_health_check_is_retried_without_reverting(monkeypatch):
    restored = []
    checks = iter([RuntimeError("service still down"), {"verified": True}])

    def health(env):
        result = next(checks)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(
        "nika.problems.support.recovery.verify_recovered_environment", health
    )
    faults = [
        SimpleNamespace(
            root_cause_name=name,
            inject_fault=lambda: None,
            recover_fault=lambda name=name: restored.append(name) or {"verified": True},
        )
        for name in ("first", "second")
    ]
    problem = composite(faults)
    problem.inject_fault()
    result = problem.recover_fault()
    assert result["verified"] is False
    assert result["details"]["pending"] == []
    assert "service still down" in result["details"]["environment_health"]["error"]
    assert problem.recover_fault()["verified"] is True
    assert restored == ["second", "first"]


def test_repeated_failures_keep_one_parameter_key_per_placement():
    from nika.problems.multi import fault_instance_keys

    assert fault_instance_keys(["link_down", "bgp_acl_block", "link_down"]) == [
        "link_down[1]",
        "bgp_acl_block",
        "link_down[2]",
    ]
