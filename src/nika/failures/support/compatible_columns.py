"""Coverage-column sets derived from declared scenario capabilities."""

from __future__ import annotations

from nika.net_env.capabilities import CAP_LINUX_PMTU
from nika.net_env.net_env_pool import (
    coverage_columns,
    effective_capabilities,
    list_all_net_envs,
)


def _linux_pmtu_columns() -> frozenset[str]:
    """Coverage columns where Linux IP forwarding can emit ICMP Fragmentation Needed."""
    return frozenset(
        col
        for col in coverage_columns()
        if CAP_LINUX_PMTU in effective_capabilities(col)
    )


def _non_k8s_host_columns() -> frozenset[str]:
    """Host-traffic columns outside Kubernetes labs."""
    return frozenset(
        name
        for name, spec in list_all_net_envs().items()
        if {"pc", "http"} <= set(spec.tags)
        and not spec.fixed_cluster
        and "kubernetes" not in spec.tags
    )


# Columns where Linux IP forwarding can emit ICMP Fragmentation Needed.
LINUX_PMTU_COLUMNS = _linux_pmtu_columns()

# Router platforms that forward in the Linux kernel on every scenario they
# deploy, so Linux PMTU behaviour holds there too. SONiC-VS routes with FRR and
# forwards through kernel ports that carry the CONFIG_DB MTU. SR Linux forwards
# in its own datapath and is not one of them.
LINUX_PMTU_PLATFORMS = frozenset({"sonic"})

# Host-traffic columns outside the Kubernetes labs.
NON_K8S_HOST_COLUMNS = _non_k8s_host_columns()
