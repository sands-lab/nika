"""Unit tests for enterprise_branch WireGuard helpers and peer-key targets."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from nika.failures.forwarding_encapsulation_policy.wireguard import (
    WRONG_HUB_PEER_PUBLIC_KEY,
    allowed_ips_for_spoke_hub_peer,
)
from nika.net_env.enterprise_branch.addressing import edge_name_for
from nika.net_env.enterprise_branch.topology import (
    SCALE,
    build_topo_spec,
    primary_hq_peer_targets,
    remote_advertised_prefixes_for_spoke,
)
from nika.net_env.enterprise_branch.wireguard import (
    load_key_pairs,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("size", "profile"),
    [(size, profile) for size in ("s", "m", "l") for profile in (None, "iosxr")]
    + [("s", "routeros")],
)
def test_restore_selects_linux_tunnels_and_peer_probes(size, profile):
    from nika.net_env.enterprise_branch.lab import EnterpriseBranch

    env = EnterpriseBranch(topo_size=size, device_profile=profile)
    runtime = MagicMock()
    env.runtime = runtime
    with (
        patch(
            "nika.net_env.enterprise_branch.wireguard.resume_peer_handshakes"
        ) as resume,
        patch("nika.utils.logger.log_event") as log,
    ):
        recovered = env.post_restore()
    expected = {
        node
        for node, identity in env.machine_identities.items()
        if "wireguard" in identity.capabilities and node not in env.native_routers
    }
    assert {call.args[1] for call in resume.call_args_list} == expected
    assert recovered is bool(expected)
    assert all(call.args[0] is runtime for call in resume.call_args_list)
    expected_probes = {
        (node, interface, peer_ip)
        for tunnel in env.built_tunnels
        for node, interface, peer_ip in (
            (edge_name_for(tunnel.spoke), tunnel.spoke_iface, tunnel.hub_tunnel_ip),
            (edge_name_for(tunnel.hub), tunnel.hub_iface, tunnel.spoke_tunnel_ip),
        )
        if node in expected
    }
    assert {
        (call.args[1], interface, peer_ip)
        for call in resume.call_args_list
        for interface, peer_ip in call.args[2]
    } == expected_probes
    if profile == "routeros":
        assert log.call_count == len(env.native_routers)
        assert all(
            call.args[0] == "env_restore_unsupported" for call in log.call_args_list
        )


def test_failed_handshake_recovery_stops_the_trial():
    from nika.net_env.enterprise_branch.wireguard import resume_peer_handshakes

    runtime = MagicMock()
    runtime.exec.return_value = "[TIMEOUT] Command exceeded its execution budget"
    with pytest.raises(RuntimeError, match="WireGuard handshake recovery failed"):
        resume_peer_handshakes(runtime, "edge", [("wg_peer", "192.0.2.1")])


def test_wrong_hub_peer_key_is_not_a_lab_edge_key() -> None:
    used = {pub for _, pub in load_key_pairs()[:10]}
    assert WRONG_HUB_PEER_PUBLIC_KEY not in used


def test_topology_by_size(subtests) -> None:
    # Later builds must leave earlier sites and tunnels intact.
    specs = {size: build_topo_spec(size) for size in ("s", "m", "l")}
    for size, spec in specs.items():
        with subtests.test(size=size, msg="site roles and tunnel counts"):
            _assert_site_roles_and_tunnels(size, spec)
        with subtests.test(size=size, msg="deterministic topology and prefixes"):
            rebuilt = build_topo_spec(size)
            assert spec == rebuilt
            assert spec.advertised_prefixes() == rebuilt.advertised_prefixes()
            assert spec.local_only_prefixes() == rebuilt.local_only_prefixes()

    with subtests.test(size="s", msg="local prefixes"):
        local = specs["s"].local_only_prefixes()
        assert "10.0.40.0/24" in local
        assert "10.0.10.0/24" not in local
    with subtests.test(size="m", msg="local prefixes"):
        local = specs["m"].local_only_prefixes()
        assert "10.0.30.0/24" in local  # HQ IoT
        assert set(local).isdisjoint(specs["m"].advertised_prefixes())


def _assert_site_roles_and_tunnels(size, spec) -> None:
    assert spec.providers == ("isp1", "isp2")
    assert set(spec.sites) >= {"hq", "dc2"}
    assert spec.sites["hq"].lans[0].role == "corp"
    hq_roles = {lan.role for lan in spec.sites["hq"].lans}
    dc2_roles = {lan.role for lan in spec.sites["dc2"].lans}
    expected_hub = set(SCALE[size].hub_roles)
    expected_branch = set(SCALE[size].branch_roles)
    assert hq_roles == expected_hub
    assert dc2_roles == expected_hub
    if size == "s":
        assert "iot" not in hq_roles
    else:
        assert "iot" in hq_roles
    assert spec.sites["hq"].wan_providers == ("isp1", "isp2")
    branches = spec.branch_names()
    assert SCALE[size].branches == len(branches)
    assert spec.hosts_per_lan == SCALE[size].hosts_per_lan
    for br in branches:
        roles = {lan.role for lan in spec.sites[br].lans}
        assert roles == expected_branch
        assert spec.sites[br].wan_providers == ("isp1", "isp2")
        corp = next(lan for lan in spec.sites[br].lans if lan.role == "corp")
        assert len(corp.host_names) == SCALE[size].hosts_per_lan
        for lan in spec.sites[br].lans:
            assert lan.vrf == f"vrf_{lan.role}"
    # Same tunnel kinds per branch + hub interconnect.
    branch_tunnels = [t for t in spec.tunnels if t.local_site in branches]
    assert len(branch_tunnels) == SCALE[size].branches * 3
    hub_ic = [
        t for t in spec.tunnels if t.local_site == "hq" and t.remote_site == "dc2"
    ]
    assert len(hub_ic) == 2


def test_primary_hq_peer_targets_by_size() -> None:
    assert primary_hq_peer_targets("s") == [
        ("br1_edge", "wg_hq"),
        ("br2_edge", "wg_hq"),
    ]
    assert primary_hq_peer_targets("m") == [
        ("br1_edge", "wg_hq"),
        ("br2_edge", "wg_hq"),
        ("br3_edge", "wg_hq"),
        ("br4_edge", "wg_hq"),
    ]
    assert len(primary_hq_peer_targets("l")) == 8


def test_allowed_ips_omits_one_remote_prefix() -> None:
    advertised = [
        "10.0.10.0/24",
        "10.0.20.0/24",
        "10.1.10.0/24",
        "10.2.10.0/24",
    ]
    local = ["10.1.10.0/24"]
    full = allowed_ips_for_spoke_hub_peer(
        advertised_prefixes=advertised,
        local_prefixes=local,
        hub_tunnel_ip="172.30.0.1",
    )
    assert full == ("172.30.0.1/32, 10.0.10.0/24, 10.0.20.0/24, 10.2.10.0/24")
    omitted = allowed_ips_for_spoke_hub_peer(
        advertised_prefixes=advertised,
        local_prefixes=local,
        hub_tunnel_ip="172.30.0.1",
        omit="10.0.20.0/24",
    )
    assert omitted == "172.30.0.1/32, 10.0.10.0/24, 10.2.10.0/24"
    assert "10.0.20.0/24" not in omitted
    assert "172.30.0.1/32" in omitted


def test_remote_advertised_prefixes_for_spoke() -> None:
    remotes = remote_advertised_prefixes_for_spoke("s", "br1")
    assert "10.0.20.0/24" in remotes
    assert "10.0.10.0/24" in remotes
    assert "10.10.10.0/24" in remotes  # dc2 corp
    assert "10.10.20.0/24" in remotes  # dc2 server
    assert "10.2.10.0/24" in remotes
    assert "10.1.10.0/24" not in remotes
    assert "10.0.40.0/24" not in remotes  # guest not advertised


def test_edge_frr_vrf_import_stable() -> None:
    from nika.net_env.enterprise_branch.lab import (
        _render_edge_frr,
    )

    tunnels = {
        "wg_hq": (
            "172.30.0.2/30",
            "172.30.0.1",
            51820,
            "hq",
            True,
            200,
            "100.64.0.1",
        ),
    }
    kwargs = dict(
        hostname="br1_edge",
        asn=65001,
        router_id="100.64.0.17",
        is_hub=False,
        overlay_roles=("corp",),
        local_adv_prefixes=["10.1.10.0/24"],
        tunnels=tunnels,
        peer_asns={"hq": 65000, "br1": 65001},
    )
    a = _render_edge_frr(**kwargs)
    b = _render_edge_frr(**kwargs)
    assert a == b
    assert "router bgp 65001 vrf vrf_corp" in a
    assert "import vrf vrf_corp" in a
    assert "import vrf default" in a
    assert "vrf vrf_guest" not in a
