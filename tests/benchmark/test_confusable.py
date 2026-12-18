"""Confusable-fault admission pairs are symmetric across declarations."""

from __future__ import annotations

import pytest

from nika.problems.registry import list_avail_problem_instances
from scripts.release_admission.confusable import FAMILIES, confusable_graph, neighbors

pytestmark = pytest.mark.contract


def test_confusable_pairs_are_symmetric_and_cover_declarations():
    graph = confusable_graph()
    for fault, others in graph.items():
        for other in others:
            assert fault in graph[other], (fault, other)
    for name, cls in list_avail_problem_instances().items():
        for other in cls.CONFUSABLE_WITH:
            assert other in neighbors(name)
            assert name in neighbors(other)
    assert "host_static_blackhole" in neighbors("host_incorrect_gateway")


def test_families_only_add_undeclared_pairs():
    declared = {
        frozenset((name, other))
        for name, cls in list_avail_problem_instances().items()
        for other in cls.CONFUSABLE_WITH
    }
    for group in FAMILIES:
        pairs = {frozenset((a, b)) for i, a in enumerate(group) for b in group[i + 1 :]}
        assert not pairs <= declared, group


def _steps(fault, scenario, inject, **options):
    from nika.agents.oracle.plan import fault_plan

    return fault_plan(fault, scenario, options, inject, offline=True).playbook.steps


def test_campus_vip_answer_alone_cannot_prove_record_error():
    steps = _steps(
        "dns_record_error",
        "campus_lan",
        dict(host_name="dns_server", target_website="web99", target_domain="local"),
        topo_size="s",
    )
    check = steps[-1]
    answer = "web99.local. 3600 IN A 10.1.1.10"
    assert (
        check.evidence
        and check.args({"answer": answer})["host_name"] == "load_balancer"
    )
    healthy = "OWNS=10.200.0.7\nhttp_local=200\nBOOT_MATCH=10.200.0.7/24"
    assert not check.expect(healthy)
    assert check.expect(healthy.replace("OWNS=10.200.0.7", "NOT_OWNED=10.1.1.10"))


@pytest.mark.parametrize(
    "scenario,device,port",
    [("campus_lan", "router_core_2", "eth5"), ("sdn_l3_clos", "leaf_1", "eth0")],
)
def test_corruption_requires_intact_large_icmp_and_tcp_errors(scenario, device, port):
    steps = _steps(
        "device_forwarding_packet_corruption",
        scenario,
        dict(forwarding_device=device, intf_name=port),
        topo_size="l",
    )
    tcp, ping = [step.expect for step in steps if step.evidence]
    assert tcp("TcpInCsumErrorsDelta 70")
    assert not tcp("TcpInCsumErrorsDelta 0")
    assert not ping("200 packets transmitted, 184 received, 8% packet loss")
    assert ping("200 packets transmitted, 200 received, 0% packet loss")


def test_blackhole_sham_still_reads_rib():
    check = _steps(
        "host_static_blackhole",
        "enterprise_branch",
        {"host_name": "dc2_edge"},
        topo_size="l",
    )[-1]
    assert check.evidence
    assert "show ip route vrf all" in check.args({"blackholes": ""})["command"]
    assert not check.expect("B>* 10.0.10.0/24 via 10.0.0.1")
    assert (
        "10.0.10.0/24"
        in check.args({"blackholes": "blackhole 10.0.10.0/24 table 10"})["command"]
    )


@pytest.mark.parametrize(
    "fault,rule",
    [
        (
            "bgp_acl_block",
            "-A INPUT -p tcp -m tcp --dport 179 -j DROP\n-A OUTPUT -p tcp -m tcp --sport 179 -j DROP",
        ),
        ("ospf_acl_block", "-A INPUT -p ospf -j DROP"),
    ],
)
def test_sonic_control_plane_filter_requires_actual_drop(fault, rule):
    steps = _steps(fault, "min3clos", {"host_name": "spine"}, device_profile="sonic")
    check = steps[-1]
    assert check.tool == "exec_shell" and check.args["command"] == "iptables -S"
    assert check.evidence and check.expect(rule)
    assert not check.expect(rule.replace("DROP", "ACCEPT"))
    assert any(s.tool == "sonic_exec_cli" for s in steps)


def test_sonic_peer_query_uses_live_addresses_and_requires_independent_session():
    step = _steps(
        "bgp_asn_misconfig", "min3clos", {"host_name": "spine"}, device_profile="sonic"
    )[-1]
    outputs = {
        "host_bgp": "local AS number 65656",
        "host_addrs": "Ethernet0 10.0.0.1/31 up/up",
        "peer_summary": "10.0.0.1 4 65056 14 20 0 0 0 00:01:07 Idle 0 N/A",
    }
    assert step.tool == "sonic_exec_cli"
    assert step.args(outputs)["command"] == "vtysh -c 'show bgp neighbors 10.0.0.1'"
    neighbor = "BGP neighbor is 10.0.0.1, remote AS 65056, local AS 65001, external link\n  BGP state = Idle"
    assert not step.expect(neighbor, outputs)
    outputs["peer_summary"] += "\n10.0.0.2 4 65002 16 16 3 0 0 00:10:33 0 0 N/A"
    assert step.expect(neighbor, outputs)


def test_truncated_hijacker_interfaces_keep_the_bgp_router_id():
    from nika.problems.security.bgp import _router_addresses

    output = "<output_head>\nBGP router identifier 10.255.0.2, local AS number 65000 VRF default vrf-id 0\n10.255.0.25 4 65000"
    assert _router_addresses(output) == {"10.255.0.2"}


def test_lb_neighbor_targets_an_attached_originator():
    from scripts.release_admission.live import neighbor_rows

    rows, _ = neighbor_rows(
        dict(
            scenario="k8s_lab",
            topo_size="s",
            problem="lb_advertisement_missing",
            inject={"control_node": "controller"},
        )
    )
    assert (
        next(
            row["inject"]["host_name"]
            for row in rows
            if row["problem"] == "bgp_missing_route_advertisement"
        )
        == "leaf_1_1"
    )


@pytest.mark.parametrize("app", ["word", "weather"])
def test_ingress_rate_sham_observes_controller_without_undersized_limit(app):
    import json

    steps = _steps(
        "k8s_ingress_rate_limit_misconfig",
        "k8s_lab",
        {"control_node": "controller", "ingress_ref": f"{app}-ns/{app}-ingress"},
        topo_size="s",
    )
    policy, burst, logs = steps[-3:]
    route = {"host": "datacenter.com", "http": {"paths": [{"path": "/" + app}]}}
    obj = {"metadata": {"annotations": {}}, "spec": {"rules": [route]}}
    healthy = json.dumps({"items": [obj]})
    assert not policy.expect(healthy)
    for step in [burst, logs]:
        assert "/" + app in step.args({"ingress_policy": healthy})["command"]
    assert not logs.expect("")
    obj["metadata"]["annotations"]["nginx.ingress.kubernetes.io/limit-rpm"] = "1"
    assert policy.expect(json.dumps({"items": [obj]}))
    assert logs.expect("limiting requests, excess: 15.507 by zone")


def test_single_homed_peers_must_agree_on_the_rejected_as():
    steps = _steps(
        "bgp_asn_misconfig", "min3clos", {"host_name": "spine"}, device_profile="sonic"
    )
    reason = "Last reset 00:00:03, Notification sent (OPEN Message Error/Bad Peer AS)"
    first = f"BGP neighbor is 10.0.0.1, remote AS 65056, local AS 65001, external link\n  BGP state = Idle\n {reason}"
    second = first.replace("10.0.0.1", "10.0.0.5").replace("65001", "65002")
    outputs = {
        "host_bgp": "local AS number 65656",
        "host_addrs": "Ethernet0 10.0.0.1/31 up/up\nEthernet4 10.0.0.5/31 up/up",
        "peer_summary": "10.0.0.1 4 65056 14 20 0 0 0 00:01:07 Idle 0 N/A",
        "second_peer": second,
    }
    assert steps[-2].args["device_name"] == "leaf2"
    assert steps[-1].expect(first, outputs)
    for other in (
        first,
        "",
        second.replace("65056", "65057"),
        second.replace(reason, "Hold Timer Expired"),
        second.replace("Idle", "Established"),
    ):
        assert not steps[-1].expect(first, {**outputs, "second_peer": other})


def test_fabric_leaf_requires_a_facing_external_as_collision():
    host, peer = _steps(
        "bgp_asn_misconfig", "k8s_lab", {"host_name": "leaf_2_1"}, topo_size="s"
    )
    summary = (
        "local AS number 64517\n"
        "eth0 4 0 66 67 14 0 0 00:02:45 Idle 0 N/A\n"
        " neighbor SPINES remote-as external\n neighbor eth0 interface peer-group SPINES\n"
    )
    established = "eth1 4 64517 66 67 14 0 0 00:02:45 13 14 N/A\n"
    assert host.expect(summary)
    assert not host.expect(summary + established)
    saved = {"host_bgp": summary}
    assert peer.args(saved)["host_name"] == "spine_2_1"
    refusal = (
        summary.replace("SPINES", "LEAFS")
        + established
        + "BGP neighbor on eth0: fe80::1, remote AS 0\n Last reset 00:00:03, Notification sent (OPEN Message Error/Bad Peer AS)"
    )
    assert peer.expect(refusal, saved)
    assert not peer.expect(refusal.replace("Bad Peer AS", "Hold Timer Expired"), saved)
    assert not peer.expect(refusal.replace("on eth0", "on eth1"), saved)
    assert not peer.expect(refusal.replace("on eth0", "on eth0.1"), saved)
    assert not peer.expect(refusal.replace("Last reset", "Previous reset"), saved)
    assert not peer.expect(refusal.replace("64517", "65115"), saved)
    assert not peer.expect(refusal.replace(established, ""), saved)


def test_bgp_withdrawal_neighbor_requires_an_originated_network():
    from scripts.release_admission.live import neighbor_rows

    def plans(scenario, host, **options):
        rows, skipped = neighbor_rows(
            dict(
                scenario=scenario,
                topo_size="s",
                problem="bgp_asn_misconfig",
                inject={"host_name": host},
                **options,
            )
        )
        return {r["problem"]: r["inject"]["host_name"] for r in rows}, skipped

    withdrawal = "bgp_missing_route_advertisement"
    rows, _ = plans("k8s_lab", "leaf_2_1")
    assert rows[withdrawal] in {"leaf_1_1", "leaf_1_2"}
    assert rows["bgp_acl_block"] == "leaf_2_1"
    rows, skipped = plans("min3clos", "spine", device_profile="sonic")
    assert withdrawal not in rows and "no SONiC BGP network" in skipped[withdrawal]
    assert rows["bgp_acl_block"] == "spine"


def test_host_only_neighbor_keeps_its_own_role_on_a_router_task():
    from scripts.release_admission.live import load_neighbor_environment, neighbor_rows

    row = dict(
        scenario="enterprise_branch",
        topo_size="s",
        problem="host_static_blackhole",
        inject={"host_name": "br1_edge"},
    )
    rows, _ = neighbor_rows(row)
    host = next(
        r["inject"]["host_name"]
        for r in rows
        if r["problem"] == "host_incorrect_gateway"
    )
    env, _ = load_neighbor_environment(row)
    assert host in env.hosts and host not in env.routers
