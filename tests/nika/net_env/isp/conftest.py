"""Shared ISP plan helpers and read-only fixtures for offline ISP tests."""

from __future__ import annotations

from collections.abc import Iterable

import pytest

from nika.net_env.isp.igp import IspConfig, compile_isp_plan
from nika.topology.models import NetworkTopology, TopoLink, TopoNode


def build_synthetic_isp_plan(
    *,
    nodes: Iterable[str] = ("A", "B"),
    links: Iterable[tuple[str, str]] = (("A", "B"),),
    name: str = "tiny",
    igp: str = "isis",
    topology: str = "polska",
    first_interface_index: int = 0,
):
    topo = NetworkTopology(
        name=name,
        source_format="sndlib-xml",
        meta={},
        nodes=tuple(TopoNode(id=node) for node in nodes),
        links=tuple(
            TopoLink(id=f"L{index}", source=src, target=dst)
            for index, (src, dst) in enumerate(links, start=1)
        ),
        demands=(),
    )
    return compile_isp_plan(
        IspConfig(
            topology=topology,
            igp=igp,
            first_interface_index=first_interface_index,
        ),
        topology=topo,
    )


@pytest.fixture(scope="module")
def synthetic_isp_plan():
    return build_synthetic_isp_plan


@pytest.fixture(scope="module")
def abilene_isis_plan():
    return compile_isp_plan(IspConfig(topology="abilene", igp="isis"))


@pytest.fixture(scope="module")
def abilene_ospf_plan():
    return compile_isp_plan(IspConfig(topology="abilene", igp="ospf"))


@pytest.fixture(scope="module")
def polska_isis_plan():
    return compile_isp_plan(IspConfig(topology="polska"))
