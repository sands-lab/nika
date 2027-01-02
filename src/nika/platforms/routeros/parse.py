"""Parse RouterOS CLI ``print`` output into property mappings."""

from __future__ import annotations

import re
from ipaddress import IPv4Address, IPv4Network

CLI_ERROR = re.compile(
    r"syntax error|bad command|expected end of command|no such item|failure:", re.I
)


def routeros_connection_address_match(field: str, address: str) -> str:
    """Match a connection address field, with or without its port.

    RouterOS 7.21 prints the port in a separate field; earlier releases append
    it to the address (``198.18.1.10:40840``).
    """
    return f'{field}="{address}" or {field}~"^{address}:"'


def routeros_properties(output: str) -> dict[str, str]:
    """Return ``key=value`` properties; ``.key`` continues the previous group."""
    return {
        key.lstrip("."): quoted or bare
        for key, quoted, bare in re.findall(
            r'(?:^|\s)([\w.-]+)=(?:"([^"\n]*)"|([^\s]+))', output
        )
    }


def routeros_terse_rows(output: str) -> list[dict[str, str]]:
    """Parse ``print terse`` output, one item per line.

    Raises ``ValueError`` on CLI errors so callers do not read a rejected
    command as an empty table.
    """
    if CLI_ERROR.search(output):
        raise ValueError(f"RouterOS CLI error: {output.strip()}")
    # Most menus number their items; /routing/route prints only flags.
    return [
        routeros_properties(line)
        for line in output.splitlines()
        if "=" in line and not line.lstrip().startswith(("Flags:", "Columns:"))
    ]


def routeros_filter_rules(output: str) -> list[dict[str, str]]:
    """Read filter rules whose final ``rule`` property may contain unquoted spaces."""
    rows = []
    for line in output.splitlines():
        for row in routeros_terse_rows(line):
            match = re.search(r"\brule=(.*)$", line)
            if match:
                rule = match[1].strip()
                if rule.startswith('"') and rule.endswith('"'):
                    rule = rule[1:-1]
                row["rule"] = rule
            rows.append(row)
    return rows


def routeros_established_bgp_peers(output: str) -> set[str]:
    """Return remote addresses from ``/routing/bgp/session/print terse``."""
    try:
        rows = routeros_terse_rows(output)
    except ValueError:
        return set()
    return {
        row["remote.address"].split("@", 1)[0]
        for row in rows
        if "remote.address" in row
    }


def routeros_count(output: str) -> int:
    """Read ``print count-only`` output; errors and timeouts count as zero."""
    value = output.strip()
    return int(value) if value.isdigit() else 0


def routeros_bgp_received_notification(output: str) -> str | None:
    """Decode the input session's NOTIFICATION, including optional RFC 4486 data."""
    section = re.search(
        r"(?:^|\s)input\.(.*?)(?=\s(?:remote|local|output)\.|\Z)",
        output,
        re.S,
    )
    if section is None:
        return None
    match = re.search(
        r"(?:^|\s)(?:input\.|\.)?last-notification=([0-9a-fA-F]+)\b",
        section[1],
    )
    if match is None or len(match[1]) % 2:
        return None
    message = bytes.fromhex(match[1])
    if len(message) < 21 or message[:16] != b"\xff" * 16 or message[18] != 3:
        return None
    if message[19:21] == b"\x02\x02":
        return "OPEN Message Error/Bad Peer AS"
    if message[19:21] == b"\x06\x01":
        return "Cease/Maximum Number of Prefixes Reached"
    return f"BGP error {message[19]}/{message[20]}"


def routeros_bgp_open_rejections(output: str, peer: str) -> list[str]:
    """Read the peer's rejected OPENs from RouterOS's timestamped BGP log."""
    pattern = re.compile(
        r"\{l_addr: [\d.]+, r_addr: "
        + re.escape(peer)
        + r"\}.*Invalid remote AS \(\d+\), expected \d+"
    )
    return [line.strip() for line in output.splitlines() if pattern.search(line)]


def _check_output(output: str) -> None:
    if not output.strip() or re.search(
        r"\[TIMEOUT\]|syntax error|unknown command|invalid command|invalid input|bad command|failure:|expected end of command",
        output,
        re.I,
    ):
        raise ValueError("Native CLI returned missing or invalid output")


def routeros_detail_rows(output: str, key: str) -> list[dict[str, str]]:
    _check_output(output)
    rows = []
    for block in re.split(r"(?m)^\s*(?=\d+\s|[A-Za-z+]+\s+afi=)", output):
        if re.search(rf"(?:^|\s){re.escape(key)}=", block):
            rows.append(routeros_properties(block))
    if not rows and not re.search(
        r"Flags:|Columns:|Total (?:number of )?(?:items|entries)", output, re.I
    ):
        raise ValueError("Unrecognized RouterOS table output")
    return rows


def routeros_aspath(row: dict[str, str]) -> str:
    value = row.get("bgp.as-path", row.get("as-path"))
    if value is None:
        if not row.get("bgp.session") or not row.get("bgp.origin", row.get("origin")):
            raise ValueError("RouterOS BGP route omitted path attributes")
        value = ""
    return value.replace(",", " ")


def routeros_bgp_table(output: str) -> dict[str, list[dict]]:
    """Read all paths from RouterOS ``/routing/route/print detail where bgp and afi=ip``."""
    table: dict[str, list[dict]] = {}
    for row in routeros_detail_rows(output, "dst-address"):
        prefix = str(IPv4Network(row["dst-address"]))
        if "routing-table" not in row:
            raise ValueError("RouterOS BGP route omitted its routing table")
        if row["routing-table"] != "main":
            continue
        aspath = routeros_aspath(row)
        if "contribution" not in row or "gateway" not in row:
            raise ValueError("RouterOS BGP route omitted path attributes")
        table.setdefault(prefix, []).append(
            {
                "aspath": aspath,
                "best": row["contribution"] in {"active", "best-candidate"},
                "nexthops": [
                    str(IPv4Address(hop.split("%", 1)[0]))
                    for hop in row["gateway"].split(",")
                ],
                "originator": row.get("bgp.originator-id", row.get("originator-id")),
                "peer_router_id": row.get("bgp.peer-router-id"),
            }
        )
    return table
