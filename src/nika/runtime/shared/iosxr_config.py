"""Parse and rewrite IOS XR BGP configuration text."""

import re

_NETWORK_LINE = re.compile(r"^\s*network\s+(\S+)", re.MULTILINE)
_BANNER_OR_EMPTY = re.compile(
    r"^(Building configuration|!! |% |---+ show |---+$)", re.IGNORECASE
)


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
