"""Shared topology-peer, burst-loss, throughput, target-selection, and oracle helpers for link faults."""

from __future__ import annotations

import re
import shlex

from nika.failures.rca.inventory import (
    iter_link_termination_points,
    kernel_data_interface,
    parse_endpoint,
    resolve_default_intf,
)
from nika.failures.rca.inventory import link_peer as _link_peer
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    addr_step,
    all_of,
    carrier_read,
    contains,
    is_ip_node,
    lacks,
    router_cli,
    shell,
    srl_cli,
    toward,
)
from nika.failures.support.router_ops import native_router_profile
from nika.traffic.workload import BULK_TRANSIT

_RATE_RE = re.compile(r"([0-9.]+)\s*([KMG]?)bits/sec\b.*\breceiver\b")
_RATE_SCALE = {"": 1.0, "K": 1e3, "M": 1e6, "G": 1e9}


def _role(net_env, node: str) -> str | None:
    identity = (getattr(net_env, "machine_identities", None) or {}).get(node)
    return None if identity is None else getattr(identity.role, "value", identity.role)


def _single_homed(net_env, node: str) -> bool:
    """An end host: every path to or from it crosses its one data link."""
    return is_ip_node(net_env, node) and _role(net_env, node) in ("host", "service")


def _remote_host(net_env, exclude: set[str]) -> str | None:
    """An addressed end host elsewhere in the lab, used as a probe endpoint."""
    names = list(getattr(net_env, "hosts", None) or []) + sorted(
        getattr(net_env, "machine_identities", None) or {}
    )
    return next(
        (n for n in names if n not in exclude and _single_homed(net_env, n)), None
    )


def _probe_ends(net_env, node: str, intf: str) -> tuple[str, tuple[str, str]] | None:
    """Probe source and addressed target whose path crosses ``node:intf`` outbound.

    Both link ends when both hold addresses. When one end is a switch (OVS,
    BMv2, SR Linux), the addressed end must be an end host and the other probe
    end is a host elsewhere in the lab, reached through that switch. ``None``
    when no such pair exists (for example a switch-to-switch link). The
    target interface carries the kernel name its node reports.
    """
    peer = _link_peer(net_env, node, intf)
    if peer is None:
        return None
    src, target = None, None
    if all(
        is_ip_node(net_env, host)
        and native_router_profile(net_env, host) is None
        and not srl_cli(net_env, host)
        for host in (node, peer[0])
    ):
        src, target = node, peer
    elif _single_homed(net_env, node):
        remote = _remote_host(net_env, {node, peer[0]})
        if remote is not None:
            src, target = node, (remote, resolve_default_intf("eth0", net_env, remote))
    if target is None and _single_homed(net_env, peer[0]):
        remote = _remote_host(net_env, {node, peer[0]})
        if remote is not None:
            src, target = remote, peer
    if target is None or src is None:
        return None
    return src, (target[0], kernel_data_interface(net_env, *target))


def _burst_loss_ping(dst: str, seconds: int = 12) -> str:
    """Sample timely replies with a fresh socket so delayed echoes count as lost."""
    return (
        f"end=$(($(date +%s)+{seconds})); sent=0; received=0; "
        'while [ "$(date +%s)" -lt "$end" ]; do '
        "sent=$((sent+1)); "
        f"if ping -n -c 1 -W 0.1 {shlex.quote(dst)} >/dev/null 2>&1; then "
        'received=$((received+1)); printf "icmp_seq=%s " "$sent"; fi; '
        "sleep 0.1; done; "
        'printf "\n%s packets transmitted, %s received\n" "$sent" "$received"'
    )


def _loss_runs(output: str) -> list[int]:
    """Lengths of runs of consecutive unanswered probes in ``_burst_loss_ping``."""
    sent = re.search(r"(\d+) packets transmitted", output)
    if sent is None:
        return []
    got = {int(seq) for seq in re.findall(r"icmp_seq=(\d+)", output)}
    if not got:
        return []
    runs, run = [], 0
    for seq in range(1, int(sent.group(1)) + 1):
        if seq in got:
            if run:
                runs.append(run)
            run = 0
        else:
            run += 1
    if run:
        runs.append(run)
    return runs


# Rerouting around a redundant link can shorten each outage to a few probes.
_ON_OFF_LOSS = Check(
    "probes are lost in at least two separate bursts while the probes between "
    "bursts get replies (on/off outages)",
    lambda out: len(_loss_runs(out)) >= 2,
)


def _receiver_bps(output: str) -> float | None:
    match = _RATE_RE.search(output)
    if match is None:
        return None
    return float(match.group(1)) * _RATE_SCALE[match.group(2)]


def _below_2mbps(rate: float | None) -> bool:
    """A measured rate (0 included) under 2 Mbit/s; no measurement is not."""
    return rate is not None and rate < 2e6


def _saturated_link(output: str) -> bool:
    """iperf3 receiver rate is low while concurrent pings see queueing delay."""
    bps = _receiver_bps(output)
    rtt = re.search(r"rtt [^=]+= [0-9.]+/([0-9.]+)/", output)
    return _below_2mbps(bps) and rtt is not None and float(rtt.group(1)) > 50


def _attached_hosts(net_env, node: str) -> list[str]:
    """End hosts whose one data link ends on ``node``."""
    hosts = []
    for _key, raw in iter_link_termination_points(net_env):
        ends = [parse_endpoint(str(item))[0] for item in raw]
        if len(ends) == 2 and node in ends:
            other = ends[1] if ends[0] == node else ends[0]
            if _single_homed(net_env, other):
                hosts.append(other)
    return sorted(hosts)


def _hosts_across(net_env, node: str, intf: str) -> tuple[str, str] | None:
    """End hosts whose traffic leaves ``node`` through ``intf``.

    Each side is the link end itself when it is an end host, else a host
    attached to it. A side with neither uses a host elsewhere in the
    environment, as for a spine.
    """
    peer = _link_peer(net_env, node, intf)
    if peer is None:
        return None

    def side(end: str, other: str) -> list[str]:
        if _single_homed(net_env, end):
            return [end]
        return [h for h in _attached_hosts(net_env, end) if h != other]

    near, far = side(node, peer[0]), side(peer[0], node)
    elsewhere = _remote_host(net_env, {node, peer[0], *near, *far})
    near = near or ([elsewhere] if elsewhere else [])
    far = far or ([elsewhere] if elsewhere else [])
    return (near[0], far[0]) if near and far and near[0] != far[0] else None


def _iperf_step(src: str, dst: str, where: str) -> OracleStep:
    """TCP throughput from ``src`` to ``dst`` must stay under 2 Mbit/s."""
    return OracleStep(
        f"Measure TCP throughput from {src} to {dst} {where}.",
        "iperf_test",
        {
            "client_host_name": src,
            "server_host_name": dst,
            "duration": 10,
            "client_args": "-f k",
        },
        Check(
            "the path delivers under 2 Mbit/s",
            lambda out: _below_2mbps(_receiver_bps(out)),
        ),
        evidence=True,
    )


def _link_row(ctx, row: dict, node: str, intf: str) -> dict[str, str] | None:
    """Move a loaded link target and its probe to the selected direction."""
    observers = ctx.net_env.benchmark_link_observers(node, intf)
    if observers is None:
        return None
    return {**row, "host_name": node, "intf_name": intf, **observers}


def _loaded_link_target(ctx, workload) -> dict[str, str] | None:
    """First point-to-point link egress the workload loads with bulk traffic."""
    for node, intf in sorted(workload.targets(BULK_TRANSIT)):
        if _link_peer(ctx.net_env, node, intf) is None:
            continue
        row = _link_row(ctx, {}, node, intf)
        if row is not None:
            return row
    return None


def capacity_bottleneck_oracle_playbook(
    net_env, lab_backend: str, params
) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for a link capacity bottleneck."""
    intf = resolve_default_intf(params.intf_name, net_env, params.host_name)
    host = params.host_name
    peer = _link_peer(net_env, host, intf)
    steps = [
        carrier_read(
            net_env,
            host,
            intf,
            up=True,
            purpose=f"Inspect {host}:{intf}, the attachment of the slow transfers.",
            evidence=False,
        )
    ]
    direction = f"leaving {host}:{intf}"
    ends = _probe_ends(net_env, host, intf)
    across = _hosts_across(net_env, host, intf)
    if lab_backend == "containerlab" and peer is not None and _role(net_env, peer[0]):
        # Node-to-node links are shaped on their host-side wire, outside
        # both nodes, so only throughput across the link shows the cap.
        if params.probe_dst_ip and params.peer_host:
            src = params.symptom_host or params.observer_device or host
            dst = params.peer_host
        elif across is not None:
            src, dst = across
        else:
            raise ValueError(
                f"link_capacity_bottleneck on {host}:{intf}: no host pair "
                "measures the shaped direction"
            )
        steps.append(_iperf_step(src, dst, "across the link"))
    elif lab_backend == "containerlab":
        # A link to the host namespace is shaped on its host-side veth,
        # which transmits toward the node.
        direction = f"arriving at {host}:{intf}"
        remote = _remote_host(net_env, {host})
        if remote is None or not _single_homed(net_env, host):
            raise ValueError(
                f"link_capacity_bottleneck on {host}:{intf}: no host pair "
                "measures the shaped direction"
            )
        steps.append(
            OracleStep(
                f"Measure TCP throughput from {remote} into {host}.",
                "iperf_test",
                {
                    "client_host_name": remote,
                    "server_host_name": host,
                    "duration": 10,
                    "client_args": "-f k",
                },
                Check(
                    "the transfer into the node runs under 2 Mbit/s",
                    lambda out: _below_2mbps(_receiver_bps(out)),
                ),
                evidence=True,
            )
        )
    elif ends is not None:
        src, (dst, dst_intf) = ends
        if {_role(net_env, src), _role(net_env, dst)} & {"router", "switch"}:
            if params.symptom_host and params.peer_host:
                src, dst = params.symptom_host, params.peer_host
            elif across is not None:
                src, dst = across
            else:
                raise ValueError(
                    f"link_capacity_bottleneck on {host}:{intf}: no end hosts "
                    "can measure throughput and queueing across the link"
                )
            dst_intf = kernel_data_interface(net_env, dst)
        steps += [
            addr_step(dst, dst_intf, "cap_peer"),
            shell(
                dst,
                "nohup timeout 40 iperf3 -s -1 -p 5299 >/dev/null 2>&1 & "
                "sleep 1; echo started",
                f"Start a one-off iperf3 server on {dst}.",
            ),
            toward(
                src,
                "cap_peer",
                "(sleep 3; ping -c 8 -i 0.5 -W 3 {ip} | tail -2) & "
                "iperf3 -c {ip} -p 5299 -t 10 -f k 2>&1 "
                "| grep -E 'sender|receiver|error'; wait",
                f"Push TCP from {src} across the link to {dst} while pinging {dst}.",
                Check(
                    "the link delivers under 2 Mbit/s while probes behind the "
                    "transfer see over 50 ms of queueing delay",
                    _saturated_link,
                ),
                evidence=True,
                timeout=45,
            ),
        ]
    elif params.probe_dst_ip and params.peer_host:
        src = params.symptom_host or params.observer_device or host
        steps.append(_iperf_step(src, params.peer_host, "across the link"))
    else:
        raise ValueError(
            f"link_capacity_bottleneck on {host}:{intf}: no addressed probe "
            "path crosses the link in the shaped direction"
        )
    return OraclePlaybook(
        finding=(
            f"The link capacity for traffic {direction} is provisioned far "
            "below the traffic it carries, so transfers in that direction "
            "are capped and queue behind it."
        ),
        steps=steps,
    )


def link_detach_oracle_playbook(net_env, params) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for a detached network attachment."""
    intf = resolve_default_intf(params.intf_name, net_env, params.host_name)
    host = params.host_name
    profile = native_router_profile(net_env, host)
    if profile or srl_cli(net_env, host):
        from nika.net_env.utils.iosxr.common import iosxr_interface
        from nika.net_env.utils.routeros.common import routeros_port
        from nika.net_env.utils.sonic.common import sonic_port
        from nika.service.containerlab.srl_api import srl_subif

        if profile == "iosxr":
            port, data_port = iosxr_interface(intf), r"GigabitEthernet[\d/]+"
        elif profile == "routeros":
            port, data_port = routeros_port(net_env, host, intf), r"ether\d+"
        elif profile == "sonic":
            port = sonic_port(intf) if intf.startswith("eth") else intf
            data_port = r"Ethernet\d+"
        else:
            port, data_port = srl_subif(intf).split(".")[0], r"ethernet-\d+/\d+"
        steps = [
            router_cli(
                net_env,
                host,
                f"Look for {port} in the device interface inventory.",
                Check(
                    f"the router lists data interfaces but omits {port}",
                    lambda text: (
                        bool(ports := set(re.findall(data_port, text)))
                        and port not in ports
                    ),
                ),
                frr="ip -br link",
                iosxr_command="show interfaces brief",
                routeros_command="/interface/ethernet/print terse",
                sonic_command="show interfaces status",
                srl_command="show interface brief",
                evidence=True,
            )
        ]
    else:
        steps = [
            shell(
                host,
                "ip -br link; ip -4 route",
                f"List interfaces and routes on {host}, an endpoint of the "
                "unreachable paths.",
            ),
            shell(
                host,
                f"ip link show dev {intf} 2>&1; ls /sys/class/net",
                f"Look up {host}:{intf} in the node's interface list.",
                all_of(
                    contains(r"does not exist", f"{intf} is unknown to {host}"),
                    lacks(rf"^{re.escape(intf)}$", f"{intf} is absent from sysfs"),
                ),
                evidence=True,
            ),
        ]
    peer = _link_peer(net_env, host, intf)
    if peer is not None and is_ip_node(net_env, peer[0]):
        steps.append(
            carrier_read(
                net_env,
                *peer,
                up=True,
                purpose=f"Check the far end {peer[0]}:{peer[1]} of the attachment.",
                evidence=False,
            )
        )
    return OraclePlaybook(
        finding=(
            f"{host}:{intf} no longer exists on {host}: the attachment is "
            "detached, so the node has no path over that link."
        ),
        steps=steps,
    )


def fabric_flap_paths(net_env, host: str, intf: str) -> tuple[str, list[str]] | None:
    """Sample ECMP from the rack attached to an unnumbered OVS uplink."""
    from nika.net_env.clos.design import ClosFabricModel

    model = getattr(net_env, "model", None)
    if not isinstance(model, ClosFabricModel) or host not in (
        getattr(net_env, "ovs_switches", None) or []
    ):
        return None
    port = next((p for p in model.ports[host] if p.name == intf), None)
    if not port or port.role not in ("leaf", "spine"):
        return None
    leaf = host if port.role == "spine" else port.peer
    rack = model.leaf_id(leaf)
    src = next(e for e in model.client_endpoints() if e.leaf_id == rack)
    # Bound concurrent pings on larger fabrics. Each destination samples a separate ECMP hash.
    return src.name, [e.ip for e in model.endpoints if e.leaf_id != rack][:12]


def fabric_echo_command(destinations: list[str], count: int) -> str:
    """One line per flow, keeping the 100 ms reply deadline across ECMP."""
    return (
        f"for dst in {shlex.join(destinations)}; do ("
        f'ping -n -c {count} -i 0.1 -W 1 "$dst" | '
        """awk -v dst="$dst" '
        /icmp_seq=.*ttl=.*time=/ {
            split($5, seq, "="); split($7, rtt, "=")
            if (rtt[2] != "" && rtt[2]+0 <= 100) got[seq[2]]=1
        }
        /packets transmitted/ {
            for(i=1;i<=$1;i++) pattern=pattern (got[i] ? "!" : ".")
            print dst, pattern
        }'
        ) & done; wait"""
    )


def fabric_echo_patterns(output: str) -> dict[str, str]:
    return dict(re.findall(r"^([0-9.]+) ([!.]+)$", output, re.M))


# A RouterOS VM can take most of the first second after carrier returns
# to forward packets again. Leave a measurable healthy interval each cycle.
_ROUTEROS_FLAP_UP_SEC = 3


def routeros_flap_peer(net_env, host: str, intf: str) -> tuple[str, str] | None:
    """Return the other endpoint of a link between two RouterOS VMs."""
    if native_router_profile(net_env, host) != "routeros":
        return None
    peer = _link_peer(net_env, host, intf)
    if peer and native_router_profile(net_env, peer[0]) == "routeros":
        return peer
    return None


def interface_master(runtime, host: str, intf: str) -> str:
    """Return the bridge or VRF that holds *intf*, or ``''`` when none."""
    q = shlex.quote(intf)
    out = runtime.exec(
        host,
        f"if [ ! -d /sys/class/net/{q} ]; then echo MISSING; "
        f"elif m=$(readlink /sys/class/net/{q}/master 2>/dev/null); then "
        f'echo "MASTER:${{m##*/}}"; else echo NONE; fi',
    ).strip()
    if out == "NONE":
        return ""
    if out.startswith("MASTER:") and out[len("MASTER:") :]:
        return out[len("MASTER:") :]
    raise RuntimeError(f"Cannot determine master device for {host}:{intf}: {out!r}")


def interface_admin_up(runtime, host: str, intf: str) -> bool:
    """Return whether *intf* has the Linux administrative UP flag (IFF_UP)."""
    q = shlex.quote(intf)
    raw = runtime.exec(
        host, f"cat /sys/class/net/{q}/flags 2>/dev/null || true"
    ).strip()
    try:
        return bool(int(raw, 0) & 0x1)
    except ValueError:
        return False


def rollback_detached_holder(
    *,
    runtime,
    move_netns,
    node,
    holder,
    host: str,
    intf: str,
    moved: bool,
    exc: BaseException,
) -> str | None:
    """Restore *intf* from *holder* after a failed detach; keep *holder* if unsure."""
    keep_holder = False
    if moved:
        try:
            present = runtime.interface_exists(host, intf)
        except Exception as check_err:  # noqa: BLE001 - preserve original error
            exc.add_note(f"Cannot check whether {host}:{intf} moved back: {check_err}")
            present = False
            keep_holder = True
        if not present and not keep_holder:
            try:
                move_netns(node, f"container:{holder.id}", intf, node)
                present = runtime.interface_exists(host, intf)
            except Exception as rollback_err:  # noqa: BLE001 - preserve original error
                exc.add_note(
                    f"Cannot move {host}:{intf} back from holder {holder.id}: "
                    f"{rollback_err}"
                )
                present = False
        if not present:
            keep_holder = True
    if keep_holder:
        return holder.id
    try:
        holder.remove(force=True, v=True)
    except Exception as cleanup:  # noqa: BLE001 - preserve original error
        exc.add_note(f"Cannot remove link holder {holder.id}: {cleanup}")
    return None
