"""Unit tests for benchmark resource-class admission."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from nika.release.resource_class import (
    CLASS_CLAB,
    CLASS_K8S,
    CLASS_LARGE,
    CLASS_LIGHT,
    resource_class_for_row,
)
from nika.workflows.benchmark.admit import (
    TrialQueue,
    resource_class,
)
from nika.workflows.benchmark.trials import Trial
from tests.benchmark.trial_helpers import batch_trial, run_batch

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"scenario": "isp_pdh", "backend": "containerlab"}, CLASS_CLAB),
        ({"scenario": "min3clos"}, CLASS_CLAB),
        ({"scenario": "k8s_lab"}, CLASS_K8S),
        ({"scenario": "llmd_lab"}, CLASS_K8S),
        ({"scenario": "iosxr_simple_bgp"}, CLASS_K8S),
        ({"scenario": "isp_arpanet196912", "device_profile": "iosxr"}, CLASS_K8S),
        ({"scenario": "isp_arpanet196912", "device_profile": "routeros"}, CLASS_K8S),
        ({"scenario": "dc_clos"}, CLASS_LIGHT),
        ({"scenario": "dc_clos", "topo_size": "m"}, CLASS_LIGHT),
        ({"scenario": "isp_pdh", "backend": "kathara"}, CLASS_LIGHT),
        ({"scenario": "dc_clos", "topo_size": "l"}, CLASS_LARGE),
        ({"scenario": "campus_lan", "topo": "l"}, CLASS_LARGE),
        ({"scenario": "isp_pdh", "task_id": "isp_pdh__containerlab__s"}, CLASS_CLAB),
    ],
)
def test_resource_class_for_row(row, expected):
    assert resource_class_for_row(row) == expected


def test_resource_class_from_case_key_token() -> None:
    trial = batch_trial(
        scenario="isp_pdh",
        case_key=(
            "isp_pdh__bgp_acl_block__s__isis__ibgp_rr__containerlab__"
            "nokia_srlinux__host_name-n1"
        ),
    )
    assert resource_class(trial) == CLASS_CLAB


def test_unknown_future_resource_class_falls_back_to_heavy() -> None:
    from nika.engine_protocol import TaskInfo

    future_task = TaskInfo(
        task_id="future-task",
        scenario="dc_clos",
        resource_class="gpu_cluster",
        label="dc_clos/future",
    )
    future_trial = Trial(
        case_index=0,
        trial_index=1,
        row=None,
        case_key="future-task",
        trial_id="future-task__t01",
        task=future_task,
    )
    light = batch_trial(scenario="campus_lan", case_index=1)
    assert resource_class(future_trial) == "gpu_cluster"
    pending = TrialQueue([future_trial, light], batch_size=4, heavy_batch_size=1)
    assert pending.admit(0) == (future_trial, 0)
    assert pending.admit(1) is None
    assert pending.admit(0) == (light, 0)


@pytest.mark.parametrize("scenario", ["min3clos", "k8s_lab", "dc_clos"])
def test_heavy_excludes_light_in_either_order(scenario):
    heavy = batch_trial(scenario=scenario)
    if scenario == "dc_clos":
        heavy.row["topo_size"] = "l"
    peer = batch_trial(scenario="llmd_lab")
    light = batch_trial(scenario="campus_lan")
    for first, second in [(heavy, light), (light, heavy)]:
        pending = TrialQueue([first, second, peer], batch_size=4, heavy_batch_size=1)
        assert pending.admit(0) == (first, 0)
        assert pending.admit(1) is None
        assert pending.admit(0) == (second, 0)
        assert pending.admit(1) is None
        assert pending.admit(0) == (peer, 0)
        assert pending.admit(1) is None


def test_heavy_classes_share_capacity_and_pass_waiting_light_trials():
    heavy = [
        batch_trial(scenario=name)
        for name in ("k8s_lab", "min3clos", "llmd_lab", "min3clos", "dc_clos")
    ]
    heavy[-1].row["topo_size"] = "l"
    light = [batch_trial(trial_index=i) for i in range(1, 10)]
    queue = TrialQueue([heavy[0], *light, *heavy[1:]], batch_size=8, heavy_batch_size=4)
    for running, trial in enumerate(heavy[:4]):
        assert queue.admit(running) == (trial, 0)
    assert queue.admit(4) is None
    assert queue.admit(3) == (heavy[-1], 0)
    assert queue.admit(1) is None
    for running, trial in enumerate(light[:8]):
        assert queue.admit(running) == (trial, 0)
    assert queue.admit(8) is None
    assert queue.admit(7) == (light[-1], 0)


def test_light_backfill_drains_after_one_batch():
    light = [batch_trial(trial_index=i) for i in range(1, 5)]
    heavy = batch_trial(scenario="k8s_lab")
    pending = TrialQueue(
        [light[0], heavy, *light[1:]], batch_size=2, heavy_batch_size=1
    )
    assert pending.admit(0) == (light[0], 0)
    assert pending.admit(1) == (light[1], 0)
    assert pending.admit(2) is None
    assert pending.admit(1) == (light[2], 0)
    assert pending.admit(1) is None
    assert pending.admit(0) == (heavy, 0)
    assert pending.admit(1) is None
    assert pending.admit(0) == (light[-1], 0)


def test_hugepage_wait_keeps_the_original_head(monkeypatch):
    monkeypatch.setattr("nika.firecracker.schedule.hugepage_need_mib", lambda row: 512)
    first, second = [batch_trial(scenario="campus_lan", trial_index=i) for i in (1, 2)]
    pending = TrialQueue([first, second], batch_size=2, heavy_batch_size=1)
    assert pending.admit(0, free_mib=512) == (first, 512)
    assert pending.admit(1, free_mib=511) is None
    assert pending.admit(0, free_mib=512) == (second, 512)


def test_run_trials_batch_bounded_light_backfill(tmp_path: Path) -> None:
    """Backfill a straggling light, then drain after one batch of bypasses."""

    order: list[str] = []
    lock = threading.Lock()
    backfilled = threading.Event()
    light_finished = 0

    def _fake_run(trial: Trial, **_kwargs: object) -> None:
        nonlocal light_finished
        with lock:
            order.append(trial.row["scenario"])
        if trial.case_index == 0:
            assert backfilled.wait(timeout=5)
        elif trial.row["scenario"] == "dc_clos":
            with lock:
                light_finished += 1
                if light_finished == 2:
                    backfilled.set()

    trials = [
        batch_trial(),
        batch_trial(scenario="k8s_lab", case_index=1),
        *[batch_trial(case_index=i, case_key=f"c{i}") for i in range(2, 6)],
    ]
    with patch(
        "nika.workflows.benchmark.worker_pool.run_trial_with_timeout", _fake_run
    ):
        assert not run_batch(tmp_path, trials=trials)
    assert order.index("k8s_lab") == 3


def test_heavy_trials_run_alone_before_waiting_lights(tmp_path):
    heavy = [batch_trial(scenario=name) for name in ("min3clos", "k8s_lab", "dc_clos")]
    heavy[-1].row["topo_size"] = "l"
    light = [batch_trial(scenario="campus_lan", trial_index=i) for i in (1, 2)]
    finished = []
    started = []

    def run(trial, **kwargs):
        # The scheduler must account for a heavy trial before starting the
        # next one. A fast worker can finish before its result is collected.
        if trial in light:
            assert len(finished) >= len(heavy)
        else:
            assert trial == heavy[len(finished)]
        started.append(trial)

    with patch("nika.workflows.benchmark.worker_pool.run_trial_with_timeout", run):
        assert not run_batch(
            tmp_path,
            trials=[*heavy, *light],
            workers=4,
            on_trial_finished=finished.append,
        )
    assert started[: len(heavy)] == heavy
    assert sorted(started[len(heavy) :], key=lambda t: t.trial_index) == light


def test_run_trials_batch_heavy_batch_size(tmp_path: Path) -> None:
    """Both tiers fill available slots without overlap."""
    active = {"heavy": 0, "light": 0}
    started = {"heavy": 0, "light": 0}
    barriers = {"heavy": threading.Barrier(2), "light": threading.Barrier(4)}
    lock = threading.Lock()

    def run(trial: Trial, **kwargs) -> None:
        tier = "light" if resource_class(trial) == CLASS_LIGHT else "heavy"
        other = "heavy" if tier == "light" else "light"
        with lock:
            assert not active[other]
            active[tier] += 1
            started[tier] += 1
            assert active[tier] <= barriers[tier].parties
            first_batch = started[tier] <= barriers[tier].parties
        try:
            if first_batch:
                barriers[tier].wait(timeout=5)
        finally:
            with lock:
                active[tier] -= 1

    trials = [
        *[batch_trial(case_index=i, case_key=f"l{i}") for i in range(4)],
        *[
            batch_trial(scenario="min3clos", case_index=i, case_key=f"h{i}")
            for i in range(4, 7)
        ],
    ]
    with patch("nika.workflows.benchmark.worker_pool.run_trial_with_timeout", run):
        assert not run_batch(tmp_path, trials=trials, workers=4, heavy_limit=2)
    assert started == {"light": 4, "heavy": 3}
