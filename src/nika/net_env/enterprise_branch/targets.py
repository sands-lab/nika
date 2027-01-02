"""Resolve the sites and VRFs that enterprise overlay faults target."""

from __future__ import annotations


def site_lan(net_env, host: str, vrf: str):
    """Return ``(site, lan, edge)`` for an enterprise Site Edge overlay business VRF."""
    from nika.net_env.enterprise_branch.topology import OVERLAY_ROLES

    edge = next((e for e in net_env._edges.values() if e.name == host), None)
    if edge is None:
        raise ValueError(f"{host!r} is not a Site Edge")
    site = net_env.spec.sites[edge.site]
    lan = next(
        (lan for lan in site.lans if lan.vrf == vrf and lan.role in OVERLAY_ROLES),
        None,
    )
    if lan is None:
        raise ValueError(f"{host}:{vrf} is not an overlay business VRF")
    return site, lan, edge
