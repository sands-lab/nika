"""Unit tests for isp inject target helpers (no Docker)."""

from __future__ import annotations

import random

import pytest

from nika.net_env.isp.bgp import compile_bgp_plan
from nika.net_env.isp.igp import IspConfig, compile_isp_plan
from nika.net_env.isp.inject_targets import (
    DEFAULT_HIJACK_PREFIX,
    hijack_speaker_and_prefix,
    isp_inject_params,
    link_endpoint,
    originator_target,
    router_target,
)

pytestmark = pytest.mark.unit


def test_containerlab_ospf_cut_edges_keep_active_igp_links() -> None:
    from nika.failures.support.ospf_topology import ospf_host_cut_edges
    from nika.net_env.net_env_pool import get_net_env_instance

    env = get_net_env_instance(
        "isp_abilene", backend="containerlab", igp="ospf", bgp_mode="ebgp"
    )
    targets = ospf_host_cut_edges(env)
    assert ("atlang", "e1-1") in targets
    assert ("atlam5", "e1-1") in targets
    # Cross-AS links are passive IGP boundaries even when they connect routers.
    assert ("atlang", "e1-3") not in targets


def test_link_and_router_targets_polska(polska_isis_plan) -> None:
    plan = polska_isis_plan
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
    assert isp_inject_params("routing_service_down", inv) == {
        "host_name": router_target(inv, random.Random(42))
    }
    with pytest.raises(ValueError, match="unsupported isp inject failure"):
        isp_inject_params("frr_service_down", inv)


def test_isp_link_symptom_targets_abilene(abilene_ospf_plan) -> None:
    from nika.net_env.isp.inject_targets import isp_link_symptom_targets
    from nika.net_env.isp.traffic.stubs import attach_router_stubs

    plan = abilene_ospf_plan
    attachment = attach_router_stubs(plan)
    inv = attachment.plan.inventory
    device, iface = link_endpoint(inv, rng=random.Random(42))
    targets = isp_link_symptom_targets(inv, device, iface)
    assert targets["symptom_host"].startswith("pc_")
    assert targets["peer_host"].startswith("pc_")
    assert targets["probe_dst_ip"].startswith("10.254.")


def test_bgp_originator_and_hijack(polska_isis_plan) -> None:
    isp_plan = polska_isis_plan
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
    for failure in ("bgp_missing_route_advertisement", "bgp_hijacking"):
        assert isp_inject_params(failure, {}, inventory) == isp_inject_params(
            failure, {}, business
        )


def test_bgp_rpki_leak_target_from_inventory(abilene_ospf_plan) -> None:
    isp_plan = abilene_ospf_plan
    bgp = compile_bgp_plan(isp_plan, "ebgp", rpki=True)
    assert bgp is not None
    params = isp_inject_params(
        "bgp_rpki_invalid_route_leak", isp_plan.inventory, bgp.inventory
    )
    assert params == {"host_name": bgp.inventory["leaker_device"]}


def test_bgp_rtbh_leak_target_from_inventory(abilene_ospf_plan) -> None:
    isp_plan = abilene_ospf_plan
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


def test_bgp_max_prefix_target_ebgp(abilene_isis_plan) -> None:
    isp_plan = abilene_isis_plan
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
    from nika.failures.rca.inventory import load_offline_net_env
    from nika.net_env.net_env_pool import get_probe_path

    env = load_offline_net_env("isp_dfn-bwin", bgp_mode="ebgp")
    assert get_probe_path("isp_dfn-bwin", net_env=env) == path


@pytest.mark.parametrize(
    ("backend", "profile", "houston", "indianapolis"),
    [
        ("kathara", "frr", "eth1", "eth2"),
        ("kathara", "routeros", "eth2", "eth3"),
        ("containerlab", "sonic", "eth2", "eth3"),
    ],
)
def test_link_flap_options_follow_each_backbone_peer(
    backend: str, profile: str, houston: str, indianapolis: str
) -> None:
    from nika.workflows.benchmark.inject_enumerate import enumerate_inject_params

    rows = enumerate_inject_params(
        "link_flap",
        "isp_abilene",
        "s",
        isp_options={
            "igp": "isis",
            "bgp_mode": "none",
            "backend": backend,
            "device_profile": profile,
        },
    )
    paths = {
        row["intf_name"]: (row["symptom_host"], row["peer_host"], row["probe_dst_ip"])
        for row in rows
        if row["host_name"] == "atlang"
    }
    assert paths[houston] == ("pc_atlang", "pc_hstnng", "10.254.0.18")
    assert paths[indianapolis] == ("pc_atlang", "pc_iplsng", "10.254.0.22")
