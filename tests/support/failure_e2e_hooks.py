"""Failure-specific assertions for parametrized failure E2E tests."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from nika.probes.network import ping_ok
from nika.runtime.shared.host_tc import HostTcController
from nika.utils.polling import wait_until
from nika.validation.symptom.custom import evaluate_custom_baseline


@dataclass
class FailureE2EContext:
    failure_name: str
    scenario: str
    topo_size: str
    failure: Any
    parsed: Any
    runtime: Any
    verify: dict[str, Any] | None = None
    symptom: dict[str, Any] | None = None
    recovered: dict[str, Any] | None = None
    before: Any = None
    original_nano: int | None = None


_LOW_BPS_MAX = 100_000.0
_IPERF_DURATION_SEC = 5


def _ctx_intf(ctx: FailureE2EContext) -> str:
    from nika.failures.rca.inventory import resolve_default_intf

    return resolve_default_intf(
        ctx.parsed.intf_name, ctx.failure.net_env, ctx.parsed.host_name
    )


def _require_probe_path(ctx: FailureE2EContext):
    from nika.validation.symptom.probe import resolve_probe_path

    path = resolve_probe_path(
        ctx.scenario,
        ctx.parsed,
        topo_size=ctx.topo_size or "s",
        net_env=ctx.failure.net_env,
    )
    assert path is not None and path.dst_ip
    return path


def _wait_for_ping(runtime, src: str, dst: str, timeout_sec: float = 90.0) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if ping_ok(runtime, src, dst):
            return
        time.sleep(2.0)
    assert ping_ok(runtime, src, dst)


def _capture_nano_cpus_pre(ctx: FailureE2EContext) -> None:
    from nika.failures.support.cpu_quota_helpers import read_nano_cpus

    ctx.original_nano = read_nano_cpus(ctx.runtime, ctx.parsed.host_name)


def _stash_original_nano(ctx: FailureE2EContext) -> None:
    if ctx.original_nano is not None and ctx.symptom is not None:
        ctx.symptom.setdefault("details", {})["_original_nano"] = ctx.original_nano


def assert_link_down(ctx: FailureE2EContext) -> None:
    from nika.failures.link_interface.link import _link_peer

    endpoint = ctx.parsed.host_name, _ctx_intf(ctx)
    peer = _link_peer(ctx.failure.net_env, *endpoint)
    for node, intf in [endpoint, peer] if peer is not None else [endpoint]:
        link = json.loads(ctx.runtime.exec(node, f"ip -j link show dev {intf}"))[0]
        assert "UP" in link["flags"] and "LOWER_UP" not in link["flags"], link
        assert link["operstate"] == "DOWN", link


def assert_link_down_recover(ctx: FailureE2EContext) -> None:
    assert (
        ctx.runtime.get_interface_operstate(ctx.parsed.host_name, _ctx_intf(ctx))
        == "up"
    )


def assert_link_detach_pre(ctx: FailureE2EContext) -> None:
    path = _require_probe_path(ctx)
    assert ctx.runtime.interface_exists(ctx.parsed.host_name, _ctx_intf(ctx))
    _wait_for_ping(ctx.runtime, path.src_host, path.dst_ip)


def assert_link_detach_recover(ctx: FailureE2EContext) -> None:
    assert ctx.runtime.interface_exists(ctx.parsed.host_name, _ctx_intf(ctx))


def assert_link_flap_pre(ctx: FailureE2EContext) -> None:
    from nika.failures.link_interface.flap_probes import assert_baseline_healthy

    path = _require_probe_path(ctx)
    baseline_ok, baseline = assert_baseline_healthy(ctx.runtime, path)
    assert baseline_ok is True, baseline


def assert_link_flap(ctx: FailureE2EContext) -> None:
    assert ctx.symptom is not None
    comparison = ctx.symptom["details"]["comparison"]
    assert comparison["periodic_loss"] or comparison.get("rerouted"), ctx.symptom


def _capacity_throughput(ctx: FailureE2EContext, port: int) -> float | None:
    from nika.probes.network import iperf_throughput_bps

    ends = ctx.before
    return iperf_throughput_bps(
        ctx.runtime,
        ends["src"],
        ends["dst_host"],
        ends["dst"],
        duration_sec=_IPERF_DURATION_SEC,
        port=port,
    )


def assert_link_capacity_bottleneck_pre(ctx: FailureE2EContext) -> None:
    from nika.failures.support.data_plane_probes import probe_ends

    # The control peer can differ from the node that owns the destination IP.
    ends = probe_ends(ctx.failure, ctx.parsed)
    assert "error" not in ends, ends
    ctx.before = ends
    _wait_for_ping(ctx.runtime, ends["src"], ends["dst"])
    baseline_bps = _capacity_throughput(ctx, 15211)
    assert baseline_bps is not None and baseline_bps > _LOW_BPS_MAX, baseline_bps
    ctx.before["baseline_bps"] = baseline_bps


def assert_link_capacity_bottleneck(ctx: FailureE2EContext) -> None:
    from nika.failures.link_interface.link import _link_peer
    from nika.probes.network import ping_stats

    baseline_bps = ctx.before["baseline_bps"]
    resolved_intf = _ctx_intf(ctx)
    target = ctx.parsed.host_name, resolved_intf
    peer = _link_peer(ctx.failure.net_env, *target)
    assert peer is not None, target
    for node, intf in (target, peer):
        qdisc = ctx.runtime.exec(node, f"tc qdisc show dev {intf}").lower()
        assert qdisc.lstrip().startswith("qdisc "), (node, intf, qdisc)
        assert "tbf" not in qdisc and "netem" not in qdisc, (node, intf, qdisc)

    host_tc = HostTcController(ctx.runtime)
    shaped = host_tc.egress_dev(*target)
    assert shaped == host_tc.peer_name(*peer), (shaped, peer)
    qdisc = host_tc.qdisc(shaped).lower()
    assert "tbf" in qdisc, (shaped, qdisc)

    # The symptom probe may already have filled the TBF queue. ICMP may be
    # dropped while the receiver's byte counter still proves traffic flows.
    after_ping = ping_stats(
        ctx.runtime, ctx.before["src"], ctx.before["dst"], count=5, interval_sec=0.2
    )
    after = ctx.symptom["details"]["after"]
    assert after_ping.received > 0 or after["received_bytes"] > 0, (
        after_ping.raw,
        after,
    )
    injected_bps = _capacity_throughput(ctx, 15212)
    limited = host_tc.tbf_overlimits(shaped)
    assert limited is not None and limited > 0, (shaped, limited)
    if injected_bps is not None:
        assert float(injected_bps) < _LOW_BPS_MAX or (
            float(injected_bps) < float(baseline_bps) * 0.5
        ), (baseline_bps, injected_bps)


def assert_link_capacity_bottleneck_recover(ctx: FailureE2EContext) -> None:
    restored_bps = _capacity_throughput(ctx, 15213)
    assert restored_bps is not None and float(restored_bps) > _LOW_BPS_MAX


def assert_load_balancer_overload(ctx: FailureE2EContext) -> None:
    _stash_original_nano(ctx)
    artifact = ctx.verify["details"]
    assert artifact["load_running"] is True
    assert artifact["capacity_ok"] is True
    assert artifact["nginx_running"] is True
    details = ctx.symptom["details"]
    assert details["degraded"] is True
    assert details["control_ok"] is True


def assert_load_balancer_overload_recover(ctx: FailureE2EContext) -> None:
    from nika.failures.support.cpu_quota_helpers import read_nano_cpus

    assert ctx.symptom is not None
    original_nano = ctx.symptom.get("details", {}).get("_original_nano")
    if original_nano is not None:
        assert read_nano_cpus(ctx.runtime, ctx.parsed.host_name) == original_nano


def assert_sender_resource_contention_pre(ctx: FailureE2EContext) -> None:
    from nika.failures.support.cpu_quota_helpers import read_nano_cpus
    from nika.probes.network import http_download_stats, ping_stats

    ctx.original_nano = read_nano_cpus(ctx.runtime, ctx.parsed.host_name)
    # Clos/SDN nginx only serves index.html; stage /small.bin before the probe.
    ensure = getattr(ctx.failure, "_ensure_http_objects", None)
    if callable(ensure):
        ensure(ctx.parsed)
    small_ok = http_download_stats(
        ctx.runtime, ctx.parsed.client_host, ctx.parsed.small_url, max_time_sec=30
    )
    assert small_ok.ok, small_ok.raw
    healthy_rtt = ping_stats(
        ctx.runtime,
        ctx.parsed.client_host,
        ctx.parsed.dst_ip,
        count=10,
        interval_sec=0.2,
    )
    assert healthy_rtt.loss_percent < 5.0
    assert healthy_rtt.rtt_avg_ms is not None
    ctx.before = healthy_rtt


def assert_sender_resource_contention(ctx: FailureE2EContext) -> None:
    from nika.probes.network import http_download_stats, ping_stats

    _stash_original_nano(ctx)
    artifact = ctx.verify["details"]
    assert artifact["workload_running"] is True
    assert artifact["quota_ok"] is True
    assert artifact.get("cpu_http_running", True) is True
    details = ctx.symptom["details"]
    assert details["control_ok"] is True
    assert details["small_http_ok"] is True
    assert details["throughput_ratio"] is not None
    fault_rtt = ping_stats(
        ctx.runtime,
        ctx.parsed.client_host,
        ctx.parsed.dst_ip,
        count=10,
        interval_sec=0.2,
    )
    # Path health under CPU starvation: low loss + small HTTP. ICMP RTT to the
    # contended host is expected to inflate and is not a path-failure signal.
    assert fault_rtt.loss_percent < 5.0
    assert fault_rtt.rtt_avg_ms is not None
    small_fault = http_download_stats(
        ctx.runtime, ctx.parsed.client_host, ctx.parsed.small_url, max_time_sec=30
    )
    assert small_fault.ok, small_fault.raw


def assert_sender_resource_contention_recover(ctx: FailureE2EContext) -> None:
    from nika.failures.endpoint_application.transport import (
        _RECOVER_THROUGHPUT_MIN_RATIO,
    )
    from nika.failures.support.cpu_quota_helpers import read_nano_cpus

    original_nano = ctx.symptom.get("details", {}).get("_original_nano")
    if original_nano is None:
        original_nano = read_nano_cpus(ctx.runtime, ctx.parsed.host_name)
    assert read_nano_cpus(ctx.runtime, ctx.parsed.host_name) == original_nano
    assert ctx.recovered is not None
    assert ctx.recovered["details"]["workload_gone"] is True
    details = ctx.recovered["details"]
    restored_bps = details["restored_throughput_bps"]
    baseline_bps = details["baseline_throughput_bps"]
    assert restored_bps is not None and baseline_bps
    assert restored_bps >= _RECOVER_THROUGHPUT_MIN_RATIO * baseline_bps, (
        f"restored={restored_bps:.0f} baseline={baseline_bps:.0f}"
    )


def assert_bmv2_switch_down_pre(ctx: FailureE2EContext) -> None:
    import time

    from nika.probes.network import http_ok

    path = _require_probe_path(ctx)
    # Gateway VIP is L4-translated TCP/80 and does not answer ICMP. Fabric
    # webs are pingable; prefer HTTP when the probe path has a URL.
    for _ in range(8):
        if path.http_url and http_ok(ctx.runtime, path.src_host, path.http_url):
            return
        if path.dst_ip and ping_ok(ctx.runtime, path.src_host, path.dst_ip):
            return
        time.sleep(1.0)
    if path.http_url:
        assert http_ok(ctx.runtime, path.src_host, path.http_url), path
    else:
        assert ping_ok(ctx.runtime, path.src_host, path.dst_ip)


def assert_bmv2_switch_down(ctx: FailureE2EContext) -> None:
    assert ctx.symptom is not None
    after = ctx.symptom.get("after", {})
    assert after.get("http_ok") is False or after.get("ping_ok") is False, ctx.symptom


def assert_incast_pre(ctx: FailureE2EContext) -> None:
    from nika.validation.symptom.probe import resolve_probe_path, run_probe_snapshot

    path = resolve_probe_path(
        ctx.scenario, ctx.parsed, topo_size=ctx.topo_size, net_env=ctx.failure.net_env
    )
    assert path is not None and path.dst_ip
    # Healthy baseline: the receiver answers pings before the bursts start.
    before = run_probe_snapshot(ctx.runtime, "path_ping_loss", path, params=ctx.parsed)
    assert before.ping_ok is True, before.as_dict()
    assert before.rtt_avg_ms is not None and before.rtt_avg_ms > 0
    ctx.before = before


def resolve_bgp_hijack_target(ctx: FailureE2EContext) -> None:
    """Pin the default hijacked prefix so the probe can watch it before inject."""
    if ctx.parsed.target_network is None:
        ctx.parsed.target_network = ctx.failure._default_target_network()


def assert_bgp_hijack_recover(ctx: FailureE2EContext) -> None:
    repeated = ctx.failure.recover_fault(ctx.parsed)
    assert repeated["verified"], repeated
    assert wait_until(
        lambda: evaluate_custom_baseline("bgp_hijacking", ctx.failure, ctx.parsed)[0],
        45,
    )


def assert_receiver_resource_contention_pre(ctx: FailureE2EContext) -> None:
    """Ensure the receiver can fetch a large object before contention."""
    from nika.probes.network import http_download_stats

    if ctx.scenario == "campus_lan":
        url = ctx.failure._ensure_peer_large_object(ctx.parsed)
        bps, seconds = ctx.failure._median_large_stats(
            ctx.parsed, url, max_time_sec=120
        )
        assert bps and seconds, ctx.failure._last_downloads
        return

    ensure = getattr(ctx.failure, "_ensure_peer_large_object", None)
    url = ensure(ctx.parsed) if callable(ensure) else None
    if not url:
        path = _require_probe_path(ctx)
        assert path is not None and path.http_url, path
        url = path.http_url
    stats = http_download_stats(ctx.runtime, ctx.parsed.host_name, url, max_time_sec=60)
    assert stats.ok, stats.raw
    ctx.before = stats


def assert_isolation_http_pre(ctx: FailureE2EContext) -> None:
    """Capture healthy isolation probe (symptom up, control up when probed)."""
    from nika.validation.symptom import get_symptom_contract
    from nika.validation.symptom.probe import resolve_probe_path, run_probe_snapshot

    contract = get_symptom_contract(ctx.failure_name)
    if contract.probe == "custom":
        from nika.validation.symptom.custom import evaluate_custom_baseline

        before = evaluate_custom_baseline(ctx.failure_name, ctx.failure, ctx.parsed)
        assert before is not None and before[0] is True, before
        return
    path = resolve_probe_path(
        ctx.scenario, ctx.parsed, topo_size=ctx.topo_size, net_env=ctx.failure.net_env
    )
    assert path is not None
    before = run_probe_snapshot(ctx.runtime, contract.probe, path, params=ctx.parsed)
    assert before.symptom_ok is True, before.as_dict()
    if before.control_ok is not None:
        assert before.control_ok is True, before.as_dict()
    ctx.before = before


def assert_tcp_rwnd_pre(ctx: FailureE2EContext) -> None:
    from nika.failures.traffic_queueing_resource.tcp_rwnd_helpers import (
        _bytes_from,
        primary_ipv4,
        read_sysctl_snapshot,
    )
    from nika.probes.network import (
        http_download_stats,
        iperf_throughput_bps,
        median_throughput_bps,
        ping_stats,
    )
    from nika.traffic.workload import BULK_DOWNLOAD
    from nika.utils.polling import wait_until

    receiver = ctx.parsed.host_name
    sender_host = ctx.parsed.sender_host
    sender_ip = ctx.parsed.sender_ip
    small_url = ctx.parsed.small_url
    large_url = ctx.parsed.large_url

    # Enterprise sync clients spread their initial downloads over 60 seconds.
    # Measure the baseline only after all declared downloads carry data, so
    # later clients cannot change the competing traffic across the comparison.
    workload = ctx.failure.net_env.business_workload()
    assert workload is not None
    receivers = [target[0] for target in workload.targets(BULK_DOWNLOAD)]
    assert receivers
    assert wait_until(
        lambda: all(
            sum(_bytes_from(ctx.runtime, host, sender_ip).values()) > 0
            for host in receivers
        ),
        75,
        interval_s=1,
    ), receivers
    receiver_ip = primary_ipv4(ctx.runtime, receiver)
    assert receiver_ip

    small_ok = None
    for _ in range(30):
        small_ok = http_download_stats(
            ctx.runtime, receiver, small_url, max_time_sec=30
        )
        if small_ok.ok:
            break
        time.sleep(2)
    assert small_ok is not None and small_ok.ok, (
        small_ok.raw if small_ok else "no_probe"
    )

    healthy_rtt = ping_stats(
        ctx.runtime, receiver, sender_ip, count=5, interval_sec=0.2
    )
    assert healthy_rtt.rtt_avg_ms is not None
    assert healthy_rtt.rtt_avg_ms > 30.0
    assert healthy_rtt.loss_percent < 5.0

    healthy_bps = iperf_throughput_bps(
        ctx.runtime, sender_host, receiver, receiver_ip, duration_sec=3
    )
    assert healthy_bps is not None and healthy_bps > 0

    healthy_http = median_throughput_bps(
        ctx.runtime,
        receiver,
        large_url,
        trials=1,
        max_time_sec=60,
        max_bytes=2 * 1024 * 1024,
    )
    assert healthy_http is not None and healthy_http > 0
    ctx.before = {
        "healthy_rtt": healthy_rtt,
        "healthy_bps": healthy_bps,
        "healthy_http": healthy_http,
        "receiver_ip": receiver_ip,
        "_original_sysctl": read_sysctl_snapshot(ctx.runtime, receiver),
    }


def assert_tcp_rwnd(ctx: FailureE2EContext) -> None:
    from nika.failures.traffic_queueing_resource.tcp_rwnd_helpers import sysctl_get
    from nika.probes.network import (
        http_download_stats,
        iperf_throughput_bps,
        median_throughput_bps,
        ping_stats,
    )

    baseline = ctx.before
    receiver = ctx.parsed.host_name
    sender_host = ctx.parsed.sender_host
    sender_ip = ctx.parsed.sender_ip
    small_url = ctx.parsed.small_url
    large_url = ctx.parsed.large_url
    receiver_ip = baseline["receiver_ip"]

    assert sysctl_get(ctx.runtime, receiver, "net.ipv4.tcp_moderate_rcvbuf") == "0"

    small_fault = http_download_stats(ctx.runtime, receiver, small_url, max_time_sec=30)
    assert small_fault.ok, small_fault.raw
    fault_rtt = ping_stats(ctx.runtime, receiver, sender_ip, count=5, interval_sec=0.2)
    assert fault_rtt.loss_percent < 5.0
    assert fault_rtt.rtt_avg_ms is not None
    assert fault_rtt.rtt_avg_ms < baseline["healthy_rtt"].rtt_avg_ms * 1.5

    fault_bps = iperf_throughput_bps(
        ctx.runtime, sender_host, receiver, receiver_ip, duration_sec=3
    )
    assert fault_bps is not None
    assert fault_bps / baseline["healthy_bps"] < 0.5

    fault_http = median_throughput_bps(
        ctx.runtime,
        receiver,
        large_url,
        trials=1,
        max_time_sec=60,
        max_bytes=2 * 1024 * 1024,
    )
    assert fault_http is not None
    assert fault_http / baseline["healthy_http"] < 0.5

    target = ctx.verify["details"]["target_buffer_bytes"]
    rmem = sysctl_get(ctx.runtime, receiver, "net.ipv4.tcp_rmem")
    assert str(target) in rmem.replace("\t", " ")


def assert_tcp_rwnd_recover(ctx: FailureE2EContext) -> None:
    from nika.failures.support.perf_helpers import (
        HEALTHY_RWND_SHARE_MAX as _HEALTHY_RWND_SHARE_MAX,
    )
    from nika.failures.support.perf_helpers import (
        STREAM_RUNS as _STREAM_RUNS,
    )
    from nika.failures.support.perf_helpers import (
        median_rwnd_share as _median_rwnd_share,
    )
    from nika.failures.support.perf_helpers import (
        start_sink as _start_sink,
    )
    from nika.failures.support.perf_helpers import (
        stream as _stream,
    )
    from nika.failures.traffic_queueing_resource.tcp_rwnd_helpers import (
        read_sysctl_snapshot,
    )
    from nika.probes.network import iperf_throughput_bps

    baseline = ctx.before
    receiver = ctx.parsed.host_name
    original = baseline["_original_sysctl"]
    assert read_sysctl_snapshot(ctx.runtime, receiver) == original

    restored_bps = iperf_throughput_bps(
        ctx.runtime,
        ctx.parsed.sender_host,
        receiver,
        baseline["receiver_ip"],
        duration_sec=3,
    )
    baseline["restored_bps"] = restored_bps
    assert restored_bps is not None
    assert restored_bps / baseline["healthy_bps"] >= 0.8, (
        baseline["healthy_bps"],
        restored_bps,
    )
    # A fresh connection must also stop waiting on the receiver's window.
    _start_sink(ctx.runtime, receiver)
    streams = [
        _stream(ctx.runtime, ctx.parsed.sender_host, baseline["receiver_ip"])
        for _ in range(_STREAM_RUNS)
    ]
    baseline["recovered_streams"] = streams
    assert all(stream["ok"] for stream in streams), streams
    share = _median_rwnd_share(streams)
    assert share is not None and share <= _HEALTHY_RWND_SHARE_MAX, streams


def assert_ospf_acl_withdrawal(ctx: FailureE2EContext) -> None:
    from nika.failures.support.ospf import ospf_health
    from nika.utils.polling import wait_until

    observed = {}

    def withdrawn():
        observed.update(ospf_health(ctx.failure, ctx.parsed.host_name))
        return not observed["neighbors"] and not observed["routes"]

    assert wait_until(withdrawn, 90, interval_s=3), observed


def assert_ospf_acl_recover(ctx: FailureE2EContext) -> None:
    assert ctx.recovered is not None
    assert ctx.recovered["verified"] is True, ctx.recovered


def assert_ospf_stubs_recover(ctx: FailureE2EContext) -> None:
    from nika.failures.support.routing_state import ospf_routes
    from nika.utils.polling import wait_until

    stubs = ctx.failure._audit_ospf_stubs["stubs"]

    def restored():
        observers = {
            r for prefixes in stubs.values() for obs in prefixes.values() for r in obs
        }
        routed = {r: ospf_routes(ctx.failure, r) for r in observers}
        return all(
            prefix in routed[r]
            for prefixes in stubs.values()
            for prefix, obs in prefixes.items()
            for r in obs
        )

    assert wait_until(restored, 180), stubs


def assert_bgp_adjacencies_recover(ctx: FailureE2EContext) -> None:
    from nika.failures.support.routing_adjacencies import (
        is_up,
        read_view,
        routing_plan,
    )
    from nika.utils.polling import wait_until

    plan = routing_plan(ctx.failure)
    assert plan is not None

    def restored():
        states, _, errors = read_view(ctx.failure, ctx.parsed.host_name, plan)
        return not errors and all(is_up("bgp", states.get(key)) for key in plan["up"])

    assert wait_until(restored, 180), plan


def assert_readiness_probe_recover(ctx: FailureE2EContext) -> None:
    from nika.failures.support.kubernetes.objects import LAST_APPLIED
    from nika.failures.support.kubernetes.probes import target_port_baseline

    failure = ctx.failure
    original = failure._original
    meta = original["metadata"]
    live = failure.runtime.lab_api.kubectl_json(
        failure.control_node(ctx.parsed),
        f"get deploy {meta['name']} -n {meta['namespace']}",
    )
    assert live["spec"] == original["spec"]
    assert (live["metadata"].get("annotations") or {}).get(LAST_APPLIED) == (
        meta.get("annotations") or {}
    ).get(LAST_APPLIED)
    healthy, traffic = target_port_baseline(failure, ctx.parsed)
    assert healthy, traffic


def assert_ospf_cut_edge_recover(ctx: FailureE2EContext) -> None:
    from nika.probes.network import ping_stats

    base = ctx.failure._audit_ospf_cut_link
    _wait_for_ping(ctx.runtime, base["src"], base["dst"])
    loss = ping_stats(
        ctx.runtime, base["src"], base["dst"], count=5, interval_sec=0.2
    ).loss_percent
    assert loss == 0.0, {"src": base["src"], "dst": base["dst"], "loss": loss}
    resources = [item.id for item in ctx.failure.root_cause_resources(ctx.parsed)]
    host = ctx.parsed.host_name
    if ctx.failure_name == "ospf_stub_area_mismatch":
        assert resources == [f"node/{host}"]
    else:
        # Either end of a timer mismatch is a valid diagnosis.
        from nika.failures.rca.inventory import links_at_endpoint, parse_endpoint

        endpoint = f"{host}:{ctx.parsed.intf_name}"
        (link,) = links_at_endpoint(ctx.failure.net_env, endpoint)
        (peer,) = [end for end in link if end != endpoint]
        assert resources == [
            f"interface/{node}/{port}"
            for node, port in map(parse_endpoint, (endpoint, peer))
        ]


def assert_max_prefix_recover(ctx: FailureE2EContext) -> None:
    """The customer regains reachability after the receiver relearns its route."""
    site = ctx.failure.customer_route(ctx.parsed.receiver_name, ctx.parsed.peer_name)
    assert site is not None
    assert not ctx.failure._discover_flood_prefixes(ctx.parsed.peer_name)
    _wait_for_ping(ctx.runtime, str(site["host"]), str(site["service_address"]))


def assert_bgp_md5_recover(ctx: FailureE2EContext) -> None:
    from nika.failures.routing_control_plane.bgp.md5_probes import _received_prefixes
    from nika.utils.polling import wait_until

    assert_bgp_adjacencies_recover(ctx)
    base = ctx.failure._audit_md5
    assert wait_until(
        lambda: (
            set(base["prefixes"])
            <= _received_prefixes(ctx.failure, base["observer"], base["local_address"])
        ),
        180,
    ), base


def assert_ipv4_family_recover(ctx: FailureE2EContext) -> None:
    assert (
        ctx.failure.root_cause_resources(ctx.parsed)[0].id
        == f"node/{ctx.parsed.host_name}"
    )
    baseline = ctx.failure._audit_ipv4_family
    status = ctx.failure.ipv4_status(ctx.parsed.host_name, baseline["neighbor_ip"])
    prefixes = ctx.failure.ipv4_prefixes(ctx.parsed.host_name, baseline["neighbor_ip"])
    assert status["state"] == "Established", status
    assert status["configured"] and status["negotiated"], status
    assert status["received_prefix_count"] > 0, status
    assert set(baseline["prefixes"]) <= prefixes, prefixes


def assert_overlay_ef_recover(ctx: FailureE2EContext) -> None:
    assert (
        ctx.failure.root_cause_resources(ctx.parsed)[0].id
        == f"node/{ctx.parsed.host_name}"
    )


def assert_prefix_length_recover(ctx: FailureE2EContext) -> None:
    from nika.failures.routing_control_plane.bgp_prefix_probes import (
        prefix_length_baseline,
    )

    healthy, reading = prefix_length_baseline(ctx.failure, ctx.parsed)
    assert healthy, reading


HOOKS: dict[str, dict[str, Any]] = {
    "overlay_qos_ef_undersized": {"post_recover": assert_overlay_ef_recover},
    "bgp_prefix_list_length_mismatch": {"post_recover": assert_prefix_length_recover},
    "bgp_address_family_not_activated": {"post_recover": assert_ipv4_family_recover},
    "k8s_readiness_probe_misconfig": {
        "post_recover": assert_readiness_probe_recover,
    },
    "ospf_hello_interval_mismatch": {"post_recover": assert_ospf_cut_edge_recover},
    "ospf_stub_area_mismatch": {"post_recover": assert_ospf_cut_edge_recover},
    "ospf_acl_block": {
        "post_inject": assert_ospf_acl_withdrawal,
        "post_recover": assert_ospf_acl_recover,
    },
    "ospf_duplicate_router_id": {"post_recover": assert_ospf_stubs_recover},
    "bgp_max_prefix_exceeded": {"post_recover": assert_max_prefix_recover},
    "bgp_ttl_security_mismatch": {"post_recover": assert_bgp_adjacencies_recover},
    "bgp_md5_password_mismatch": {"post_recover": assert_bgp_md5_recover},
    "link_down": {
        "post_inject": assert_link_down,
        "post_recover": assert_link_down_recover,
    },
    "link_detach": {
        "pre_inject": assert_link_detach_pre,
        "post_recover": assert_link_detach_recover,
    },
    "link_flap": {
        "pre_inject": assert_link_flap_pre,
        "post_inject": assert_link_flap,
    },
    "link_capacity_bottleneck": {
        "pre_inject": assert_link_capacity_bottleneck_pre,
        "post_inject": assert_link_capacity_bottleneck,
        "post_recover": assert_link_capacity_bottleneck_recover,
    },
    "load_balancer_overload": {
        "pre_inject": _capture_nano_cpus_pre,
        "post_inject": assert_load_balancer_overload,
        "post_recover": assert_load_balancer_overload_recover,
    },
    "sender_resource_contention": {
        "pre_inject": assert_sender_resource_contention_pre,
        "post_inject": assert_sender_resource_contention,
        "post_recover": assert_sender_resource_contention_recover,
    },
    "bmv2_switch_down": {
        "pre_inject": assert_bmv2_switch_down_pre,
        "post_inject": assert_bmv2_switch_down,
    },
    "incast_traffic_network_limitation": {
        "pre_inject": assert_incast_pre,
    },
    "receiver_resource_contention": {
        "pre_inject": assert_receiver_resource_contention_pre,
    },
    "bgp_hijacking": {
        "pre_inject": resolve_bgp_hijack_target,
        "post_recover": assert_bgp_hijack_recover,
    },
    "k8s_networkpolicy_deny": {
        "pre_inject": assert_isolation_http_pre,
    },
    "k8s_coredns_isolated": {
        "pre_inject": assert_isolation_http_pre,
    },
    "tcp_receive_window_limited": {
        "pre_inject": assert_tcp_rwnd_pre,
        "post_inject": assert_tcp_rwnd,
        "post_recover": assert_tcp_rwnd_recover,
    },
}
