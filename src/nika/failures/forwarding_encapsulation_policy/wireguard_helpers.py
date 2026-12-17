"""Shared WireGuard target-selection, AllowedIPs, and oracle check helpers."""

from __future__ import annotations

import json
import re
from ipaddress import ip_network
from typing import Any

from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    all_of,
    compare,
    contains,
    router_cli,
    routeros,
    shell,
)
from nika.net_env.capabilities import require_branch_overlay
from nika.platforms.fault_ops import native_router_profile

# Upper bound for overlay BGP to drop after peer-key change + neighbor clear.
_SETTLE_SEC = 25
# AllowedIPs rewrite keeps BGP up; brief pause for the peer change to apply.
_ALLOWED_IPS_SETTLE_SEC = 5

# Fixed unused Curve25519 public key (not any Site Edge key in keys.txt).
WRONG_HUB_PEER_PUBLIC_KEY = "6jkI0AS2rVGsA2+bTLNGUGcQ42mmHgFZEaL9HrDpeD4="

_RECENT_HANDSHAKE = contains(
    r"\s[1-9][0-9]{8,}\s*$", "the peer has completed a handshake"
)

# A Curve25519 public key in WireGuard's base64 form.
_WG_KEY = r"[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]="


def _spoke_site_from_edge(edge_name: str) -> str:
    if edge_name.endswith("_edge"):
        return edge_name[: -len("_edge")]
    return edge_name


def allowed_ips_for_spoke_hub_peer(
    *,
    advertised_prefixes: list[str],
    local_prefixes: list[str],
    hub_tunnel_ip: str,
    omit: str | None = None,
) -> str:
    """Build cryptokey AllowedIPs for a Branch→Hub peer.

    Keeps the Hub tunnel /32 and remote advertised enterprise prefixes, optionally
    omitting one remote business prefix (the injected misconfiguration).
    """
    local = set(local_prefixes)
    omit_norm = str(ip_network(omit, strict=False)) if omit else None
    entries = [f"{hub_tunnel_ip}/32"]
    for prefix in advertised_prefixes:
        if prefix in local:
            continue
        if omit_norm is not None and str(ip_network(prefix, strict=False)) == omit_norm:
            continue
        entries.append(prefix)
    return ", ".join(entries)


def _bgp_neighbor_established(summary: str, peer_ip: str) -> bool:
    for line in summary.splitlines():
        fields = line.split()
        if peer_ip in line and len(fields) >= 10 and fields[9].isdigit():
            return True
    return False


def _never_handshaked(output: str) -> bool:
    stamps = [
        line.split()[-1]
        for line in output.splitlines()
        if len(line.split()) == 2 and line.split()[-1].isdigit()
    ]
    return bool(stamps) and all(stamp == "0" for stamp in stamps)


def _routeros_peer_key_args(spoke_iface: str, hub_key_slot: str) -> Any:
    """Compare the spoke's configured peer key with the Hub's own public key."""

    def args(outputs: dict[str, str]) -> dict[str, Any]:
        match = re.search(rf"^({_WG_KEY})\r?$", outputs.get(hub_key_slot) or "", re.M)
        if match is None:
            command = ':put "HUB_KEY_UNAVAILABLE"'
        else:
            hub_key = match.group(1)
            command = (
                f":local peer [/interface wireguard peers get [find interface={spoke_iface}] public-key]; "
                ':put ("configured peer key: " . $peer); '
                f':put "hub interface key: {hub_key}"; '
                f':if ($peer = "{hub_key}") do={{ :put "PEER_KEY_MATCHES_HUB" }} '
                'else={ :put "PEER_KEY_MISMATCH" }; '
                f"/interface wireguard peers print detail where interface={spoke_iface}; "
                f":local age [/interface wireguard peers get [find interface={spoke_iface}] last-handshake]; "
                ':put ("handshake-unavailable=" . '
                f"(([:len [:tostr $age]] = 0) || ($age = 0s) || ($age > {_SETTLE_SEC}s)))"
            )
        return {"command": command}

    return args


def _initiations_unanswered(hub_port: int) -> Check:
    """The capture contains an initiation from the spoke and no response."""

    def check(output: str) -> bool:
        packets = json.loads(output)["data"]["packets"]
        return any(
            p["dst_port"] == str(hub_port) and p["length"] == "156" for p in packets
        ) and not any(p["length"] == "100" for p in packets)

    return Check("handshake initiations arrive at the Hub and go unanswered", check)


def _hq_peer_targets(net_env: Any, scenario: str) -> list[tuple[str, str]]:
    """(Branch edge, WireGuard iface) pairs with a primary HQ peer."""
    branch_fn = getattr(net_env, "branch_overlay_capability", None)
    branch: Any = branch_fn() if callable(branch_fn) else None
    targets = (
        branch.wireguard_hq_peer_targets
        if branch is not None
        else getattr(net_env, "wireguard_hq_peer_targets", None)
    )
    if targets is None:
        raise ValueError(f"Scenario {scenario!r} has no Site Edge WireGuard peers")
    return targets()


def _prefer_hq_server_prefix(prefixes: list[str]) -> str | None:
    """Prefer HQ SERVER (10.0.20.0/24), then HQ CORP, else first remote prefix."""
    if not prefixes:
        return None
    for preferred in ("10.0.20.0/24", "10.0.10.0/24"):
        if preferred in prefixes:
            return preferred
    return prefixes[0]


def _draw_hq_peer_target(ctx) -> tuple[str, str]:
    targets = _hq_peer_targets(ctx.net_env, ctx.scenario)
    if not targets:
        raise ValueError(
            f"No primary HQ WireGuard peers for {ctx.scenario!r} topo_size={ctx.topo_size!r}"
        )
    return ctx.rng.choice(targets)


def _validate_hq_peer_target(ctx, failure: str, inject: dict[str, str]) -> None:
    scenario, topo_size = ctx.scenario, ctx.topo_size
    if ctx.net_env.branch_overlay_capability() is None:
        raise ValueError(
            f"{failure} requires a branch overlay scenario (got {scenario!r})"
        )
    eligible = _hq_peer_targets(ctx.net_env, ctx.scenario)
    pair = (inject.get("host_name") or "", inject.get("intf_name") or "")
    if pair not in eligible:
        raise ValueError(
            f"{failure} target {pair!r} is not a "
            f"primary HQ tunnel on {scenario} (topo_size={topo_size!r}); "
            f"eligible: {eligible}"
        )


def peer_key_oracle_playbook(
    net_env: Any, edge: str, intf_name: str, tunnels: list[Any]
) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for WireGuard peer-key misconfiguration."""
    branch = require_branch_overlay(net_env)
    ordered = sorted(tunnels, key=lambda t: t.spoke_iface)
    primary = next(t for t in ordered if t.spoke_iface == intf_name)
    native = native_router_profile(net_env, edge) == "routeros"
    steps: list[OracleStep] = [
        router_cli(
            net_env,
            edge,
            f"Check the underlay from {edge} to the Hub WAN address "
            f"{primary.hub_wan_ip}.",
            contains(
                r"\b[1-9]\d* (?:packets )?received|received=[1-9]\d*",
                "the Hub WAN answers",
            ),
            frr=f"ping -c 3 -W 1 {primary.hub_wan_ip}",
            routeros_command=f"/ping {primary.hub_wan_ip} count=3",
            evidence=True,
        ),
    ]
    for tunnel in ordered:
        hub_edge, slot = (
            branch.edge_name_for(tunnel.hub),
            f"hubkey_{tunnel.spoke_iface}",
        )
        hub_end = f"{tunnel.hub_wan_ip}:{tunnel.listen_port_hub}"
        steps.append(
            router_cli(
                net_env,
                hub_edge,
                f"Read the public key of {hub_edge}:{tunnel.hub_iface}, the "
                f"Hub end of {edge}:{tunnel.spoke_iface}.",
                contains(rf"^{_WG_KEY}\r?$", "the Hub interface has a public key"),
                frr=f"wg show {tunnel.hub_iface} public-key",
                routeros_command=f":put [/interface wireguard get [find name={tunnel.hub_iface}] public-key]",
                evidence=True,
                save_as=slot,
            )
        )
        if native:
            build_args = _routeros_peer_key_args(tunnel.spoke_iface, slot)
            steps.append(
                OracleStep(
                    f"Compare the peer key on {edge}:{tunnel.spoke_iface} with "
                    "the Hub key and check its endpoint and handshake.",
                    "routeros_exec",
                    lambda out, build_args=build_args: {
                        "router_name": edge,
                        **build_args(out),
                    },
                    all_of(
                        contains(
                            rf"^configured peer key: {_WG_KEY}\r?$",
                            "a peer key is configured",
                        ),
                        contains(
                            r"^PEER_KEY_MISMATCH\r?$",
                            "the peer key is not the Hub's",
                        ),
                        contains(
                            rf"endpoint-address={re.escape(tunnel.hub_wan_ip)}\s+endpoint-port={tunnel.listen_port_hub}\b",
                            f"the peer endpoint is the Hub's {hub_end}",
                        ),
                        contains(
                            r"^handshake-unavailable=true\s*$",
                            "the peer has no successful handshake since the key rollout",
                        ),
                    ),
                    evidence=True,
                )
            )
        else:

            def key_mismatch(output, outputs, key_slot=slot):
                match = re.search(rf"^({_WG_KEY})\r?$", outputs.get(key_slot, ""), re.M)
                peers = re.findall(rf"^({_WG_KEY})\r?$", output, re.M)
                return bool(match) and len(peers) == 1 and peers[0] != match[1]

            steps.append(
                shell(
                    edge,
                    f"wg show {tunnel.spoke_iface} peers; "
                    f"wg show {tunnel.spoke_iface} endpoints; "
                    f"wg show {tunnel.spoke_iface} latest-handshakes",
                    f"Compare the peer key and handshake on {edge}:{tunnel.spoke_iface}.",
                    compare(
                        "the configured peer key differs from the Hub key and has never completed a handshake",
                        lambda output, outputs, mismatch=key_mismatch, endpoint=hub_end: (
                            mismatch(output, outputs)
                            and _never_handshaked(output)
                            and any(
                                line.endswith(endpoint) for line in output.splitlines()
                            )
                        ),
                    ),
                    evidence=True,
                )
            )
        if native:
            steps.append(
                routeros(
                    edge,
                    f"/interface print count-only where name={tunnel.spoke_iface} and running",
                    f"Check that {edge}:{tunnel.spoke_iface} remains running.",
                    contains(r"^1\s*$", "the tunnel interface is running"),
                    evidence=True,
                )
            )
            continue
        spoke_wan, hub_wan = tunnel.spoke_wan_ip, tunnel.hub_wan_ip
        hub_port = tunnel.listen_port_hub
        udp = (
            "udp and (udp[4:2] = 156 or udp[4:2] = 100) and "
            f"((src host {spoke_wan} and dst host {hub_wan} and dst port {hub_port}) or "
            f"(src host {hub_wan} and dst host {spoke_wan} and src port {hub_port}))"
        )
        capture_slot = f"capture_{tunnel.spoke_iface}"

        def capture_id(outputs, key=capture_slot):
            return {"capture_id": json.loads(outputs[key])["capture_id"]}

        steps.extend(
            [
                OracleStep(
                    f"Capture handshake traffic on {hub_edge}.",
                    "packet_capture_start",
                    {
                        "device": hub_edge,
                        "interface": "any",
                        "capture_filter": udp,
                        "max_duration_sec": 15,
                        "max_packets": 50,
                    },
                    save_as=capture_slot,
                ),
                shell(
                    edge,
                    f"ping -I {tunnel.spoke_iface} -c 8 -W 1 {tunnel.hub_tunnel_ip}",
                    f"Probe the Hub over {edge}:{tunnel.spoke_iface} to trigger a handshake.",
                ),
                OracleStep(
                    "Stop recording handshake traffic.",
                    "packet_capture_stop",
                    capture_id,
                ),
                OracleStep(
                    f"Inspect the handshakes at {hub_edge}.",
                    "packet_capture_inspect",
                    lambda outputs, capture_id=capture_id: {
                        **capture_id(outputs),
                        "view": "protocol",
                        "protocol": "udp",
                    },
                    _initiations_unanswered(hub_port),
                    evidence=True,
                ),
            ]
        )
    ifaces = ", ".join(t.spoke_iface for t in ordered)
    return OraclePlaybook(
        finding=(
            f"The selected WireGuard tunnels on {edge} ({ifaces}) name a peer public "
            "key that is not its Hub's key: handshake initiations reach the "
            "Hub but are never answered, so these tunnels stay down despite "
            "reachable Hub WAN endpoints."
        ),
        steps=steps,
    )
