"""Host addressing symptom probes (test-path only).

The baseline chooses the probe endpoints on the healthy lab and keeps them on
the failure, so the sham, symptom, and later reads measure the same path. A
misconfigured host is observed from a peer, never from the host itself.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

from nika.failures.support.addressing import (
    ECHO_COUNT as _ECHO_COUNT,
)
from nika.failures.support.addressing import (
    address_baseline,
    address_unreachable,
    echo_loss,
    eth0_ip,
    healthy_loss,
    healthy_read,
    lab_addresses,
    reachable,
)
from nika.failures.support.routing_state import HOST_PREFIXES as _HOST_PREFIXES
from nika.probes.exec import exec_or_empty
from nika.probes.results import build_verify_result
from nika.runtime.base import LabRuntime
from nika.runtime.spec import NodeRole

_ARP_COUNT = 4
_FLAP_ECHOES = 50
# While the bridge points the shared MAC at one port, echoes to both holders
# reach that host and only its own are answered: about half of the pair's
# echoes are lost. A healthy LAN loses none.
_MIN_PAIR_LOSS_PERCENT = 25.0


def assigned_address_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    return address_baseline(
        failure, params.host_name, getattr(params, "intf_name", "eth0")
    )


def assigned_address_unreachable(
    failure: Any, params: Any
) -> tuple[bool, dict[str, Any]]:
    """Peers can no longer reach the host at the address it should hold."""
    return address_unreachable(failure, "assigned_address")


def _mac_conflict_ends(failure: Any, params: Any) -> dict[str, Any]:
    """Both holders of the MAC, a third host on their segment, and a control.

    The observer and the control are other nodes on the owner's subnet (end
    hosts first), so the echoes cross the same learning bridge as the pair.
    """
    runtime = failure.runtime
    claimant, owner = params.host_name, params.host_name_2
    cidr = runtime.get_host_ip(owner, "eth0", with_prefix=True) or ""
    if not cidr:
        return {}
    network = ipaddress.ip_interface(cidr).network
    claimant_ip = eth0_ip(runtime, claimant)
    if not claimant_ip or ipaddress.ip_address(claimant_ip) not in network:
        return {"error": "pair_not_on_one_segment", "network": str(network)}
    roles = failure.net_env.machine_identities
    members = sorted(
        (
            getattr(roles.get(node), "role", None)
            not in {NodeRole.HOST, NodeRole.SERVICE},
            node,
            str(ipaddress.ip_interface(address).ip),
        )
        for node, rows in lab_addresses(runtime).items()
        if node not in {claimant, owner}
        for _intf, address in rows
        if ipaddress.ip_interface(address).ip in network
    )
    if len(members) < 2:
        return {"error": "no_third_node_on_the_segment", "network": str(network)}
    (_r, observer, _ip), (_c, control, control_ip) = members[:2]
    return {
        "observer": observer,
        "owner": owner,
        "owner_ip": cidr.split("/")[0],
        "claimant": claimant,
        "claimant_ip": claimant_ip,
        "control": control,
        "control_ip": control_ip,
    }


def _mac_conflict_reading(failure: Any, ends: dict[str, Any]) -> dict[str, Any]:
    """Concurrent echoes from the observer to the owner, the claimant and the control.

    The observer first drops its neighbour entries for the three addresses and
    resolves them again, as a fresh client would, so the reading measures the
    shared MAC rather than a stale ARP entry for the claimant's old MAC.
    """
    targets = {role: ends[f"{role}_ip"] for role in ("owner", "claimant", "control")}
    flush = "; ".join(f"ip neigh flush to {ip}" for ip in targets.values())
    pings = " ".join(
        f"(echo {ip} $(ping -c {_FLAP_ECHOES} -i 0.2 -W 1 -q {ip}"
        " | grep -oE '[0-9]+ (packets )?received')) &"
        for ip in targets.values()
    )
    output = exec_or_empty(
        failure.runtime,
        ends["observer"],
        f"{flush}; {pings} wait",
        timeout=_FLAP_ECHOES * 0.2 + 20,
    )
    received = dict(re.findall(r"^(\S+) (\d+) (?:packets )?received", output, re.M))
    return {
        f"{role}_loss_percent": (
            100.0 * (1 - int(received[ip]) / _FLAP_ECHOES) if ip in received else None
        )
        for role, ip in targets.items()
    }


def _holder_macs(failure: Any, ends: dict[str, Any]) -> dict[str, str | None]:
    """The MAC each holder's address resolves to from the observer.

    ARP requests are broadcast, so both holders receive and answer them
    whichever port the bridge has learned for their MAC.
    """
    macs = {}
    for role in ("owner", "claimant"):
        ip = ends[f"{role}_ip"]
        output = exec_or_empty(
            failure.runtime,
            ends["observer"],
            f"ip neigh flush to {ip}; ping -c 1 -W 1 -q {ip} >/dev/null; "
            f"ip neigh show to {ip}",
        )
        match = re.search(r"\blladdr (\S+)", output)
        macs[f"{role}_mac"] = match.group(1).lower() if match else None
    return macs


def mac_conflict_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """On the healthy segment the observer reaches the pair and the control."""
    ends = _mac_conflict_ends(failure, params)
    failure._audit_mac_ends = ends
    if not ends or "error" in ends:
        return False, ends or {"error": "owner_has_no_address"}
    reading, _reads = healthy_read(
        lambda: _mac_conflict_reading(failure, ends),
        lambda read: max((1e9 if v is None else v) for v in read.values()),
    )
    macs = _holder_macs(failure, ends)
    ok = all(loss == 0.0 for loss in reading.values())
    return ok, {**ends, "echoes": _FLAP_ECHOES, **reading, **macs}


def mac_conflict(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Both addresses resolve to one MAC and traffic to the pair is lost.

    The bridge learns the shared MAC on whichever port sent last, so frames
    for one host are delivered to the other. Which host loses traffic, and
    whether the bridge moves during a reading, depends on when each host last
    sent, so the reading requires the pair's loss and the shared ARP answer
    rather than loss at each host. A wrong or stale MAC, or a host that is
    down, does not answer ARP for both addresses with one MAC.
    """
    ends = getattr(failure, "_audit_mac_ends", None) or {}
    if not ends or "error" in ends:
        return False, {"error": "no_baseline_observer"}
    reading = _mac_conflict_reading(failure, ends)
    macs = _holder_macs(failure, ends)
    shared_mac = (
        macs["owner_mac"] is not None and macs["owner_mac"] == macs["claimant_mac"]
    )
    control_ok = reading["control_loss_percent"] == 0.0
    holders = [reading[f"{role}_loss_percent"] for role in ("owner", "claimant")]
    measured = None not in holders
    pair_loss = sum(holders) / 2 if measured else None
    verified = (
        control_ok
        and pair_loss is not None
        and pair_loss >= _MIN_PAIR_LOSS_PERCENT
        and shared_mac
    )
    return verified, build_verify_result(
        failure,
        verified,
        {
            **ends,
            "echoes": _FLAP_ECHOES,
            **reading,
            **macs,
            "shared_mac": shared_mac,
            "pair_loss_percent": pair_loss,
            "min_pair_loss_percent": _MIN_PAIR_LOSS_PERCENT,
            "control_ok": control_ok,
        },
    )


def _netmask_ends(failure: Any, params: Any) -> dict[str, Any]:
    """A host inside the widened prefix but outside the real subnet, and a sibling.

    With the wider mask, the misconfigured host treats that remote host as
    on-link, so its replies go to an address that never answers ARP. A
    sibling inside the real subnet stays on-link either way and is the control.
    """
    runtime = failure.runtime
    host = params.host_name
    real = ipaddress.ip_interface(
        runtime.get_host_ip(host, "eth0", with_prefix=True) or "0.0.0.0/32"
    )
    wide = ipaddress.ip_interface(f"{real.ip}/{params.netmask_prefix}").network
    remote: list[str] = []
    sibling: list[str] = []
    for node, rows in lab_addresses(runtime).items():
        ips = [ipaddress.ip_interface(address).ip for _intf, address in rows]
        if node == host:
            continue
        if any(ip in real.network for ip in ips):
            sibling.append(node)
        elif any(ip in wide for ip in ips):
            # Nodes with an address in the real subnet (the gateway) stay on-link.
            remote.append(node)

    def end_hosts_first(nodes: list[str]) -> list[str]:
        roles = failure.net_env.machine_identities
        return sorted(
            nodes,
            key=lambda node: (
                getattr(roles.get(node), "role", None)
                not in {NodeRole.HOST, NodeRole.SERVICE}
            ),
        )

    target_ip = str(real.ip)
    observer = next(
        (n for n in end_hosts_first(remote) if reachable(runtime, n, target_ip)),
        None,
    )
    control = next(
        (n for n in end_hosts_first(sibling) if reachable(runtime, n, target_ip)),
        None,
    )
    return {
        "target_host": host,
        "target_ip": target_ip,
        "real_network": str(real.network),
        "wide_network": str(wide),
        "observer": observer,
        "control_observer": control,
    }


def netmask_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    ends = _netmask_ends(failure, params)
    failure._audit_netmask_ends = ends
    if not ends["observer"]:
        return False, {**ends, "error": "no_host_in_the_widened_prefix"}
    if not ends["control_observer"]:
        return False, {**ends, "error": "no_sibling_in_the_real_subnet"}
    runtime = failure.runtime
    target_loss = healthy_loss(runtime, ends["observer"], ends["target_ip"])
    control_loss = healthy_loss(runtime, ends["control_observer"], ends["target_ip"])
    ok = target_loss == 0.0 and control_loss == 0.0
    return ok, {
        **ends,
        "target_loss_percent": target_loss,
        "control_loss_percent": control_loss,
    }


def netmask_offsubnet_unreachable(
    failure: Any, params: Any
) -> tuple[bool, dict[str, Any]]:
    """A remote host inside the wrong prefix loses the host; a sibling does not."""
    ends = getattr(failure, "_audit_netmask_ends", None) or {}
    if not ends.get("observer") or not ends.get("control_observer"):
        return False, {"error": "no_baseline_observer"}
    runtime = failure.runtime
    target_loss = echo_loss(runtime, ends["observer"], ends["target_ip"])
    control_loss = echo_loss(runtime, ends["control_observer"], ends["target_ip"])
    control_ok = control_loss == 0.0
    verified = target_loss == 100.0 and control_ok
    return verified, build_verify_result(
        failure,
        verified,
        {
            **ends,
            "echoes": _ECHO_COUNT,
            "target_loss_percent": target_loss,
            "control_loss_percent": control_loss,
            "control_ok": control_ok,
        },
    )


def _arp_responders(
    runtime: LabRuntime, observer: str, intf: str, ip: str
) -> tuple[list[str], str]:
    """MAC addresses that answer broadcast ARP requests for ``ip``.

    Images ship iputils or BusyBox arping, which need ``-b`` to keep
    broadcasting after the first reply, or Habets arping, which always
    broadcasts and needs ``-0`` for a 0.0.0.0 sender. Habets also prints
    replies differently.
    """
    # Habets reads -w as the gap between requests in microseconds, not a deadline.
    target = f"-c {_ARP_COUNT} -I {intf} {ip}"
    output = exec_or_empty(
        runtime,
        observer,
        f"if arping --help 2>&1 | grep -qi habets; then arping -0 {target}; "
        f"else arping -b -w {_ARP_COUNT + 2} {target}; fi",
        timeout=_ARP_COUNT + 10,
    )
    macs = re.findall(r"reply from \S+ \[([0-9A-Fa-f:]{17})\]", output)
    macs += re.findall(r"bytes from ([0-9A-Fa-f:]{17}) \(", output)
    return sorted({mac.lower() for mac in macs}), output[-600:]


def _arp_ends(failure: Any, params: Any) -> dict[str, Any]:
    """A third node on the segment of the copied address, and a control address.

    The control is another address with one ARP responder on the segment,
    or a reachable remote endpoint when the segment has only three hosts.
    """
    runtime = failure.runtime
    cidr = runtime.get_host_ip(params.host_name, "eth0", with_prefix=True) or ""
    if not cidr:
        return {}
    network = ipaddress.ip_interface(cidr).network
    pair = {params.host_name, params.host_name_2}
    addresses = lab_addresses(runtime)
    members = [
        (node, intf, str(ipaddress.ip_interface(address).ip))
        for node, rows in addresses.items()
        if node not in pair
        for intf, address in rows
        if ipaddress.ip_interface(address).ip in network
    ]
    observer, intf, _ip = members[0] if members else ("", "", "")
    control = next((ip for node, _i, ip in members if node != observer), None)
    control_probe = "arp"
    if not control and observer:
        control = next(
            (
                str(ipaddress.ip_interface(address).ip)
                for node, rows in addresses.items()
                if node not in pair | {observer} and node.startswith(_HOST_PREFIXES)
                for _intf, address in rows
                if ipaddress.ip_interface(address).ip not in network
                and reachable(
                    runtime, observer, str(ipaddress.ip_interface(address).ip)
                )
            ),
            None,
        )
        control_probe = "icmp"
    if not control:
        return {}
    return {
        "observer": observer,
        "observer_intf": intf,
        "address": cidr.split("/")[0],
        "control_address": control,
        "control_probe": control_probe,
        "owner_mac": runtime.get_host_mac_address(params.host_name, "eth0").lower(),
        "claimant_mac": runtime.get_host_mac_address(
            params.host_name_2, "eth0"
        ).lower(),
    }


def _arp_reading(failure: Any, ends: dict[str, Any]) -> dict[str, Any]:
    runtime = failure.runtime
    macs, raw = _arp_responders(
        runtime, ends["observer"], ends["observer_intf"], ends["address"]
    )
    reading = {"arp_responders": macs, "raw": raw}
    if ends.get("control_probe") == "icmp":
        loss = echo_loss(runtime, ends["observer"], ends["control_address"])
        return {**reading, "control_loss_percent": loss, "control_ok": loss == 0.0}
    control, _raw = _arp_responders(
        runtime, ends["observer"], ends["observer_intf"], ends["control_address"]
    )
    return {**reading, "control_responders": control, "control_ok": len(control) == 1}


def ip_conflict_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Only the owner answers ARP for its address on the healthy segment."""
    ends = _arp_ends(failure, params)
    failure._audit_arp_ends = ends
    if not ends:
        return False, {"error": "no_third_node_on_the_segment"}
    reading = _arp_reading(failure, ends)
    ok = reading["arp_responders"] == [ends["owner_mac"]]
    return ok and reading["control_ok"], {**ends, **reading}


def ip_conflict(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Two hosts answer ARP for the same address, as a third node sees it."""
    ends = getattr(failure, "_audit_arp_ends", None) or {}
    if not ends:
        return False, {"error": "no_baseline_observer"}
    reading = _arp_reading(failure, ends)
    control_ok = reading["control_ok"]
    verified = (
        ends["owner_mac"] in reading["arp_responders"]
        and ends["claimant_mac"] in reading["arp_responders"]
        and control_ok
    )
    return verified, build_verify_result(
        failure, verified, {**ends, **reading, "control_ok": control_ok}
    )
