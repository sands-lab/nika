"""Traffic-control commands for link faults applied outside lab nodes."""

from __future__ import annotations

import re
from collections.abc import Iterable


def corrupt_commands(dev: str, percentage: int) -> list[str]:
    """Corrupt IP frames leaving ``dev`` and drop other frames at the same rate.

    A real link's FCS discards every damaged frame. netem has no FCS: it
    delivers the damaged frame, and only IP-family receivers catch it with
    their own checksums. ARP has none, so a delivered bit flip in an ARP reply
    would poison the peer's neighbor cache and cut the link for a
    reachable-time. Non-IP frames are therefore lost instead of corrupted.
    """
    return [
        f"tc qdisc replace dev {dev} root handle 1: prio bands 2 "
        f"priomap {' '.join(['0'] * 16)}",
        f"tc qdisc replace dev {dev} parent 1:1 handle 10: netem loss {percentage}%",
        f"tc qdisc replace dev {dev} parent 1:2 handle 20: netem corrupt {percentage}%",
        *(
            f"tc filter replace dev {dev} parent 1: protocol {proto} "
            f"prio {prio} u32 match u32 0 0 flowid 1:2"
            for prio, proto in ((1, "ip"), (2, "ipv6"))
        ),
    ]


def host_veth_for(ip_link_output: str, iflink: str, ifindex: str) -> str | None:
    """Return the host veth at ``iflink`` whose peer is ifindex ``ifindex``.

    ``ip_link_output`` is ``ip -o link show`` from the host namespace, with
    rows like ``41: veth1a2b@if40: <...> ... link-netnsid 3`` or ``... link-netns
    clab-lab-node``.
    """
    pattern = re.compile(rf"^{re.escape(iflink)}: ([^:@\s]+)@if(\d+):")
    for row in ip_link_output.splitlines():
        match = pattern.match(row)
        # ``link-netnsid N``, or ``link-netns <name>`` for a namespace that has
        # a name (Containerlab names each node's).
        if match and match.group(2) == ifindex and " link-netns" in row:
            return match.group(1)
    return None


def redirect_filter(src: str, dst: str, *, action: str) -> str:
    """tc command body for one direction of a host-side wire."""
    return f"filter {action} dev {src} ingress prio 1 matchall action mirred egress redirect dev {dst}"


def redirect_batch(directions: Iterable[tuple[str, str]], *, action: str) -> str:
    """Build one tc batch, leaving the egress hook available for link faults."""
    lines = []
    for src, dst in directions:
        if not all(re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", dev) for dev in (src, dst)):
            raise ValueError("Invalid host wire interface")
        lines.append(f"qdisc {action} dev {src} clsact")
        lines.append(redirect_filter(src, dst, action=action))
    return "\n".join(lines) + "\n"
