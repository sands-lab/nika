"""Deterministic single-CPU pinning of lab containers."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from nika.runtime.shared.cpu_pin import expand_cpu_list, pin_single_cpu

pytestmark = pytest.mark.unit


def _runtime(allowed: str, updates: list[str], *, reject: bool = False):
    def update(**kwargs: str) -> None:
        if reject:
            raise RuntimeError("cpuset cgroup not delegated")
        updates.append(kwargs["cpuset_cpus"])

    return SimpleNamespace(
        exec=lambda _host, _cmd, timeout=15: (
            f"Name:\tinit\nCpus_allowed_list:\t{allowed}\n"
        ),
        get_container=lambda _host: SimpleNamespace(update=update),
    )


def test_expand_cpu_list() -> None:
    assert expand_cpu_list("0-3,8-11") == [0, 1, 2, 3, 8, 9, 10, 11]
    assert expand_cpu_list("5") == [5]
    assert expand_cpu_list("3,1-2,2") == [1, 2, 3]
    with pytest.raises(ValueError):
        expand_cpu_list("4-1")


def test_pin_is_deterministic_and_spreads_over_seeds() -> None:
    chosen: set[str] = set()
    for index in range(16):
        updates: list[str] = []
        runtime = _runtime("0-3,8-11", updates)
        assert pin_single_cpu(runtime, "lb", seed=f"lab-{index}") == "0-3,8-11"
        assert len(updates) == 1
        chosen.add(updates[0])
    assert chosen <= {"0", "1", "2", "3", "8", "9", "10", "11"}
    assert len(chosen) > 1

    updates = []
    pin_single_cpu(_runtime("0-7", updates), "web", seed="llmd_lab")
    digest = hashlib.sha256(b"llmd_lab:web").hexdigest()
    assert updates == [str(int(digest, 16) % 8)]


def test_pin_skips_single_cpu_and_unreadable_affinity() -> None:
    updates: list[str] = []
    assert pin_single_cpu(_runtime("3", updates), "web") is None
    assert updates == []

    def failing_exec(_host, _cmd, timeout=15):
        raise RuntimeError("container stopped")

    runtime = SimpleNamespace(exec=failing_exec, get_container=None)
    assert pin_single_cpu(runtime, "web") is None


def test_pin_falls_back_when_cpuset_is_not_delegated() -> None:
    updates: list[str] = []
    assert pin_single_cpu(_runtime("0-3", updates, reject=True), "web") is None
    assert updates == []
