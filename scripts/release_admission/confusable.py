"""Fault pairs whose reference diagnoses must distinguish each other.

A failure class declares look-alike faults in ``CONFUSABLE_WITH``. The
relation is symmetric: when A declares B, B's admission also runs A.
``FAMILIES`` adds the pairs that no class declares yet.
"""

from collections import defaultdict
from functools import cache

from nika.problems.registry import (
    get_problem_class,
    list_avail_problem_instances,
    resolve_problem_name,
)

FAMILIES = (
    ("link_packet_corruption", "device_forwarding_packet_corruption"),
    ("mac_address_conflict", "host_ip_conflict", "arp_cache_poisoning"),
    ("flow_rule_shadowing", "flow_rule_loop"),
    ("dns_record_error", "host_incorrect_dns", "dns_service_down"),
    ("ospf_acl_block", "ospf_network_type_mismatch"),
    ("isis_authentication_mismatch", "isis_metric_style_mismatch"),
)


@cache
def confusable_graph() -> dict[str, frozenset[str]]:
    """Every fault's look-alikes, from declarations and families, in both directions."""
    graph: dict[str, set[str]] = defaultdict(set)
    for name, cls in list_avail_problem_instances().items():
        for other in cls.CONFUSABLE_WITH:
            graph[name].add(other)
            graph[other].add(name)
    for group in FAMILIES:
        for fault in group:
            graph[fault].update(group)
    return {fault: frozenset(others - {fault}) for fault, others in graph.items()}


def neighbors(fault: str) -> list[str]:
    name = resolve_problem_name(fault)
    others = set(confusable_graph().get(name, ()))
    cls = get_problem_class(fault)
    if cls is not None:
        others.update(cls.CONFUSABLE_WITH)
    return sorted(others - {name})
