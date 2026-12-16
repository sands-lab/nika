"""Coverage-column sets shared by several failures' ``COMPATIBLE_COLUMNS``."""

from __future__ import annotations

from nika.net_env.net_env_pool import list_all_net_envs


def _linux_pmtu_columns() -> frozenset[str]:
    """Coverage columns where Linux IP forwarding can emit ICMP Fragmentation Needed."""
    columns: set[str] = set()
    for name, spec in list_all_net_envs().items():
        if spec.linux_pmtu is True:
            columns.add(name)
        elif spec.linux_pmtu:
            columns.update(f"{name}/{variant}" for variant in spec.linux_pmtu)
    return frozenset(columns)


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
