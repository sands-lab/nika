"""Translate OpenFlow port tokens, matches and actions to ONOS rules."""

from typing import Any


def _resolve_ofport(port_map: dict[str, str], token: str) -> str:
    token = token.strip()
    if token.upper() == "IN_PORT" or token == "in_port":
        return "IN_PORT"
    if token.isdigit():
        return token
    if token in port_map:
        return port_map[token]
    # ethN without map entry
    raise KeyError(f"unknown OpenFlow port token {token!r}")


def _parse_match(match: str, port_map: dict[str, str]) -> list[dict[str, Any]] | None:
    """Convert ovs-ofctl match string to ONOS selector criteria. None = skip."""
    criteria: list[dict[str, Any]] = []
    for part in match.split(","):
        part = part.strip()
        if not part:
            continue
        if part == "ip":
            criteria.append({"type": "ETH_TYPE", "ethType": "0x800"})
        elif part == "arp":
            criteria.append({"type": "ETH_TYPE", "ethType": "0x806"})
        elif part.startswith("dl_dst="):
            criteria.append({"type": "ETH_DST", "mac": part.split("=", 1)[1]})
        elif part.startswith("nw_dst="):
            ip = part.split("=", 1)[1]
            if "/" not in ip:
                ip = f"{ip}/32"
            criteria.append({"type": "IPV4_DST", "ip": ip})
        elif part.startswith("in_port="):
            port = _resolve_ofport(port_map, part.split("=", 1)[1])
            criteria.append({"type": "IN_PORT", "port": port})
        elif part.startswith("arp_tpa=") or part.startswith("arp_op="):
            # Nicira / detailed ARP matches are skipped (endpoints use static GW neigh).
            return None
        else:
            return None
    return criteria or None


def _is_bare_output_port_token(token: str) -> bool:
    """True for compact multi-port tails like eth2 in output:eth1,eth2,eth3."""
    if not token or ":" in token:
        return False
    return token not in {"dec_ttl", "in_port", "drop"}


def _parse_actions(
    actions: str, port_map: dict[str, str]
) -> list[dict[str, Any]] | None:
    """Convert ovs-ofctl actions to ONOS treatment instructions. None = skip."""
    if "move:" in actions or "load:" in actions:
        return None
    instructions: list[dict[str, Any]] = []
    if actions.strip() == "drop":
        return instructions
    parts = [part.strip() for part in actions.split(",") if part.strip()]
    i = 0
    while i < len(parts):
        part = parts[i]
        if part == "dec_ttl":
            instructions.append({"type": "L3MODIFICATION", "subtype": "DEC_TTL"})
        elif part.startswith("mod_dl_src:"):
            instructions.append(
                {
                    "type": "L2MODIFICATION",
                    "subtype": "ETH_SRC",
                    "mac": part.split(":", 1)[1],
                }
            )
        elif part.startswith("mod_dl_dst:"):
            instructions.append(
                {
                    "type": "L2MODIFICATION",
                    "subtype": "ETH_DST",
                    "mac": part.split(":", 1)[1],
                }
            )
        elif part.startswith("group:"):
            instructions.append(
                {"type": "GROUP", "groupId": int(part.split(":", 1)[1])}
            )
        elif part.startswith("output:"):
            port_tokens = [part.split(":", 1)[1]]
            # Compact form output:eth1,eth2,eth3 survives a naive comma split as
            # ["output:eth1", "eth2", "eth3"]; consume bare port continuations.
            while i + 1 < len(parts) and _is_bare_output_port_token(parts[i + 1]):
                i += 1
                port_tokens.append(parts[i])
            for port_tok in port_tokens:
                instructions.append(
                    {
                        "type": "OUTPUT",
                        "port": _resolve_ofport(port_map, port_tok),
                    }
                )
        elif part == "in_port":
            instructions.append({"type": "OUTPUT", "port": "IN_PORT"})
        else:
            return None
        i += 1
    return instructions


def _is_skippable_unsupported_flow(flow: dict[str, Any]) -> bool:
    """Nicira gateway ARP is covered by static host neigh; other skips are bugs."""
    match = str(flow.get("match") or "")
    actions = str(flow.get("actions") or "")
    return (
        "arp_tpa=" in match
        or "arp_op=" in match
        or "move:" in actions
        or "load:" in actions
    )
