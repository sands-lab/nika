"""Canonical owner-kind policy for fault types used by submissions."""

from __future__ import annotations

from nika.failures.base import FailureDomain
from nika.failures.registry import get_failure_class

_DOMAIN_OWNER = {
    FailureDomain.LINK_INTERFACE.value: "interface",
    FailureDomain.TRAFFIC_QUEUEING_RESOURCE.value: "interface",
}


def owner_kind_for_fault(fault_type: str) -> str:
    """Return the canonical owner kind used by ground truth and submissions.

    A failure class may declare ``root_cause_owner`` when its canonical owner
    differs from the domain default (for example, link-owned cable faults or
    node-owned traffic faults). Otherwise ``link_interface`` and
    ``traffic_queueing_resource`` failures default to ``"interface"``, and all
    other domains default to ``"node_or_k8s"``.
    """
    cls = get_failure_class(fault_type)
    if cls is None:
        raise KeyError(f"Unknown fault type: {fault_type!r}")
    if cls.root_cause_owner:
        return cls.root_cause_owner
    domain = str(getattr(cls, "failure_domain", ""))
    return _DOMAIN_OWNER.get(domain, "node_or_k8s")


def ownership_entries(fault_types: list[str]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for fault_type in sorted(set(fault_types)):
        cls = get_failure_class(fault_type)
        if cls is None:
            raise KeyError(f"Unknown fault type: {fault_type!r}")
        # Prefer the explicit class description only. Do not fall back to
        # symptom_desc / META text, which can leak probe differentials.
        description = (getattr(cls, "description", None) or "").strip()
        entries.append(
            {
                "id": fault_type,
                "description": description or fault_type,
                "owner_kind": owner_kind_for_fault(fault_type),
            }
        )
    return entries
