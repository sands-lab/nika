"""Shared lifecycle base for Kubernetes faults implemented via :class:`NodeFilter`."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from nika.failures.rca import UnresolvedRootCauseError, node_resource
from nika.failures.support.kubernetes.base import K8sFailure
from nika.failures.support.kubernetes.node_filter import (
    DropSpec,
    NodeFilter,
    NodeFilterError,
)


def unfiltered_chains(node_filter: NodeFilter, specs: list[DropSpec]) -> list[str]:
    """Return ``"<spec>:<chain>"`` entries for any drop rule missing from ``node_filter``."""
    return [
        f"{spec.describe()}:{chain}"
        for spec in specs
        for chain, present in node_filter.blocked_spec(spec).items()
        if not present
    ]


class NodeFilterK8sFailure(K8sFailure):
    """Base for K8s faults that install iptables drops on a cluster node via ``NodeFilter``."""

    def __init__(self, scenario_name: str | None = None, **kwargs: Any) -> None:
        super().__init__(scenario_name, **kwargs)
        self.target_device: str | None = None
        self._recovery_filter: NodeFilter | None = None

    def _resolve_target_device(self, params: Any, *, action_desc: str) -> str:
        node_name = getattr(params, "node_name", "") or ""
        if node_name:
            self.target_device = node_name
            return node_name
        if self.target_device is None:
            workers = self.worker_devices(params)
            if not workers:
                raise ValueError(
                    f"{type(self).__name__} found no k3s nodes in "
                    f"{self.scenario_name!r}; cannot {action_desc}."
                )
            self.target_device = workers[0]
        return self.target_device

    def _node_root_cause_resources(self, params: Any):
        node = (getattr(params, "node_name", "") or "").strip()
        if not node:
            raise UnresolvedRootCauseError(
                f"{self.root_cause_name} needs node_name for a unique resource."
            )
        return [node_resource(node)]

    def _install_node_filter(self, device: str, specs: list[DropSpec]) -> NodeFilter:
        node_filter = NodeFilter(self.runtime, device)
        self._recovery_filter = node_filter
        for spec in specs:
            node_filter.block(spec)
        return node_filter

    def recover_fault(self, params: Any) -> dict:
        node_filter = getattr(self, "_recovery_filter", None)
        if node_filter is None:
            return {"verified": False, "details": {"error": "injection_state_missing"}}
        removed = node_filter.recover()
        return {"verified": removed, "details": {"owned_rules_removed": removed}}

    def _poll_filter_verify(
        self,
        evaluate: Callable[[], tuple[bool, dict[str, Any]]],
        *,
        error_details: dict[str, Any],
        timeout: float | None = None,
    ) -> dict:
        def check() -> tuple[bool, dict[str, Any]]:
            try:
                return evaluate()
            except NodeFilterError as exc:
                # A transient exec failure should retry inside the poll loop
                # rather than abort: poll_verify only absorbs K8sCommandError.
                return False, {**error_details, "error": str(exc)}

        return self.poll_verify(check, timeout=timeout)

    def _artifact_recheck_result(
        self, *, present: bool, evidence: dict[str, Any]
    ) -> dict:
        return {
            "present": present,
            "fault": self.root_cause_name,
            "scope": "artifact",
            "evidence": evidence,
            "error": None if present else "fault artifact absent",
        }
