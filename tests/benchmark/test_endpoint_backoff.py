from unittest.mock import Mock

import pytest

from nika.run_config.schema import BenchmarkSettings
from nika.workflows.benchmark import batch_scheduler, endpoint, worker_pool
from tests.benchmark.trial_helpers import run_batch

pytestmark = pytest.mark.unit


def test_only_endpoint_failures_trip_guard():
    guard = endpoint.EndpointBackoff(BenchmarkSettings(), Mock())
    for outcome in ["endpoint_failed", "infra_failed", "endpoint_failed"]:
        guard.record(outcome)
    assert not guard.paused
    guard.record("endpoint_failed")
    assert guard.paused
    guard.record("agent_failed")
    assert not guard.paused
    guard.record("endpoint_failed")
    guard.record("success")
    assert guard.failures == 0


def test_recovery_backoff_and_timeout(monkeypatch):
    clock = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(endpoint.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(endpoint.time, "sleep", sleep)
    settings = BenchmarkSettings(
        endpoint_failure_threshold=1,
        endpoint_backoff_initial_sec=2,
        endpoint_backoff_max_sec=3,
        endpoint_wait_timeout_sec=10,
    )
    probe = Mock(side_effect=[RuntimeError(), None])
    guard = endpoint.EndpointBackoff(settings, probe)
    guard.record("endpoint_failed")
    guard.wait()
    assert sleeps == [2, 3]
    assert not guard.paused
    guard.probe = Mock(side_effect=RuntimeError())
    guard.record("endpoint_failed")
    with pytest.raises(endpoint.EndpointUnavailable):
        guard.wait()
    assert sum(sleeps) == 15
    assert all(call.args[0] <= 10 for call in guard.probe.call_args_list)


@pytest.mark.parametrize("workers", [1, 2])
def test_scheduler_waits_before_admitting_more_trials(monkeypatch, tmp_path, workers):
    events = []
    guard = endpoint.EndpointBackoff(
        BenchmarkSettings(endpoint_backoff_initial_sec=0.001),
        lambda timeout: events.append("probe"),
    )
    monkeypatch.setattr(
        worker_pool,
        "run_trial_with_timeout",
        lambda trial, **kw: events.append(trial.trial_index),
    )
    monkeypatch.setattr(batch_scheduler, "trial_outcome", lambda _: "endpoint_failed")
    failures = run_batch(
        tmp_path, 5, workers=workers, endpoint_guard=guard, continue_on_error=True
    )
    assert not failures
    assert events.index("probe") < events.index(5)


@pytest.mark.parametrize("workers", [1, 2])
def test_wait_limit_leaves_later_trials_unstarted(monkeypatch, tmp_path, workers):
    started = []

    def wait(self):
        if self.paused:
            raise endpoint.EndpointUnavailable("wait limit")

    monkeypatch.setattr(endpoint.EndpointBackoff, "wait", wait)
    monkeypatch.setattr(
        worker_pool,
        "run_trial_with_timeout",
        lambda trial, **kw: started.append(trial.trial_index),
    )
    monkeypatch.setattr(batch_scheduler, "trial_outcome", lambda _: "endpoint_failed")
    with pytest.raises(endpoint.EndpointUnavailable):
        run_batch(tmp_path, 7, workers=workers, continue_on_error=True)
    assert 7 not in started
    assert len(started) <= 3 + workers - 1


def test_wait_cap_starts_when_threshold_is_crossed(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(endpoint.time, "monotonic", lambda: clock[0])
    probe = Mock()
    guard = endpoint.EndpointBackoff(
        BenchmarkSettings(endpoint_failure_threshold=1, endpoint_wait_timeout_sec=10),
        probe,
    )
    guard.record("endpoint_failed")
    clock[0] = 20.0
    with pytest.raises(endpoint.EndpointUnavailable):
        guard.wait()
    probe.assert_not_called()


def test_scheduler_enforces_cap_with_a_trial_still_running(monkeypatch, tmp_path):
    import threading
    import time

    release = threading.Event()
    started = []

    def execute(trial, **kwargs):
        started.append(trial.trial_index)
        if trial.trial_index == 2:
            release.wait(3)

    monkeypatch.setattr(worker_pool, "run_trial_with_timeout", execute)
    monkeypatch.setattr(batch_scheduler, "trial_outcome", lambda _: "endpoint_failed")
    guard = endpoint.EndpointBackoff(
        BenchmarkSettings(endpoint_failure_threshold=1, endpoint_wait_timeout_sec=0.1),
        Mock(side_effect=RuntimeError()),
    )
    before = time.monotonic()
    try:
        with pytest.raises(endpoint.EndpointUnavailable):
            run_batch(tmp_path, 3, endpoint_guard=guard, continue_on_error=True)
        assert time.monotonic() - before < 1
        assert 3 not in started
    finally:
        release.set()


@pytest.mark.parametrize("workers", [1, 2])
def test_callback_failure_does_not_count_the_same_trial_twice(
    monkeypatch, tmp_path, workers
):
    from threading import Event

    started, release = Event(), Event()

    def execute(trial, **kwargs):
        if trial.trial_index == 2:
            started.set()
            release.wait(5)
        elif workers > 1:
            assert started.wait(5)

    guard = Mock(paused=False)
    callback = Mock(side_effect=OSError("progress write failed"))
    cleanup = Mock(side_effect=lambda *a, **kw: release.set())
    monkeypatch.setattr(worker_pool, "run_trial_with_timeout", execute)
    monkeypatch.setattr(worker_pool, "cleanup_benchmark_interrupt", cleanup)
    monkeypatch.setattr(batch_scheduler, "trial_outcome", lambda _: "endpoint_failed")
    try:
        with pytest.raises(OSError, match="progress write failed"):
            run_batch(
                tmp_path,
                2,
                workers=workers,
                endpoint_guard=guard,
                on_trial_finished=callback,
                continue_on_error=True,
            )
        if workers > 1:
            assert started.is_set()
            cleanup.assert_called_once_with(
                tmp_path, trial_ids={"dc_clos__x__t01", "dc_clos__x__t02"}
            )
        else:
            assert not started.is_set()
            cleanup.assert_not_called()
        guard.record.assert_called_once_with("endpoint_failed")
        callback.assert_called_once()
    finally:
        release.set()
