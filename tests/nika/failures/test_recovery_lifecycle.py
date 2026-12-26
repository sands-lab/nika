"""Recovery ordering, retry, and registry contracts."""

from types import SimpleNamespace

import pytest

from nika.failures.multi import MultiFault, MultiFaultParams

pytestmark = pytest.mark.unit


def composite(faults):
    for fault in faults:
        fault.MULTI_INJECT_DWELL_SEC = 0
    failure = object.__new__(MultiFault)
    failure.sub_faults = faults
    failure.failure_names = [fault.root_cause_name for fault in faults]
    failure.root_cause_name = failure.failure_names
    failure._recovery_pending = []
    failure._resolved_params = MultiFaultParams()
    failure.check_runtime_compatible = lambda **kw: None
    failure.check_native_targets = lambda *args, **kw: None
    return failure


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

    failure = composite([fault("first"), fault("second", fail=True), fault("third")])
    with pytest.raises(RuntimeError, match="partial injection"):
        failure.inject_fault()
    recovered = failure.recover_fault()
    assert recovered["verified"]
    assert recovered["fault_type"] == str(["first", "second", "third"])
    assert failure.recover_fault()["verified"]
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
    failure = composite([first, second])
    failure.inject_fault()
    assert failure.recover_fault()["verified"] is False
    assert events == ["second"]
    assert failure.recover_fault()["verified"] is True
    assert events == ["second", "second", "first"]


def test_registered_failures_define_recovery():
    from nika.failures.registry import failure_classes

    classes = failure_classes().values()
    missing = sorted(
        cls.__name__
        for cls in classes
        if not callable(getattr(cls, "recover_fault", None))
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
    failure = composite([child])
    failure.inject_fault()
    with pytest.raises(RuntimeError, match="Recover pending injections"):
        failure.inject_fault()
    assert failure.recover_fault()["verified"]
    assert state["value"] == "healthy"
    failure.inject_fault()
    assert failure.recover_fault()["verified"]
    assert state["value"] == "healthy"
