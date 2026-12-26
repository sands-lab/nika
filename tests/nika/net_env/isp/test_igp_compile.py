"""Unit tests for ISP compilation (no Docker)."""

from __future__ import annotations

from ipaddress import IPv4Network

import pytest

from nika.net_env.routing.igp import (
    IgpConfig,
    IgpConfigError,
    PlanCompileError,
    compile_routing_plan,
    link_metric,
    slugify,
)
from nika.topology.models import (
    CapacityModule,
    NetworkTopology,
    TopoLink,
    TopoNode,
)

pytestmark = pytest.mark.unit


def _tiny_topology(
    *,
    name: str = "tiny",
    nodes: tuple[str, ...] = ("B", "A"),
    links: tuple[tuple[str, str, str], ...] = (("L2", "B", "A"), ("L1", "A", "B")),
) -> NetworkTopology:
    return NetworkTopology(
        name=name,
        source_format="sndlib-xml",
        meta={},
        nodes=tuple(TopoNode(id=n) for n in nodes),
        links=tuple(
            TopoLink(id=lid, source=src, target=dst) for lid, src, dst in links
        ),
        demands=(),
    )


def test_config_rejects_unsupported_igp() -> None:
    with pytest.raises(IgpConfigError, match="Unsupported IGP"):
        IgpConfig(igp="bgp").validated()  # type: ignore[arg-type]


def test_config_rejects_unsupported_metric_strategy() -> None:
    with pytest.raises(IgpConfigError, match="metric strategy"):
        IgpConfig(metric_strategy="random").validated()  # type: ignore[arg-type]


def test_config_rejects_unknown_topology() -> None:
    with pytest.raises(IgpConfigError, match="Unknown ISP topology"):
        IgpConfig(topology="not-a-real-topo").validated()


def test_config_rejects_bad_constant_metric() -> None:
    with pytest.raises(IgpConfigError, match="constant_metric"):
        IgpConfig(constant_metric=0).validated()


def test_polska_default_compile_is_stable() -> None:
    cfg = IgpConfig(topology="polska")
    first = compile_routing_plan(cfg)
    second = compile_routing_plan(cfg)
    assert first.igp == "isis"
    assert first.metric_strategy == "constant"
    assert first.constant_metric == 10
    assert len(first.nodes) == 12
    assert len(first.links) == 18
    assert first.inventory == second.inventory
    assert [n.frr_conf for n in first.nodes] == [n.frr_conf for n in second.nodes]
    assert all(link.metric == 10 for link in first.links)
    assert first.inventory["nodes"][0]["node_id"] == "Bialystok"
    assert first.inventory["links"][0]["link_id"] == "Link_0_10"


def test_input_order_does_not_affect_plan() -> None:
    unordered = _tiny_topology()
    reordered = NetworkTopology(
        name="tiny",
        source_format="sndlib-xml",
        meta={},
        nodes=tuple(reversed(unordered.nodes)),
        links=tuple(reversed(unordered.links)),
        demands=(),
    )
    # Catalog name only used for config validation; IR is supplied explicitly.
    plan_a = compile_routing_plan(IgpConfig(topology="polska"), topology=unordered)
    plan_b = compile_routing_plan(IgpConfig(topology="polska"), topology=reordered)
    assert plan_a.inventory == plan_b.inventory
    assert [n.device_name for n in plan_a.nodes] == [
        n.device_name for n in plan_b.nodes
    ]
    assert [n.loopback for n in plan_a.nodes] == [n.loopback for n in plan_b.nodes]
    assert [n.frr_conf for n in plan_a.nodes] == [n.frr_conf for n in plan_b.nodes]


def test_slug_collision_raises() -> None:
    topo = NetworkTopology(
        name="clash",
        source_format="sndlib-xml",
        meta={},
        nodes=(TopoNode(id="New York"), TopoNode(id="new_york")),
        links=(TopoLink(id="L1", source="New York", target="new_york"),),
        demands=(),
    )
    with pytest.raises(PlanCompileError, match="Device name collision"):
        compile_routing_plan(IgpConfig(topology="polska"), topology=topo)


def test_loopback_pool_exhaustion() -> None:
    topo = _tiny_topology(nodes=("A", "B", "C"), links=(("L1", "A", "B"),))
    cfg = IgpConfig(
        topology="polska",
        loopback_pool=IPv4Network("10.255.0.0/31"),
    )
    with pytest.raises(PlanCompileError, match="Loopback pool"):
        compile_routing_plan(cfg, topology=topo)


def test_p2p_pool_exhaustion() -> None:
    topo = _tiny_topology(
        nodes=("A", "B", "C"),
        links=(("L1", "A", "B"), ("L2", "B", "C"), ("L3", "A", "C")),
    )
    cfg = IgpConfig(
        topology="polska",
        p2p_pool=IPv4Network("10.0.0.0/30"),  # only two /31s
    )
    with pytest.raises(PlanCompileError, match="P2P pool"):
        compile_routing_plan(cfg, topology=topo)


def test_metric_strategies() -> None:
    link = TopoLink(
        id="L1",
        source="A",
        target="B",
        routing_cost=7.4,
        preinstalled=CapacityModule(capacity=1000.0, cost=1.0),
    )
    assert link_metric(link, IgpConfig(metric_strategy="constant").validated()) == 10
    assert link_metric(link, IgpConfig(metric_strategy="routing_cost").validated()) == 7
    assert (
        link_metric(link, IgpConfig(metric_strategy="inv_capacity").validated()) == 1000
    )
    missing = TopoLink(id="L2", source="A", target="B")
    assert (
        link_metric(missing, IgpConfig(metric_strategy="routing_cost").validated())
        == 10
    )
    assert (
        link_metric(missing, IgpConfig(metric_strategy="inv_capacity").validated())
        == 10
    )


def test_isis_parallel_links_share_cheapest_metric() -> None:
    def link(lid: str, capacity: float) -> TopoLink:
        return TopoLink(
            id=lid,
            source="A",
            target="B",
            preinstalled=CapacityModule(capacity=capacity, cost=1.0),
        )

    topo = NetworkTopology(
        name="bundle",
        source_format="topology-zoo-graphml",
        meta={},
        nodes=(TopoNode(id="A"), TopoNode(id="B")),
        links=(link("L1", 10_000.0), link("L2", 1_000.0)),
        demands=(),
    )

    def metrics(igp: str) -> list[int]:
        cfg = IgpConfig(topology="polska", igp=igp, metric_strategy="inv_capacity")
        return [lk.metric for lk in compile_routing_plan(cfg, topology=topo).links]

    assert metrics("isis") == [100, 100]
    assert metrics("ospf") == [100, 1000]


def test_ospf_and_isis_frr_differ() -> None:
    topo = _tiny_topology(nodes=("A", "B"), links=(("L1", "A", "B"),))
    isis = compile_routing_plan(IgpConfig(topology="polska", igp="isis"), topology=topo)
    ospf = compile_routing_plan(IgpConfig(topology="polska", igp="ospf"), topology=topo)
    assert "router isis CORE" in isis.nodes[0].frr_conf
    assert "router ospf" in ospf.nodes[0].frr_conf
    assert "ip ospf network non-broadcast" in ospf.nodes[0].frr_conf
    assert "neighbor " in ospf.nodes[0].frr_conf
    assert "router isis" not in ospf.nodes[0].frr_conf


def test_slugify_basic() -> None:
    assert slugify("Gdansk", kind="node") == "gdansk"
    assert slugify("Link_0_10", kind="link") == "link_0_10"
    with pytest.raises(PlanCompileError):
        slugify("!!!", kind="node")


def test_endpoint_address_order_stable_by_device_name() -> None:
    topo = _tiny_topology(nodes=("Z", "A"), links=(("L1", "Z", "A"),))
    plan = compile_routing_plan(IgpConfig(topology="polska"), topology=topo)
    link = plan.links[0]
    assert link.endpoint_a == "a"
    assert link.endpoint_b == "z"
    subnet = IPv4Network(link.subnet)
    assert subnet.prefixlen == 31
    assert (link.address_a, link.address_b) == tuple(map(str, subnet.hosts()))
    assert plan.inventory["links"][0]["endpoint_a"]["device"] == "a"


def test_shortest_paths_preserve_ecmp_and_exclude_longer_paths():
    from nika.net_env.routing.igp.plan import shortest_paths, shortest_paths_from

    graph = {
        "a": [("b", 1), ("c", 1), ("d", 3)],
        "b": [("a", 1), ("d", 1)],
        "c": [("a", 1), ("d", 1)],
        "d": [("a", 3), ("b", 1), ("c", 1)],
        "isolated": [],
    }
    assert shortest_paths(graph, "a", "d") == (("a", "b", "d"), ("a", "c", "d"))
    assert shortest_paths(graph, "a", "isolated") == ()
    assert shortest_paths_from(graph, "a", ["b", "d", "isolated"]) == {
        "b": (("a", "b"),),
        "d": (("a", "b", "d"), ("a", "c", "d")),
        "isolated": (),
    }
