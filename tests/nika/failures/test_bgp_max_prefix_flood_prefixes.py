"""bgp_max_prefix_exceeded floods a reproducible, scattered set of more-specifics."""

from __future__ import annotations

import pytest

from nika.failures.routing_control_plane.bgp.max_prefix_exceeded import (
    BGPMaxPrefixExceeded,
)

pytestmark = pytest.mark.unit


def test_flood_prefixes_are_reproducible_and_scattered():
    failure = BGPMaxPrefixExceeded(None)
    prefixes = failure._flood_prefixes(40, peer="AS65002", neighbor_ip="10.0.0.2")
    assert prefixes == failure._flood_prefixes(
        40, peer="AS65002", neighbor_ip="10.0.0.2"
    )
    assert prefixes != failure._flood_prefixes(
        40, peer="AS65003", neighbor_ip="10.0.0.3"
    )
    assert len(set(prefixes)) == 40
    assert all(p.startswith("198.19.") and p.endswith(".0/24") for p in prefixes)
    assert sorted(int(p.split(".")[2]) for p in prefixes) != list(range(40))


def test_withdraw_flood_requires_readable_config_and_removes_tracked_statics(
    monkeypatch,
):
    failure = BGPMaxPrefixExceeded(None)
    prefixes = ["198.19.1.0/24", "198.19.2.0/24"]

    # 1. Empty/unreadable running-config raises instead of skipping Null0 cleanup.
    monkeypatch.setattr(failure, "_frr", lambda _peer, _cmd: "")
    with pytest.raises(RuntimeError, match="Cannot read FRR running-config"):
        failure._withdraw_flood("r2", 65002, prefixes, tracked_statics=prefixes)

    # 2. Tracked statics are withdrawn even if not all appear in initial output,
    #    and post-withdrawal config is checked for remaining Null0 routes.
    configured: list[tuple[str, ...]] = []
    configs = iter(
        [
            "router bgp 65002\n ip route 198.19.1.0/24 Null0\n",
            "router bgp 65002\n",
        ]
    )
    monkeypatch.setattr(failure, "_frr", lambda _peer, _cmd: next(configs))
    monkeypatch.setattr(
        failure, "_configure_frr", lambda _peer, *lines: configured.append(lines)
    )
    failure._withdraw_flood("r2", 65002, prefixes, tracked_statics=prefixes)
    assert configured and "no ip route 198.19.1.0/24 Null0" in configured[0]
    assert "no ip route 198.19.2.0/24 Null0" in configured[0]

    # 3. Remaining Null0 route after withdrawal raises RuntimeError.
    configs = iter(
        [
            "router bgp 65002\n ip route 198.19.1.0/24 Null0\n",
            "router bgp 65002\n ip route 198.19.1.0/24 Null0\n",
        ]
    )
    monkeypatch.setattr(failure, "_frr", lambda _peer, _cmd: next(configs))
    with pytest.raises(RuntimeError, match="Null0 static routes remain"):
        failure._withdraw_flood("r2", 65002, prefixes, tracked_statics=prefixes)
