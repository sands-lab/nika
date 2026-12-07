"""Unit tests for isp inject target helpers (no Docker)."""

from __future__ import annotations

import random

import pytest

from nika.net_env.isp.inject_targets import (
    DEFAULT_HIJACK_PREFIX,
    link_endpoint,
    originator_target,
    router_target,
    hijack_speaker_and_prefix,
    isp_inject_params,
)
from nika.net_env.isp.bgp import compile_bgp_plan
from nika.net_env.isp.igp import IspConfig, compile_isp_plan

pytestmark = pytest.mark.unit


def test_containerlab_ospf_cut_edges_keep_active_igp_links() -> None:
    from nika.net_env.net_env_pool import get_net_env_instance
    from nika.problems.routing_control_plane.ospf import ospf_host_cut_edges

    env = get_net_env_instance(
        "isp_abilene", backend="containerlab", igp="ospf", bgp_mode="ebgp"
    )
    targets = ospf_host_cut_edges(env)
    assert ("atlang", "e1-1") in targets
    assert ("atlam5", "e1-1") in targets
    # Cross-AS links are passive IGP boundaries even when they connect routers.
    assert ("atlang", "e1-3") not in targets


def test_link_and_router_targets_polska() -> None:
    plan = compile_isp_plan(IspConfig(topology="polska"))
    inv = plan.inventory
    device, iface = link_endpoint(inv, rng=random.Random(42))
    assert device
    assert iface.startswith("eth")
    assert {router_target(inv, random.Random(seed)) for seed in range(256)} == {
        n["device"] for n in inv["nodes"]
    }
    params = isp_inject_params("link_down", inv)
    assert params == {"host_name": device, "intf_name": iface}
    assert isp_inject_params("link_capacity_bottleneck", inv) == {
        "host_name": device,
        "intf_name": iface,
    }
    assert isp_inject_params("link_packet_corruption", inv) == {
        "host_name": device,
        "intf_name": iface,
    }
    assert isp_inject_params("frr_service_down", inv) == isp_inject_params(
        "routing_service_down", inv
    )
    assert isp_inject_params("routing_service_down", inv) == {
        "host_name": router_target(inv, random.Random(42))
    }


def test_isp_link_symptom_targets_abilene() -> None:
    from nika.net_env.isp.inject_targets import isp_link_symptom_targets
    from nika.net_env.isp.kathara.lab import _stub_series_all_routers
    from nika.net_env.isp.traffic.stubs import attach_traffic_stubs

    plan = compile_isp_plan(IspConfig(topology="abilene", igp="ospf"))
    attachment = attach_traffic_stubs(
        plan,
        _stub_series_all_routers(plan),
        pop_node_ids=tuple(n.node_id for n in plan.nodes),
    )
    inv = attachment.plan.inventory
    device, iface = link_endpoint(inv, rng=random.Random(42))
    targets = isp_link_symptom_targets(inv, device, iface)
    assert targets["symptom_host"].startswith("pc_")
    assert targets["peer_host"].startswith("pc_")
    assert targets["probe_dst_ip"].startswith("10.254.")


def test_bgp_originator_and_hijack() -> None:
    isp_plan = compile_isp_plan(IspConfig(topology="polska"))
    for mode in ("ibgp_rr", "ebgp"):
        bgp = compile_bgp_plan(isp_plan, mode)
        assert bgp is not None
        bgp_inv = bgp.inventory
        origin = originator_target(bgp_inv, random.Random(42))
        assert origin in {o["device"] for o in bgp_inv["originated"]}
        assert isp_inject_params("bgp_asn_misconfig", isp_plan.inventory, bgp_inv) == {
            "host_name": origin
        }
        missing = isp_inject_params(
            "bgp_missing_route_advertisement", isp_plan.inventory, bgp_inv
        )
        assert missing["host_name"] == origin
        assert missing.get("prefix")
        assert any(
            o["device"] == origin and o["prefix"] == missing["prefix"]
            for o in bgp_inv["originated"]
        )
        hijack = isp_inject_params("bgp_hijacking", isp_plan.inventory, bgp_inv)
        speaker, prefix = hijack_speaker_and_prefix(bgp_inv)
        assert hijack == {"host_name": speaker, "target_network": prefix}
        assert prefix == DEFAULT_HIJACK_PREFIX
        originators = {o["device"] for o in bgp_inv["originated"]}
        if len(bgp_inv["nodes"]) > len(originators):
            assert speaker not in originators


def test_bgp_targets_ignore_rpki_content_prefixes() -> None:
    # The RPKI profile originates its content prefixes; they are not business routes.
    inventory = {
        "nodes": [{"device": d} for d in ("r1", "r2", "r3")],
        "originated": [
            {"device": "r1", "prefix": "198.51.100.0/24"},
            {"device": "r2", "prefix": "203.0.113.0/24"},
            {"device": "r1", "prefix": "192.0.2.0/24"},
        ],
        "leak_prefixes": ["203.0.113.0/24", "192.0.2.0/24"],
    }
    business = {
        **inventory,
        "originated": inventory["originated"][:1],
        "leak_prefixes": [],
    }
    for seed in range(8):
        assert originator_target(inventory, random.Random(seed)) == "r1"
    assert hijack_speaker_and_prefix(inventory) == hijack_speaker_and_prefix(business)
    for problem in ("bgp_missing_route_advertisement", "bgp_hijacking"):
        assert isp_inject_params(problem, {}, inventory) == isp_inject_params(
            problem, {}, business
        )


def test_bgp_rpki_leak_target_from_inventory() -> None:
    isp_plan = compile_isp_plan(IspConfig(topology="abilene", igp="ospf"))
    bgp = compile_bgp_plan(isp_plan, "ebgp", rpki=True)
    assert bgp is not None
    params = isp_inject_params(
        "bgp_rpki_invalid_route_leak", isp_plan.inventory, bgp.inventory
    )
    assert params == {"host_name": bgp.inventory["leaker_device"]}


def test_bgp_rtbh_leak_target_from_inventory() -> None:
    isp_plan = compile_isp_plan(IspConfig(topology="abilene", igp="ospf"))
    bgp = compile_bgp_plan(isp_plan, "ebgp", rtbh=True)
    assert bgp is not None
    params = isp_inject_params(
        "bgp_blackhole_community_leak", isp_plan.inventory, bgp.inventory
    )
    assert params == {"host_name": bgp.inventory["leaker_device"]}
    from nika.net_env.isp.inject_targets import isp_bgp_symptom_targets

    symptoms = isp_bgp_symptom_targets(
        isp_plan.inventory,
        bgp.inventory,
        bgp.inventory["leaker_device"],
        "bgp_blackhole_community_leak",
    )
    assert symptoms["symptom_host"] == bgp.inventory["data_plane_observer_host"]
    assert symptoms["probe_dst_ip"] == "198.51.100.1"


def test_bgp_max_prefix_target_ebgp() -> None:
    isp_plan = compile_isp_plan(IspConfig(topology="abilene"))
    bgp = compile_bgp_plan(isp_plan, "ebgp")
    assert bgp is not None
    params = isp_inject_params(
        "bgp_max_prefix_exceeded", isp_plan.inventory, bgp.inventory
    )
    assert params["receiver_name"]
    assert params["peer_name"]
    assert params["neighbor_ip"]
    assert params["receiver_name"] != params["peer_name"]
    # The session that carries the customer route, the only way it arrives.
    site = bgp.customer_site
    assert (params["receiver_name"], params["peer_name"]) == (
        site.partner,
        site.provider,
    )
    pair = {params["receiver_name"], params["peer_name"]}
    sessions = [
        s
        for s in bgp.inventory["sessions"]
        if s["session_type"] == "ebgp"
        and {s["local_device"], s["remote_device"]} == pair
    ]
    assert sessions


def test_default_probe_path_stays_inside_one_as_under_ebgp() -> None:
    from nika.net_env.isp.inject_targets import isp_topology_probe_path

    plan = compile_isp_plan(IspConfig(topology="dfn-bwin"))
    asn_of = {n.device_name: n.asn for n in compile_bgp_plan(plan, "ebgp").nodes}
    path = isp_topology_probe_path("dfn-bwin", "ebgp")
    peer_router = path.peer_host.removeprefix("pc_")
    assert asn_of[path.control_plane_host] == asn_of[peer_router]
    # Other modes keep the first backbone link, which crosses ASes here.
    assert isp_topology_probe_path("dfn-bwin") != path
    from nika.net_env.net_env_pool import get_probe_path
    from nika.problems.rca.inventory import load_offline_net_env

    env = load_offline_net_env("isp_dfn-bwin", bgp_mode="ebgp")
    assert get_probe_path("isp_dfn-bwin", net_env=env) == path
