"""IOS XR (XRd Control Plane) platform constants, interface mappers, and BGP parsers."""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network

# Cisco licensing blocks redistributing / auto-building this image like nika/*.
IMAGE = "ios-xr/xrd-control-plane:26.2.1"

CONFIG_FILE_PATH = "disk0:/startup-config.cfg"
XR_ZTP_DISABLE_ENV = "XR_ZTP_ENABLE=0"
XR_ENTRYPOINT = shlex.join(
    [
        "/bin/sh",
        "-c",
        "mount -o remount,size=256m /dev && exec /usr/local/sbin/init",
    ]
)

CLI_COMMAND = "/pkg/bin/xr_cli '{command}'"

# Memory one XRd router needs; Firecracker sizes IOS XR lab VMs from it.
ROUTER_MEMORY_MIB = 3072
# CPU one XRd router needs, millicores; Kathara gives each router 1.0 CPU.
ROUTER_CPU_MILLIS = 1000
XRD_MEMORY = f"{ROUTER_MEMORY_MIB // 1024}g"

_NETWORK_LINE = re.compile(r"^\s*network\s+(\S+)", re.MULTILINE)
_BANNER_OR_EMPTY = re.compile(
    r"^(Building configuration|!! |% |---+ show |---+$)", re.IGNORECASE
)


@dataclass(frozen=True)
class BgpPeerSummary:
    """Parsed BGP peer state row from vendor CLI summaries."""

    remote_asn: int | None
    established: bool
    local_asn: int | None = None
    local_address: str | None = None
    rr_client: bool | None = None


def iosxr_interface(name: str) -> str:
    """Map a Kathara Linux interface to its XRd control-plane interface."""
    if name == "lo":
        return "Loopback0"
    if match := re.fullmatch(r"eth(0|[1-9][0-9]*)", name):
        return f"GigabitEthernet0/0/0/{match[1]}"
    raise ValueError(f"Unsupported IOS XR interface: {name!r}")


def container_interface(name: str) -> str | None:
    """Invert :func:`iosxr_interface` for data ports; other names give ``None``."""
    if match := re.fullmatch(r"(?:GigabitEthernet|Gi)0/0/0/(0|[1-9][0-9]*)", name):
        return f"eth{match[1]}"
    return None


def iosxr_capture_interface(
    _net_env: object, _device: str, interface: str
) -> str | None:
    """Map IOS XR interface names to Linux data port names for packet capture."""
    return container_interface(interface)


def build_xr_file_command(config: str, action: str) -> str:
    """Run a ZTP configuration ``action`` over a temporary file holding ``config``."""
    script = (
        "source /pkg/bin/ztp_helper.sh; "
        "xr_config_file=$(mktemp); trap 'rm -f \"$xr_config_file\"' EXIT; "
        f'printf %s {shlex.quote(config)} > "$xr_config_file"; ' + action
    )
    return shlex.join(["/bin/bash", "-c", script])


def build_xr_config_command(commands: Iterable[str]) -> str:
    """Apply native configuration atomically through Cisco's ZTP helper."""
    config = (
        "\n".join(
            line
            for line in commands
            if line not in {"configure", "configure terminal", "commit", "end"}
        )
        + "\nend\n"
    )
    return build_xr_file_command(config, 'xrapply "$xr_config_file" atomic')


def bgp_networks(conf: str) -> list[str]:
    return [m.group(1) for m in _NETWORK_LINE.finditer(conf)]


def rewrite_router_bgp_asn(conf: str, old_asn: int, new_asn: int) -> list[str]:
    """Return BGP config lines with ``router bgp`` ASN replaced."""
    lines: list[str] = []
    replaced = False
    for raw in conf.splitlines():
        stripped = raw.strip()
        if not stripped or _BANNER_OR_EMPTY.match(stripped):
            continue
        if stripped.startswith("%"):
            continue
        if re.match(rf"^router bgp\s+{old_asn}\b", stripped):
            lines.append(f"router bgp {new_asn}")
            replaced = True
            continue
        if stripped == "end":
            continue
        lines.append(raw.rstrip())
    if not replaced:
        lines = [f"router bgp {new_asn}"]
    return lines


def _check_output(output: str) -> None:
    if not output.strip() or re.search(
        r"\[TIMEOUT\]|syntax error|unknown command|invalid command|invalid input|bad command|failure:|expected end of command",
        output,
        re.I,
    ):
        raise ValueError("Native CLI returned missing or invalid output")


def parse_iosxr_bgp_summary(
    output: str,
) -> tuple[int | None, dict[str, BgpPeerSummary]]:
    if not output.strip() or re.search(
        r"syntax error|unknown command|invalid command|invalid input|bad command",
        output,
        re.I,
    ):
        raise ValueError("IOS XR returned invalid BGP summary output")
    local_match = re.search(r"local AS number\s+(\d+)", output, re.IGNORECASE)
    if local_match is None:
        raise ValueError("IOS XR BGP summary omitted the local AS number")
    header = next(
        (
            line.split()
            for line in output.splitlines()
            if line.split() and line.split()[0].lower() == "neighbor"
        ),
        None,
    )
    as_columns = [i for i, field in enumerate(header or ()) if field.lower() == "as"]
    if not as_columns:
        raise ValueError("IOS XR returned no recognizable BGP summary header")
    local_asn = int(local_match.group(1))
    remote_as_index = as_columns[0]
    peers: dict[str, BgpPeerSummary] = {}
    for line in output.splitlines():
        fields = line.split()
        if not fields or not re.match(r"\d+\.\d+\.\d+\.\d+$", fields[0]):
            continue
        if len(fields) <= remote_as_index or not re.fullmatch(
            r"\d+", fields[remote_as_index]
        ):
            raise ValueError(f"Malformed IOS XR BGP neighbor row: {line.strip()}")
        address, remote_asn = fields[0], int(fields[remote_as_index])
        state = fields[-1]
        if state.startswith("(") and len(fields) > remote_as_index + 2:
            state = fields[-2]
        established = bool(re.fullmatch(r"\d+!?", state)) or (
            state.lower() == "established"
        )
        if (
            state.lower()
            not in {"idle", "active", "connect", "opensent", "openconfirm"}
            and not established
        ):
            raise ValueError(f"Unknown IOS XR BGP neighbor state: {state}")
        peers[address] = BgpPeerSummary(remote_asn, established, local_asn)
    return local_asn, peers


def iosxr_bgp_established_peers(output: str) -> set[str]:
    """Established neighbors from ``show bgp summary``; none if unparseable."""
    try:
        _, peers = parse_iosxr_bgp_summary(output)
    except ValueError:
        return set()
    return {address for address, peer in peers.items() if peer.established}


def iosxr_bgp_table_prefixes(output: str) -> list[str]:
    """Read exact prefixes from IOS XR's IPv4 unicast BGP summary table."""
    _check_output(output)
    count = re.search(r"Processed (\d+) prefixes, (\d+) paths", output)
    if count is None or "Network" not in output or "Next Hop" not in output:
        raise ValueError("Unrecognized IOS XR BGP table output")
    prefixes = sorted(
        {
            str(IPv4Network(prefix))
            for prefix in re.findall(r"(?m)^[^\n]*?(\d+\.\d+\.\d+\.\d+/\d+)\s", output)
        }
    )
    if len(prefixes) != int(count[1]):
        raise ValueError("IOS XR BGP table prefix count is incomplete")
    return prefixes


def iosxr_bgp_prefix_paths(output: str, prefix: str) -> list[dict]:
    """Read every path, including unselected paths, from an exact IOS XR BGP query."""
    _check_output(output)
    if re.search(r"(?:Network|Route) not (?:in table|found)", output, re.I):
        return []
    if not re.search(
        rf"BGP routing table entry for\s+{re.escape(prefix)}(?:\s|,|$)", output
    ):
        raise ValueError("Unrecognized IOS XR BGP route output")
    available = re.search(r"Paths: \((\d+) available", output)
    if available is None:
        raise ValueError("IOS XR omitted its BGP path count")
    paths = []
    for block in re.split(r"(?m)^\s*Path #\d+:", output)[1:]:
        sequence = re.search(
            r"(?m)^[ \t]*(Local|[\d{}(),. ]+)(?:, \(Received from a RR-client\))?[ \t]*\n"
            r"(?=[ \t]*[\d.]+(?: \(.*?\))? from )",
            block,
        )
        hop = re.search(
            r"(?m)^\s*([\d.]+)(?: \(.*?\))? from ([\d.]+)(?: \(([\d.]+)\))?",
            block,
        )
        if sequence is None or hop is None or not re.search(r"\bOrigin ", block):
            raise ValueError("IOS XR BGP route omitted path attributes")
        originator = re.search(r"Originator(?: ID)?:\s*([\d.]+)", block, re.I)
        paths.append(
            {
                "aspath": "" if sequence[1] == "Local" else sequence[1].strip(),
                "best": bool(re.search(r"(?:^|[, ])best(?:[, \n]|$)", block, re.I)),
                "nexthops": [str(IPv4Address(hop[1]))],
                "originator": originator[1] if originator else None,
                "peer_router_id": None if originator else hop[3],
            }
        )
    if len(paths) != int(available[1]):
        raise ValueError("IOS XR BGP route path count is incomplete")
    return paths
