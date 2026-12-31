"""Probe runners for test-path evaluate_symptom."""

from __future__ import annotations

import ipaddress
import re
import shlex
import time
from dataclasses import asdict, replace
from typing import Any

from pydantic import BaseModel

from nika.net_env.base import NetworkEnvBase, ProbePath
from nika.net_env.net_env_pool import get_probe_path, load_net_env_class
from nika.probes.exec import exec_or_empty
from nika.probes.network import (
    http_body_time_ms,
    http_download_stats,
    http_flows,
    http_ok,
    http_time_ms,
    median_float,
    ping_mtu_blackhole,
    ping_ok,
    ping_stats,
)
from nika.runtime.base import LabRuntime
from nika.runtime.shared.execution import collect_exec_failures, is_timeout_output
from nika.validation.symptom.compare import SymptomExpectation
from nika.validation.symptom.gray_probes import probe_gray_packet_loss
from nika.validation.symptom.types import (
    ProbeKind,
    ProbeSnapshot,
    SymptomClass,
)

ECHO_COUNT = 10


def echo(
    runtime: LabRuntime,
    src: str,
    dst: str,
    *,
    count: int = ECHO_COUNT,
    interval_sec: float = 0.2,
    size: int | None = None,
    df: bool = False,
    interface: str | None = None,
) -> dict[str, Any]:
    """Send ``count`` echoes and return the replies with their TTLs."""
    size_arg = f" -s {size}" if size is not None else ""
    bind = f" -I {shlex.quote(interface)}" if interface else ""
    df_arg = " -M do" if df else ""
    output = exec_or_empty(
        runtime,
        src,
        f"ping -n -c {count} -i {interval_sec} -W 2{size_arg}{df_arg}{bind} {dst}",
        timeout=count * interval_sec + 10.0,
    )
    replies = dict(re.findall(r"(?:icmp_)?seq=(\d+) ttl=(\d+)", output))
    received = len(replies)
    result = {
        "src": src,
        "dst": dst,
        "sent": count,
        "received": received,
        "loss_percent": round(100.0 * (count - received) / count, 1),
        "ttls": sorted({int(ttl) for ttl in replies.values()}),
        # A ping that never ran or was cut off says nothing about the path.
        "measured": bool(output.strip()) and not is_timeout_output(output),
    }
    if interface:
        result["interface"] = interface
        result["transmitted"] = bool(
            re.search(rf"^{count} packets transmitted", output, re.M)
        )
    return result


def is_endpoint_host(name: str) -> bool:
    """Hosts where ACL/ARP/ICMP faults are injected on the endpoint itself."""
    return (
        name.startswith(("pc", "client", "host"))
        or "_corp_pc" in name
        or "_guest_pc" in name
        or "_iot_pc" in name
        or name.endswith(("_srv", "_srv2"))
    )


def _params_get(params: object, key: str, default: str | None = None) -> str | None:
    if params is None:
        return default
    if isinstance(params, BaseModel):
        return getattr(params, key, default)
    if isinstance(params, dict):
        value = params.get(key, default)
        return str(value) if value is not None else default
    value = getattr(params, key, default)
    return str(value) if value is not None else default


def resolve_probe_path(
    scenario: str | None,
    params: object,
    *,
    topo_size: str = "s",
    net_env: NetworkEnvBase | None = None,
) -> ProbePath | None:
    inject_host = _params_get(params, "host_name")
    intf = _params_get(params, "intf_name")
    link_targets = {}
    if net_env is not None and inject_host and intf:
        if callable(getattr(net_env, "link_symptom_targets", None)):
            link_targets = net_env.link_symptom_targets(inject_host, intf) or {}
    observer = (
        _params_get(params, "observer_device")
        or _params_get(params, "symptom_host")
        or inject_host
    )
    path = get_probe_path(
        scenario or "",
        topo_size=topo_size,
        deploy_overrides={"probe_source": observer},
        net_env=net_env,
    )
    if path is None:
        return None
    explicit_observer = _params_get(params, "observer_device")
    src_host = (
        explicit_observer
        or _params_get(params, "symptom_host")
        or link_targets.get("observer_device")
        or path.src_host
    )
    if (
        not explicit_observer
        and inject_host
        and is_endpoint_host(inject_host)
        and inject_host != path.dst_host
    ):
        src_host = inject_host
    dst_ip = (
        _params_get(params, "probe_dst_ip")
        or link_targets.get("probe_dst_ip")
        or path.dst_ip
    )
    peer_host = _params_get(params, "peer_host")
    if inject_host:
        cls = (
            type(net_env) if net_env is not None else load_net_env_class(scenario or "")
        )
        host_path = cls.host_probe_path(
            inject_host,
            replace(path, src_host=src_host, dst_ip=dst_ip),
            peer_host=peer_host,
        )
        src_host, dst_ip, peer_host = (
            host_path.src_host,
            host_path.dst_ip,
            host_path.peer_host,
        )
    else:
        peer_host = peer_host or path.peer_host
    name_url = (
        _params_get(params, "http_name_url") or path.http_name_url or path.http_url
    )
    # Blackhole / incorrect_ip may pass explicit destinations.
    override_dst = _params_get(params, "probe_dst_ip")
    blackhole = _params_get(params, "blackhole_network")
    if override_dst:
        dst_ip = override_dst
    elif blackhole and "/" in blackhole:
        base = blackhole.split("/")[0].rsplit(".", 1)[0]
        dst_ip = f"{base}.2"
    old_ip = _params_get(params, "original_ip") or path.old_ip
    http_url = _params_get(params, "probe_url") or path.http_url
    # Silent destination drop (p4_tcam_entry_corruption): probe the corrupted
    # target, not the scenario default VIP which remains reachable.
    target_ip = _params_get(params, "target_ip")
    if target_ip:
        dst_ip = target_ip
        http_url = f"http://{target_ip}/"
    control_source = _params_get(params, "control_source")
    if (
        control_source
        and not explicit_observer
        and not _params_get(params, "symptom_host")
    ):
        src_host = control_source
    return ProbePath(
        src_host=src_host,
        dst_ip=dst_ip,
        http_url=http_url,
        symptom_url=_params_get(params, "symptom_url") or path.symptom_url,
        control_url=_params_get(params, "control_url") or path.control_url,
        control_plane_host=(
            _params_get(params, "host_name")
            or _params_get(params, "receiver_name")
            or path.control_plane_host
        ),
        ping_count=path.ping_count,
        gray_ping_count=path.gray_ping_count,
        http_name_url=name_url,
        peer_host=peer_host,
        old_ip=old_ip,
        # Only the scenario's own destination has the scenario's ICMP address.
        icmp_ip=path.icmp_ip if dst_ip == path.dst_ip else None,
        dst_host=path.dst_host if dst_ip == path.dst_ip else None,
    )


def run_probe_snapshot(
    runtime: LabRuntime,
    probe_kind: ProbeKind,
    path: ProbePath,
    *,
    params: object = None,
) -> ProbeSnapshot:
    """Measure ``probe_kind`` on ``path`` and record the endpoints probed."""
    with collect_exec_failures() as failures:
        snap = _probe_snapshot(runtime, probe_kind, path, params=params)
    snap.extra.setdefault("probe_path", asdict(path))
    # A command that could not run must not read as an unreachable destination.
    # A timed-out curl is a measurement: the server accepted and never answered.
    unmeasured = [
        failure["error"]
        for failure in failures
        if failure["node"] == path.src_host
        and not ("curl " in failure["cmd"] and failure["error"].startswith("timeout"))
    ]
    if unmeasured:
        snap.extra.setdefault("error", f"probe_not_measured: {unmeasured[0]}")
    return snap


def _dns_snapshot(runtime: LabRuntime, src: str, params: object) -> ProbeSnapshot:
    website = _params_get(params, "target_website")
    domain = _params_get(params, "target_domain")
    if not website or not domain:
        return ProbeSnapshot(extra={"error": "missing_dns_name"})
    name = f"{website}.{domain}"
    output = exec_or_empty(
        runtime, src, f"dig +short A {shlex.quote(name)} 2>/dev/null", timeout=12
    )
    answers = set()
    for line in output.splitlines():
        value = line.strip()
        try:
            if ipaddress.ip_address(value).version == 4:
                answers.add(value)
        except ValueError:
            continue
    return ProbeSnapshot(extra={"dns_name": name, "dns_answers": sorted(answers)})


def _ping_snapshot(
    runtime: LabRuntime, kind: ProbeKind, path: ProbePath, dst: str
) -> ProbeSnapshot:
    if kind == "gray_ping_loss":
        ok, details = probe_gray_packet_loss(
            runtime, replace(path, dst_ip=dst) if path.icmp_ip else path
        )
        if not ok:
            details["gray_probe_failed"] = True
        return ProbeSnapshot(
            ping_ok=details.get("received", 0) > 0,
            loss_percent=details.get("loss_percent"),
            extra=details,
        )
    if kind == "path_ping_loss":
        stats = ping_stats(runtime, path.src_host, dst, count=path.ping_count)
        return ProbeSnapshot(
            ping_ok=stats.received > 0,
            loss_percent=stats.loss_percent,
            rtt_avg_ms=stats.rtt_avg_ms,
            rtt_mdev_ms=stats.rtt_mdev_ms,
        )
    # Three echoes, retried once after a brief pause when 0 replies
    # arrive so a sub-second workload burst on a healthy lab does not
    # read as an unreachable path.
    output = ""
    snap = ProbeSnapshot()
    for attempt in range(2):
        output = exec_or_empty(
            runtime, path.src_host, f"ping -c 3 -i 0.3 -W 2 {dst}", timeout=15
        )
        received = re.search(r"(\d+) (?:packets )?received", output)
        snap.ping_ok = bool(received and int(received[1]) > 0)
        if received:
            snap.extra["ping_received"] = int(received[1])
        if snap.ping_ok or attempt == 1:
            break
        time.sleep(1.0)
    if snap.ping_ok and (ttl := re.search(r"ttl=(\d+)", output)):
        snap.extra["reply_ttl"] = int(ttl[1])
    return snap


def _probe_limit(params: object, key: str, default: int) -> int:
    try:
        return max(1, int(_params_get(params, key, str(default)) or default))
    except ValueError:
        return default


def _download_snapshot(
    runtime: LabRuntime, src: str, url: str, params: object
) -> ProbeSnapshot:
    sample_count = _probe_limit(params, "probe_samples", 1)
    timeout_sec = _probe_limit(params, "probe_timeout_sec", 20)
    times_ms: list[float] = []
    codes: list[str] = []
    for _ in range(sample_count):
        result = http_download_stats(
            runtime,
            src,
            url,
            max_time_sec=timeout_sec,
            connect_timeout_sec=min(5, timeout_sec),
        )
        codes.append(result.http_code)
        if result.ok and result.time_total_s is not None:
            times_ms.append(result.time_total_s * 1000.0)
    success_rate = len(times_ms) / sample_count
    return ProbeSnapshot(
        http_ok=success_rate >= 0.8,
        http_time_ms=max(times_ms) if times_ms else None,
        extra={
            "http_attempts": sample_count,
            "http_successes": len(times_ms),
            "http_error_rate": 1.0 - success_rate,
            "http_median_ms": median_float(times_ms),
            "http_samples_ms": times_ms,
            "http_codes": codes,
        },
    )


def _probe_snapshot(
    runtime: LabRuntime,
    probe_kind: ProbeKind,
    path: ProbePath,
    *,
    params: object = None,
) -> ProbeSnapshot:
    snap = ProbeSnapshot()
    src = path.src_host
    if probe_kind == "dns_answer":
        return _dns_snapshot(runtime, src, params)
    if probe_kind in {"path_ping", "path_ping_loss", "gray_ping_loss"} and path.dst_ip:
        return _ping_snapshot(runtime, probe_kind, path, path.echo_ip or path.dst_ip)
    if probe_kind == "path_mtu_blackhole" and path.dst_ip:
        snap.mtu_blackhole = ping_mtu_blackhole(runtime, src, path.dst_ip)
        snap.ping_ok = ping_ok(runtime, src, path.dst_ip)
        return snap
    if probe_kind == "degradation_http" and path.http_url:
        return _download_snapshot(runtime, src, path.http_url, params)
    url = path.http_name_url if probe_kind == "http_by_name" else path.http_url
    if probe_kind in {"path_http", "http_by_name"} and url:
        if probe_kind == "path_http" and (
            str(_params_get(params, "probe_flows")).lower() == "true"
        ):
            # Several fixed-port flows cover every member of an ECMP group.
            sweep = http_flows(runtime, src, url)
            http_ok_val = sweep.pop("http_ok", None)
            control_ok_val = sweep.pop("control_ok", None)
            snap.http_ok = http_ok_val if isinstance(http_ok_val, bool) else None
            snap.control_ok = (
                control_ok_val if isinstance(control_ok_val, bool) else None
            )
            snap.extra.update(sweep)
            return snap
        snap.http_ok = http_ok(runtime, src, url)
        snap.http_time_ms = http_time_ms(runtime, src, url)
        if probe_kind == "path_http":
            return snap
        lookup = exec_or_empty(
            runtime,
            src,
            f"curl -s -o /dev/null -w '%{{http_code}} %{{time_namelookup}}' "
            f"--connect-timeout 5 --max-time 20 {path.http_name_url}",
            timeout=25,
        ).strip()
        matched = re.fullmatch(r"20[06] (\d+(?:\.\d+)?)", lookup)
        if matched:
            snap.extra["name_lookup_ms"] = float(matched.group(1)) * 1000.0
        return snap
    if probe_kind == "http_body_time" and (path.http_url or path.http_name_url):
        url = path.http_url or path.http_name_url or ""
        # Use header/TTFB timing (captures pre-response application sleep).
        snap.http_time_ms = http_time_ms(runtime, src, url)
        if snap.http_time_ms is None or snap.http_time_ms < 500.0:
            body_ms = http_body_time_ms(runtime, src, url)
            if body_ms is not None:
                snap.http_time_ms = body_ms
        snap.http_ok = snap.http_time_ms is not None
        return snap
    if probe_kind == "isolation_http":
        if path.symptom_url:
            snap.symptom_ok = http_ok(runtime, src, path.symptom_url)
        if path.control_url:
            snap.control_ok = http_ok(runtime, src, path.control_url)
        return snap
    if path.dst_ip:
        snap.ping_ok = ping_ok(runtime, src, path.dst_ip)
    if path.http_url:
        snap.http_ok = http_ok(runtime, src, path.http_url)
    return snap


def symptom_class_to_expect(symptom_class: SymptomClass) -> SymptomExpectation:
    mapping: dict[SymptomClass, SymptomExpectation] = {
        "unreachable": "unreachable",
        "loss": "loss_increased",
        "latency": "latency_increased",
        "gray": "gray_loss",
        "control_plane": "control_plane_down",
        "isolation": "isolation",
        "degradation": "degraded",
        "none": "none",
    }
    return mapping.get(symptom_class, "unreachable")
