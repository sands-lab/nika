"""Read IPv4 prefixes separately from a neighbor's other address families."""

import pytest

pytestmark = pytest.mark.unit


def test_routeros_family_state_matches_vrf_scoped_session_addresses(monkeypatch):
    from nika.net_env.utils.routeros.fault_ops import RouterOsFaultOps

    connections = "0 name=wg-hq1 remote.address=10.31.11.1 afi=ip\n"
    sessions = (
        "0 E remote.address=10.31.12.1@overlay local.afi=ipv6 remote.afi=ip prefix-count=0\n"
        "1 E remote.address=10.31.11.1@overlay local.afi=ip remote.afi=ip prefix-count=3\n"
    )
    ops = RouterOsFaultOps(None, "router")
    monkeypatch.setattr(
        ops,
        "_cli",
        lambda command: connections if "/connection/" in command else sessions,
    )
    assert ops.bgp_ipv4_unicast_status("10.31.11.1") == {
        "configuration": "ip",
        "configured": True,
        "negotiated": True,
        "state": "Established",
        "received_prefix_count": 3,
    }
    sessions = sessions.replace("prefix-count=3", "")
    with pytest.raises(ValueError, match="Unreadable BGP prefix count"):
        ops.bgp_ipv4_unicast_status("10.31.11.1")


def test_oracle_requires_one_established_peer_missing_only_local_ipv4():
    from nika.failures.routing_control_plane.bgp_afi import BGPAddressFamilyNotActivated

    failure = BGPAddressFamilyNotActivated(None)

    def evidence(peer=None):
        params = failure.Params(host_name="router", neighbor_ip=peer)
        return next(
            step.expect
            for step in failure.oracle_playbook(params).steps
            if step.evidence
        )

    connection = "0 name=wg-hq1 remote.address=10.31.11.1 afi=ipv6\n"
    session = "0 E remote.address=10.31.11.1@overlay local.afi=ipv6 remote.afi=ip prefix-count=0\n"
    output = connection + "=== ESTABLISHED BGP SESSIONS ===\n" + session
    any_peer = evidence()
    selected = evidence("10.31.11.1")
    other = evidence("10.31.12.1")
    for check in (any_peer, selected):
        assert check(output)
        assert check(output.replace("afi=ipv6", "afi=ipv6,vpnv4"))

    for invalid in (
        "",
        "tool_error: timeout",
        "failure: command rejected",
        "0 name=peer remote.address=10.31.11.1 afi=ipv6",
    ):
        assert not any_peer(invalid), invalid

    negotiated = output.replace("afi=ipv6", "afi=ip")
    assert not any_peer(negotiated.replace("afi=ip\n", "afi=ip input.filter=bgp-in\n"))
    for old, new in [
        (" afi=ipv6", " afi=ip"),
        (" afi=ipv6", ""),
        ("local.afi=ipv6", "local.afi=ip,ipv6"),
        ("local.afi=ipv6", ""),
        ("remote.afi=ip", "remote.afi=ipv6"),
        ("remote.afi=ip", ""),
        ("10.31.11.1@overlay", "10.31.12.1@overlay"),
    ]:
        assert not any_peer(output.replace(old, new)), (old, new)

    # Another session cannot supply evidence for this connection.
    assert not other(output)
    second = "1 E remote.address=10.31.12.1 local.afi=ip remote.afi=ip prefix-count=0\n"
    assert selected(output + second)
    assert not other(output + second)
    assert not any_peer(output + second + "\n" + session + second)
