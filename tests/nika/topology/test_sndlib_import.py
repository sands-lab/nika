from __future__ import annotations

from pathlib import Path

import pytest

from nika.net_env.isp.capacity import isp_containerlab_node_count
from nika.topology import (
    SndlibParseError,
    SndlibUnsupportedError,
    SndlibValidationError,
    link_preinstalled_capacity,
    load_topology,
)
from nika.topology.catalog import SNDLIB_TOPOLOGY_NAMES
from nika.topology.parse_sndlib import parse_sndlib_xml

pytestmark = pytest.mark.unit

GOLDEN_COUNTS: dict[str, tuple[int, int, int]] = {
    "abilene": (12, 15, 132),
    "atlanta": (15, 22, 210),
    "brain": (161, 332, 14311),
    "cost266": (37, 57, 1332),
    "dfn-bwin": (10, 45, 90),
    "dfn-gwin": (11, 47, 110),
    "di-yuan": (11, 42, 22),
    "france": (25, 45, 300),
    "geant": (22, 36, 462),
    "germany50": (50, 88, 662),
    "giul39": (39, 172, 1471),
    "india35": (35, 80, 595),
    "janos-us": (26, 84, 650),
    "janos-us-ca": (39, 122, 1482),
    "newyork": (16, 49, 240),
    "nobel-eu": (28, 41, 378),
    "nobel-germany": (17, 26, 121),
    "nobel-us": (14, 21, 91),
    "norway": (27, 51, 702),
    "pdh": (11, 34, 24),
    "pioro40": (40, 89, 780),
    "polska": (12, 18, 66),
    "sun": (27, 102, 67),
    "ta1": (24, 55, 396),
    "ta2": (65, 108, 1869),
    "zib54": (54, 81, 1501),
}


def test_catalog_lists_all_expected_topologies() -> None:
    assert sorted(SNDLIB_TOPOLOGY_NAMES) == sorted(GOLDEN_COUNTS)


@pytest.mark.parametrize("name", sorted(GOLDEN_COUNTS))
def test_each_topology_converts(name: str) -> None:
    topo = load_topology(name)
    nodes_n, links_n, demands_n = GOLDEN_COUNTS[name]

    assert topo.name == name
    assert topo.source_format == "sndlib-xml"
    assert isp_containerlab_node_count(f"isp_{name}") == len(topo.nodes) == nodes_n
    assert len(topo.links) == links_n
    assert len(topo.demands) == demands_n

    node_ids = [node.id for node in topo.nodes]
    link_ids = [link.id for link in topo.links]
    demand_ids = [demand.id for demand in topo.demands]
    assert node_ids == sorted(node_ids)
    assert link_ids == sorted(link_ids)
    assert demand_ids == sorted(demand_ids)

    node_set = set(node_ids)
    link_set = set(link_ids)
    for link in topo.links:
        assert link.source in node_set
        assert link.target in node_set
        # Capacity helper never invents values from additional modules.
        pre = link_preinstalled_capacity(link)
        if link.preinstalled is None:
            assert pre is None
        else:
            assert pre == link.preinstalled.capacity

    for demand in topo.demands:
        assert demand.source in node_set
        assert demand.target in node_set
        assert demand.demand_value > 0
        for path in demand.admissible_paths:
            assert path.link_ids
            assert all(link_id in link_set for link_id in path.link_ids)


def test_catalog_reads_are_isolated_and_match_the_file() -> None:
    path = (
        Path(__file__).resolve().parents[3]
        / "src/nika/net_env/isp/topologies/atlanta.xml"
    )
    original = load_topology(path)
    cached = load_topology("atlanta")
    assert cached == original
    assert isinstance(cached.meta, dict)
    cached.meta["source"] = "edited"
    assert load_topology("atlanta") == original


def test_reject_native_ascii() -> None:
    native = (
        "?SNDlib native format; type: network; version: 1.0\nNODES (\n Atlanta\n)\n"
    )
    with pytest.raises(SndlibUnsupportedError, match="native ASCII"):
        parse_sndlib_xml(native, name="native-demo")


def test_reject_wrong_root() -> None:
    xml = '<?xml version="1.0"?><solution xmlns="http://sndlib.zib.de/network"/>'
    with pytest.raises(SndlibUnsupportedError, match="unsupported root"):
        parse_sndlib_xml(xml, name="bad-root")


@pytest.mark.parametrize(
    ("nodes", "link", "value", "reason"),
    [
        ("AA", "L1", "1", "duplicate node"),
        ("A", "L1", "1", "unknown target node"),
        ("", "L1", "1", "no nodes"),
        ("AB", "missing", "1", "unknown linkId"),
        ("AB", "L1", "NaN", "demandValue must be finite"),
        ("AB", "L1", "1e400", "demandValue must be finite"),
    ],
)
def test_reject_invalid_network(nodes, link, value, reason):
    vertices = "".join(f'<node id="{node}"/>' for node in nodes)
    xml = f"""
    <network xmlns="http://sndlib.zib.de/network">
      <networkStructure>
        <nodes>{vertices}</nodes>
        <links><link id="L1"><source>A</source><target>B</target></link></links>
      </networkStructure>
      <demands><demand id="D1">
        <source>A</source><target>B</target><demandValue>{value}</demandValue>
        <admissiblePaths><admissiblePath id="P1">
          <linkId>{link}</linkId>
        </admissiblePath></admissiblePaths>
      </demand></demands>
    </network>
    """
    with pytest.raises(SndlibValidationError, match=reason):
        parse_sndlib_xml(xml, name="invalid")


def test_reject_invalid_xml() -> None:
    with pytest.raises(SndlibParseError, match="invalid XML"):
        parse_sndlib_xml("<network>", name="broken")


def test_unknown_catalog_name() -> None:
    with pytest.raises(SndlibUnsupportedError, match="unknown ISP topology"):
        load_topology("not-a-real-topo")
