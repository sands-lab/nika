"""Admission for mutually exclusive light and heavy trial batches."""

from __future__ import annotations

from collections import deque

from nika.firecracker import firecracker_enabled
from nika.release.resource_class import (
    CLASS_LIGHT,
    HEAVY_CLASSES,
    ResourceClass,
    resource_class_for_row,
)
from nika.workflows.benchmark.trials import Trial


def resource_class(trial: Trial, *, use_vm: bool | None = None) -> ResourceClass:
    """Classify a ``Trial``: a release task's class comes from its engine."""
    if use_vm is None:
        use_vm = firecracker_enabled()
    if trial.row is not None and use_vm:
        # Restored labs skip the deploy that makes heavy trials heavy; the
        # runner admits them by huge-page memory instead.
        return CLASS_LIGHT
    if trial.task is not None:
        return trial.task.resource_class
    assert trial.row is not None
    return resource_class_for_row(trial.row, case_key=trial.case_key)


class TrialQueue:
    """Admit one tier at a time while preserving pending order within it.

    Keep original positions so each admission needs only the two queue heads.
    Heavy work fills its slots past waiting light work. Once a heavy trial
    reaches the front during a light phase, allow at most one light batch to
    pass it before draining the host.
    """

    def __init__(self, trials: list[Trial], *, batch_size: int, heavy_batch_size: int):
        self.trials = trials
        self.light: deque[int] = deque()
        self.heavy: deque[int] = deque()
        use_vm = firecracker_enabled()
        for index, trial in enumerate(trials):
            heavy = resource_class(trial, use_vm=use_vm) in HEAVY_CLASSES
            queue = self.heavy if heavy else self.light
            queue.append(index)
        self.light_limit = max(1, int(batch_size))
        self.heavy_limit = max(1, int(heavy_batch_size))
        self.active = self.light
        self.backfill = 0

    def __bool__(self) -> bool:
        return bool(self.light or self.heavy)

    def admit(
        self, running: int, *, free_mib: int | None = None
    ) -> tuple[Trial, int] | None:
        """Take the next eligible trial and reserve its huge pages, if enabled."""
        if not self:
            return None
        heavy_first = bool(self.heavy) and (
            not self.light or self.heavy[0] < self.light[0]
        )
        if not running:
            self.active = self.heavy if heavy_first else self.light
            self.backfill = self.light_limit
        light = self.active is self.light
        if not self.active or running >= (
            self.light_limit if light else self.heavy_limit
        ):
            return None
        if light and heavy_first and not self.backfill:
            return None

        trial = self.trials[self.active[0]]
        need = 0
        if free_mib is not None:
            from nika.firecracker.schedule import hugepage_need_mib, trial_variant

            need = hugepage_need_mib(trial_variant(trial))
            if running and need > free_mib:
                return None

        if light and heavy_first:
            self.backfill -= 1
        self.active.popleft()
        return trial, need
