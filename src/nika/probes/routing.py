"""Pure protocol-state readers and parsers (FRR and SR Linux)."""

from __future__ import annotations

import ipaddress
import json
import re
from ipaddress import IPv4Address
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import nika.service.lab  # noqa: F401 - register LabRuntime lab_api
from nika.probes.exec import exec_or_empty

if TYPE_CHECKING:
    from nika.runtime.base import LabRuntime

# OSPF dead (40 s) and IS-IS hold (30 s) intervals, plus SPF and polling slack.
IGP_WAIT_SEC = 90.0
# Added to the negotiated BGP hold time: a dropped session can stay Established
# on the far side until its hold timer expires.
BGP_SLACK_SEC = 30.0
POLL_SEC = 3.0

_QUERY_ERROR = re.compile(
    r"^\[TIMEOUT\]|syntax error|bad command|invalid input|unknown command|"
    r"command not found|cannot find device|no such device|operation not permitted",
    re.I | re.M,
)


def load_json(raw: str) -> Any:
    text = raw.strip()
    if not text.startswith("{"):
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def normalize_prefix(token: str) -> str | None:
    try:
        return str(ipaddress.ip_network(token, strict=False))
    except ValueError:
        return None


def route_query(
    runtime: LabRuntime, router: str, command: str, timeout: float = 15.0
) -> str | None:
    """Command output, or ``None`` when the command failed, timed out, or was rejected.

    Unlike ``exec_or_empty``, an empty answer stays an empty route table.
    """
    try:
        out = runtime.exec(
            router,
            f"( {command} ) || printf '\n[ROUTE_QUERY_FAILED]\n'",
            timeout=timeout,
        )
    except Exception:  # noqa: BLE001 - a failed read is not an empty table
        return None
    return None if "[ROUTE_QUERY_FAILED]" in out or _QUERY_ERROR.search(out) else out


def host_addresses(runtime: LabRuntime, node: str) -> set[str]:
    """IPv4 addresses on ``node`` (kernel, or the SR Linux default namespace)."""
    out = exec_or_empty(
        runtime,
        node,
        "ip -4 -o addr show 2>/dev/null; "
        "ip netns exec srbase-default ip -4 -o addr show 2>/dev/null; true",
        timeout=15,
    )
    return {
        addr
        for addr in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)/", out)
        if not addr.startswith("127.")
    }


def vtysh_exec(runtime: LabRuntime, router: str, command: str) -> str:
    """Run vtysh on a lab node, or in the ``frr`` container of a ``pod:`` speaker."""
    if not router.startswith("pod:"):
        return exec_or_empty(
            runtime, router, f"vtysh -c '{command}' 2>/dev/null", timeout=30
        )
    control, namespace, pod = router[len("pod:") :].split("/", 2)
    try:
        result = runtime.lab_api.kubectl(
            control,
            f"exec -n {namespace} {pod} -c frr -- vtysh -c '{command}'",
            check=False,
        )
    except Exception:  # noqa: BLE001 - an unreachable speaker is an unreadable observer
        return ""
    return result.stdout


def frr_bgp_established_peers(summary: str) -> set[str]:
    """Read established peer identities from FRR summary JSON or plain text.

    FRR columns: Neighbor V AS MsgRcvd MsgSent TblVer InQ OutQ Up/Down
    State/PfxRcd PfxSnt [Desc]. Established peers show a numeric PfxRcd;
    other sessions show their FSM state (Idle, Active, Connect, ...).
    Numbered and unnumbered (interface or hostname) neighbors both count.
    """
    if summary.lstrip().startswith("{"):
        try:
            families = json.loads(summary)
        except ValueError:
            return set()
        if not isinstance(families, dict):
            return set()
        return {
            peer
            for family in families.values()
            if isinstance(family, dict) and isinstance(family.get("peers"), dict)
            for peer, row in family["peers"].items()
            if isinstance(row, dict) and row.get("state") == "Established"
        }
    peers: set[str] = set()
    for line in summary.splitlines():
        fields = line.split()
        if len(fields) < 10 or fields[1] not in {"4", "6"}:
            continue
        if not fields[2].isdigit():
            continue
        state = fields[9]
        if state.isdigit() or state == "Established":
            peers.add(fields[0])
    return peers


def srl_bgp_established_peers(output: str) -> set[str]:
    """Parse SR Linux ``show network-instance ... bgp neighbor`` for Established peers.

    Only table rows count: the trailing summary ("0 configured sessions are
    established") also contains the word.
    """
    peers: set[str] = set()
    for line in output.splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) > 6 and cells[6] == "established":
            peers.add(cells[2])
    return peers


def frr_ospf_full_router_ids(output: str) -> set[str]:
    """Parse FRR ``show ip ospf neighbor`` for router IDs in Full state."""
    peers: set[str] = set()
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 3 and any(field.startswith("Full") for field in fields):
            try:
                peers.add(str(IPv4Address(fields[0])))
            except ValueError:
                continue
    return peers


def bgp_neighbors(runtime: LabRuntime, router: str) -> dict[str, dict] | None:
    """Per-peer BGP state on ``router`` (FRR or SR Linux); ``None`` when unreadable."""
    data = load_json(vtysh_exec(runtime, router, "show bgp vrf all neighbors json"))
    if isinstance(data, dict):
        peers: dict[str, dict] = {}
        for vrf in data.values():
            if not isinstance(vrf, dict):
                continue
            for key, peer in vrf.items():
                if isinstance(peer, dict) and "bgpState" in peer:
                    peers[key] = {
                        "state": str(peer["bgpState"]),
                        "hostname": peer.get("hostname"),
                        "hold_ms": peer.get("bgpTimerHoldTimeMsecs"),
                        "notification": peer.get("lastNotificationReason"),
                        "reset": peer.get("lastResetDueTo"),
                        "connect_retry": peer.get("connectRetryTimer"),
                    }
        return peers
    if router.startswith("pod:"):
        return None
    out = exec_or_empty(
        runtime,
        router,
        'sr_cli "show network-instance default protocols bgp neighbor" 2>/dev/null',
        timeout=30,
    )
    if not re.search(r"\d+ configured sessions", out, re.IGNORECASE):
        return None
    peers = {}
    for line in out.splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) > 6 and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", cells[2]):
            peers[cells[2]] = {"state": cells[6], "notification": None}
    # SR Linux keeps the last NOTIFICATION per neighbor in its state tree.
    state = exec_or_empty(
        runtime,
        router,
        'sr_cli "info flat from state network-instance default protocols bgp '
        'neighbor *" 2>/dev/null | grep -i notification',
        timeout=30,
    )
    for line in state.splitlines():
        match = re.search(r"neighbor (\d+\.\d+\.\d+\.\d+) (.*notification.*)$", line)
        if match and match.group(1) in peers:
            text = " ".join(
                filter(None, [peers[match.group(1)]["notification"], match.group(2)])
            )
            peers[match.group(1)]["notification"] = text
    return peers


@runtime_checkable
class _SrlOspfReader(Protocol):
    def srl_ospf_neighbors(self, device_name: str, /) -> list[dict]: ...


def ospf_neighbors(
    runtime: LabRuntime, router: str, *, profile: str | None = None
) -> list[dict] | None:
    if profile == "nokia_srlinux":
        api = runtime.lab_api
        if not isinstance(api, _SrlOspfReader):
            raise AttributeError("lab_api has no srl_ospf_neighbors")
        return api.srl_ospf_neighbors(router)
    data = load_json(
        exec_or_empty(
            runtime, router, "vtysh -c 'show ip ospf neighbor json' 2>/dev/null"
        )
    )
    if not isinstance(data, dict) or not isinstance(data.get("neighbors"), dict):
        return None
    rows: list[dict] = []
    for router_id, entries in data["neighbors"].items():
        for entry in entries if isinstance(entries, list) else [entries]:
            if isinstance(entry, dict):
                rows.append(
                    {
                        "router_id": router_id,
                        "address": entry.get("ifaceAddress"),
                        "state": str(entry.get("nbrState") or ""),
                        "iface": str(entry.get("ifaceName") or "").split(":")[0],
                    }
                )
    return rows


@runtime_checkable
class _SrlIsisReader(Protocol):
    def srl_isis_neighbors(self, device_name: str, /) -> list[dict]: ...


def frr_isis_neighbors(
    runtime: LabRuntime, router: str, *, profile: str | None = None
) -> list[dict] | None:
    """IS-IS neighbor rows on an FRR or SR Linux router; ``None`` when unreadable."""
    if profile == "nokia_srlinux":
        api = runtime.lab_api
        if not isinstance(api, _SrlIsisReader):
            raise AttributeError("lab_api has no srl_isis_neighbors")
        return api.srl_isis_neighbors(router)
    out = exec_or_empty(runtime, router, "vtysh -c 'show isis neighbor' 2>/dev/null")
    if "System Id" not in out:
        return None
    rows: list[dict] = []
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[2].isdigit():
            rows.append({"system": fields[0], "intf": fields[1], "state": fields[3]})
    return rows
