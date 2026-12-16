"""Routing faults as the routers around the faulted one see them (test-path only).

A fault on one router shows up on its neighbors: their OSPF or IS-IS
adjacency with it, or their BGP session to it, goes down. These probes read
the neighbors' protocol state; circuit-health checks also read the target.
Each ``*_baseline`` records the healthy adjacencies before inject;
the matching symptom polls the same neighbors until the protocol timers have
run out and compares.
"""

from __future__ import annotations

from nika.probes.routing import host_addresses
from nika.validation.symptom.bgp_probes import (
    bgp_all_lost,
    bgp_bad_peer_as,
    bgp_baseline,
    bgp_some_lost,
    max_prefix_baseline,
    max_prefix_cease,
)
from nika.validation.symptom.isis_probes import (
    isis_adj_and_stubs_lost,
    isis_authentication_baseline,
    isis_authentication_lost,
    isis_stub_baseline,
    isis_stubs_withdrawn,
)
from nika.validation.symptom.ospf_probes import (
    ospf_all_lost,
    ospf_baseline,
    ospf_cut_edge_baseline,
    ospf_full_unrouted,
    ospf_full_unrouted_baseline,
    ospf_one_lost,
    ospf_some_lost,
    ospf_stub_area_mismatch,
    ospf_stub_baseline,
    ospf_stubs_withdrawn,
    ospf_timer_mismatch,
)
from nika.validation.symptom.routing_adjacencies import (
    adjacency_baseline,
    bgp_speakers_of,
    routing_all_lost,
    routing_baseline,
    watch_adjacencies,
)

__all__ = [
    "adjacency_baseline",
    "bgp_all_lost",
    "bgp_bad_peer_as",
    "bgp_baseline",
    "bgp_some_lost",
    "bgp_speakers_of",
    "host_addresses",
    "isis_adj_and_stubs_lost",
    "isis_authentication_baseline",
    "isis_authentication_lost",
    "isis_stub_baseline",
    "isis_stubs_withdrawn",
    "max_prefix_baseline",
    "max_prefix_cease",
    "ospf_all_lost",
    "ospf_baseline",
    "ospf_cut_edge_baseline",
    "ospf_full_unrouted",
    "ospf_full_unrouted_baseline",
    "ospf_one_lost",
    "ospf_some_lost",
    "ospf_stub_area_mismatch",
    "ospf_stub_baseline",
    "ospf_stubs_withdrawn",
    "ospf_timer_mismatch",
    "routing_all_lost",
    "routing_baseline",
    "watch_adjacencies",
]
