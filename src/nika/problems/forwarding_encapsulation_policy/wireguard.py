"""Site Edge WireGuard peer identity and AllowedIPs misconfigurations."""

from __future__ import annotations

import json
import re
import time
from ipaddress import ip_network
from typing import Any, Literal

from pydantic import BaseModel, Field

from nika.problems.base import (
    FailureDomain,
    build_verify_result,
    ProblemBase,
)
from nika.net_env.enterprise_branch.addressing import (
    edge_name_for,
    lan_edge_ip,
    lan_host_ip,
    vrf_name,
)
from nika.problems.rca import interface_resource
from nika.problems.support.benchmark_targets import replace
from nika.problems.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    all_of,
    contains,
    compare,
    lacks,
    router_cli,
    routeros,
    shell,
)
from nika.problems.support.polling import wait_until
from nika.problems.support.recovery import recovery_checks_health
from nika.problems.support.wireguard import LinuxWireGuard
from nika.problems.support.router_ops import (
    RouterFaultOps,
    native_fault_ops,
    native_router_profile,
)
from nika.utils.logger import system_logger

# Upper bound for overlay BGP to drop after peer-key change + neighbor clear.
_SETTLE_SEC = 25
# AllowedIPs rewrite keeps BGP up; brief pause for the peer change to apply.
_ALLOWED_IPS_SETTLE_SEC = 5

# Fixed unused Curve25519 public key (not any Site Edge key in keys.txt).
WRONG_HUB_PEER_PUBLIC_KEY = "6jkI0AS2rVGsA2+bTLNGUGcQ42mmHgFZEaL9HrDpeD4="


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


_RECENT_HANDSHAKE = contains(
    r"\s[1-9][0-9]{8,}\s*$", "the peer has completed a handshake"
)


def _never_handshaked(output: str) -> bool:
    stamps = [
        line.split()[-1]
        for line in output.splitlines()
        if len(line.split()) == 2 and line.split()[-1].isdigit()
    ]
    return bool(stamps) and all(stamp == "0" for stamp in stamps)


# A Curve25519 public key in WireGuard's base64 form.
_WG_KEY = r"[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]="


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
    targets = getattr(net_env, "wireguard_hq_peer_targets", None)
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
            f"No primary HQ WireGuard peers for enterprise_branch topo_size={ctx.topo_size!r}"
        )
    return ctx.rng.choice(targets)


def _validate_hq_peer_target(ctx, problem: str, inject: dict[str, str]) -> None:
    from nika.net_env.net_env_pool import is_enterprise_branch_scenario

    scenario, topo_size = ctx.scenario, ctx.topo_size
    if not is_enterprise_branch_scenario(scenario):
        raise ValueError(f"{problem} requires enterprise_branch (got {scenario!r})")
    eligible = _hq_peer_targets(ctx.net_env, ctx.scenario)
    pair = (inject.get("host_name") or "", inject.get("intf_name") or "")
    if pair not in eligible:
        raise ValueError(
            f"{problem} target {pair!r} is not a "
            f"primary HQ tunnel on {scenario} (topo_size={topo_size!r}); "
            f"eligible: {eligible}"
        )


class WireGuardPeerKeyMisconfigParams(BaseModel):
    """Parameters for a wrong Hub peer PublicKey on a Branch Site Edge."""

    host_name: str = Field(description="Branch Site Edge router (e.g. br1_edge).")
    intf_name: str = Field(
        description="WireGuard tunnel interface toward the Hub (e.g. wg_hq)."
    )
    scope: Literal["branch", "interface"] = Field(
        default="branch",
        description="Rewrite every branch tunnel, or only intf_name.",
    )


class WireGuardPeerKeyMisconfiguration(ProblemBase):
    """Wrong WireGuard peer PublicKey on a Branch Edge.

    Under full WAN/hub redundancy, a single-tunnel peer-key fault would fail
    over with no user-visible impact. Inject models one bad key rollout on the
    Branch Edge (every Hub peer entry gets the same wrong key), so cross-site
    business for that branch fails while underlay and other branches stay
    healthy. Ground truth labels every WireGuard interface the inject rewrites;
    ``intf_name`` must be one of them. Interface scope instead models a latent
    key error on one standby tunnel, paired with a primary underlay failure.

    Sources: Google, SIGCOMM 2016 research paper, section 7.1 describes
    fallback strategies: https://research.google/pubs/pub45623/ .
    Cloudflare's November 2023 incident report describes untested failover
    dependencies exposed by a facility outage:
    https://blog.cloudflare.com/post-mortem-on-cloudflare-control-plane-and-analytics-outage/ .
    These motivate the failure pattern, rather than document a WireGuard incident.
    """

    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "custom"
    symptom_class = "unreachable"
    root_cause_name: str = "wireguard_peer_key_misconfiguration"
    root_cause_owner = "interface"
    description = "WireGuard peer public key is incorrect."
    TAGS: str = ["vpn"]
    native_router_operations = frozenset(
        {
            "bgp_established_peers",
            "interface_up",
            "reset_bgp_session",
            "set_tunnel_peer_public_key",
            "tunnel_peer",
        }
    )
    Params = WireGuardPeerKeyMisconfigParams
    BENCHMARK_COORDINATES = frozenset({"link_down"})
    MULTI_INJECT_DWELL_SEC = 30.0
    BENCHMARK_TUNNEL_IFACE = True
    symptom_desc = (
        "A Branch Site Edge has incorrect Hub WireGuard peer public keys on all "
        "of its overlay tunnels. Provider underlay and Hub WAN endpoints remain "
        "reachable and the WireGuard interfaces stay administratively up, but "
        "no tunnel can complete a handshake, so overlay BGP and cross-site "
        "business traffic for that Branch fail while other Branches stay healthy."
    )
    supported_backends: tuple[str, ...] = ("kathara",)

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self.logger = system_logger
        self._hub_tunnel_ips: list[str] = []

    @classmethod
    def benchmark_inject_params(cls, ctx):
        edge, iface = _draw_hq_peer_target(ctx)
        return {"host_name": edge, "intf_name": iface}

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        return [
            replace(base, host_name=node, intf_name=intf)
            for node, intf in _hq_peer_targets(ctx.net_env, ctx.scenario)
        ]

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        if inject.get("scope", "branch") == "interface":
            eligible = {
                (edge_name_for(t.spoke), t.spoke_iface)
                for t in ctx.net_env.built_tunnels
                if t.spoke in ctx.net_env.spec.branch_names()
            }
            if (inject.get("host_name"), inject.get("intf_name")) not in eligible:
                raise ValueError("Interface scope requires a branch WireGuard tunnel")
        else:
            _validate_hq_peer_target(ctx, cls.root_cause_name, inject)

    @classmethod
    def coordinate_benchmark_inject(cls, ctx, params_by_problem):
        targets = getattr(ctx.net_env, "wireguard_failover_targets", lambda: [])()
        if not targets:
            raise ValueError("No independent standby tunnel and primary WAN targets")
        edge, iface, host, intf = ctx.rng.choice(targets)
        params_by_problem[cls.root_cause_name] = {
            "host_name": edge,
            "intf_name": iface,
            "scope": "interface",
        }
        params_by_problem["link_down"] = {"host_name": host, "intf_name": intf}
        return params_by_problem

    def root_cause_resources(self, params: WireGuardPeerKeyMisconfigParams):
        tunnels = self._target_tunnels(params)
        ifaces = sorted({t.spoke_iface for t in tunnels}) or [params.intf_name]
        return [interface_resource(params.host_name, iface) for iface in ifaces]

    def _spoke_site(self, edge_name: str) -> str:
        return _spoke_site_from_edge(edge_name)

    def _spoke_tunnels(self, edge_name: str) -> list[Any]:
        spoke = self._spoke_site(edge_name)
        tunnels = getattr(self.net_env, "built_tunnels", None) or []
        return [t for t in tunnels if t.spoke == spoke]

    def _target_tunnels(self, params: WireGuardPeerKeyMisconfigParams) -> list[Any]:
        return [
            t
            for t in self._spoke_tunnels(params.host_name)
            if params.scope == "branch" or t.spoke_iface == params.intf_name
        ]

    def _target_ifaces(self, params: WireGuardPeerKeyMisconfigParams) -> list[str]:
        if params.scope == "interface":
            return [params.intf_name]
        return self._wg_ifaces_on_edge(params.host_name)

    def _resolve_hub_tunnel_ip(self, edge: str, iface: str) -> str:
        spoke = self._spoke_site(edge)
        tunnels = getattr(self.net_env, "built_tunnels", None) or []
        for tunnel in tunnels:
            if tunnel.spoke == spoke and tunnel.spoke_iface == iface:
                return tunnel.hub_tunnel_ip
        raise RuntimeError(f"Cannot resolve Hub tunnel IP for {edge}/{iface}")

    def _wg_ifaces_on_edge(self, edge: str) -> list[str]:
        tunnels = self._spoke_tunnels(edge)
        if tunnels:
            return sorted({t.spoke_iface for t in tunnels})
        return LinuxWireGuard(self.runtime, edge).interfaces()

    def inject_fault(self, params: WireGuardPeerKeyMisconfigParams):
        edge = params.host_name
        wrong_key = WRONG_HUB_PEER_PUBLIC_KEY
        ops = native_fault_ops(self, edge, "set_tunnel_peer_public_key")
        ifaces = self._target_ifaces(params)
        if not ifaces:
            raise RuntimeError(f"No WireGuard interfaces found on {edge}")
        if params.intf_name not in ifaces:
            raise RuntimeError(
                f"intf_name {params.intf_name!r} not among {ifaces} on {edge}"
            )

        if ops is not None:
            self._original_peers = {
                iface: ops.tunnel_peer(iface).public_key for iface in ifaces
            }
            self._inject_native(ops, edge, ifaces, wrong_key)
            return
        self._original_peers = {}
        cleared: list[str] = []
        wireguard = LinuxWireGuard(self.runtime, edge)
        for iface in ifaces:
            hub_tun_ip = self._resolve_hub_tunnel_ip(edge, iface)
            self._original_peers[iface] = wireguard.tunnel_peer(iface).public_key
            wireguard.set_tunnel_peer_public_key(iface, wrong_key)
            self.runtime.exec(
                edge,
                f"vtysh -c 'clear ip bgp {hub_tun_ip}' 2>/dev/null || true",
            )
            cleared.append(hub_tun_ip)

        self._hub_tunnel_ips = cleared
        self.logger.info(
            f"Injected wrong WireGuard Hub peer PublicKey on selected WG ifaces of "
            f"{edge} ({', '.join(ifaces)}); cleared BGP neighbors {cleared}."
        )
        wait_until(
            lambda: (
                not any(
                    _bgp_neighbor_established(
                        self.runtime.exec(
                            edge, "vtysh -c 'show bgp summary' 2>/dev/null || true"
                        ),
                        ip,
                    )
                    for ip in cleared
                )
            ),
            _SETTLE_SEC,
        )

    def _inject_native(
        self, ops: RouterFaultOps, edge: str, ifaces: list[str], wrong_key: str
    ) -> None:
        cleared = []
        for iface in ifaces:
            hub_tun_ip = self._resolve_hub_tunnel_ip(edge, iface)
            ops.set_tunnel_peer_public_key(iface, wrong_key)
            ops.reset_bgp_session(hub_tun_ip)
            cleared.append(hub_tun_ip)
        self._hub_tunnel_ips = cleared
        self.logger.info(
            f"Injected wrong WireGuard Hub peer public key on {edge} "
            f"({', '.join(ifaces)}, {ops.profile}); reset BGP sessions {cleared}."
        )
        wait_until(lambda: not set(cleared) & ops.bgp_established_peers(), _SETTLE_SEC)

    def oracle_playbook(
        self, params: WireGuardPeerKeyMisconfigParams
    ) -> OraclePlaybook:
        edge = params.host_name
        tunnels = sorted(self._target_tunnels(params), key=lambda t: t.spoke_iface)
        primary = next(t for t in tunnels if t.spoke_iface == params.intf_name)
        native = native_router_profile(self.net_env, edge) == "routeros"
        steps: list[OracleStep] = [
            router_cli(
                self.net_env,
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
        for tunnel in tunnels:
            hub_edge, slot = edge_name_for(tunnel.hub), f"hubkey_{tunnel.spoke_iface}"
            hub_end = f"{tunnel.hub_wan_ip}:{tunnel.listen_port_hub}"
            steps.append(
                router_cli(
                    self.net_env,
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
                    match = re.search(
                        rf"^({_WG_KEY})\r?$", outputs.get(key_slot, ""), re.M
                    )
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
                                    line.endswith(endpoint)
                                    for line in output.splitlines()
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
                        contains(
                            r"^1\s*$",
                            "the tunnel interface is running",
                        ),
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
        ifaces = ", ".join(t.spoke_iface for t in tunnels)
        return OraclePlaybook(
            finding=(
                f"The selected WireGuard tunnels on {edge} ({ifaces}) name a peer public "
                "key that is not its Hub's key: handshake initiations reach the "
                "Hub but are never answered, so these tunnels stay down despite "
                "reachable Hub WAN endpoints."
            ),
            steps=steps,
        )

    def _verify_native(
        self, ops: RouterFaultOps, params: WireGuardPeerKeyMisconfigParams
    ) -> dict:
        edge, expected = params.host_name, WRONG_HUB_PEER_PUBLIC_KEY
        ifaces = self._target_ifaces(params)
        all_ok = bool(ifaces) and params.intf_name in ifaces
        per_iface: dict[str, dict[str, Any]] = {}
        for iface in ifaces:
            peer = ops.tunnel_peer(iface)
            iface_up = ops.interface_up(iface)
            # A new key starts a new peer session; a handshake would need the
            # wrong key to match the Hub, which it cannot.
            no_handshake = (
                peer.handshake_age_sec is None or peer.handshake_age_sec > _SETTLE_SEC
            )
            key_ok = peer.public_key == expected
            all_ok = all_ok and key_ok and iface_up and no_handshake
            per_iface[iface] = {
                "public_key_ok": key_ok,
                "iface_up": iface_up,
                "handshake_age_sec": peer.handshake_age_sec,
                "no_successful_handshake": no_handshake,
            }
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=all_ok,
            details={
                "host_name": edge,
                "intf_name": params.intf_name,
                "expected_public_key": expected,
                "ifaces": ifaces,
                "per_iface": per_iface,
            },
        )

    def verify_fault(self, params: WireGuardPeerKeyMisconfigParams) -> dict:
        ops = native_fault_ops(self, params.host_name, "tunnel_peer")
        if ops is not None:
            return self._verify_native(ops, params)
        edge = params.host_name
        expected = WRONG_HUB_PEER_PUBLIC_KEY
        ifaces = self._target_ifaces(params)
        per_iface: dict[str, dict[str, Any]] = {}
        all_ok = bool(ifaces) and params.intf_name in ifaces

        wireguard = LinuxWireGuard(self.runtime, edge)
        for iface in ifaces:
            peer_key = wireguard.tunnel_peer(iface).public_key
            conf_ok = peer_key == expected

            link = self.runtime.exec(
                edge, f"ip -o link show {iface} 2>/dev/null || true"
            ).strip()
            iface_up = (
                bool(link) and "state DOWN" not in link and "LOWERLAYERDOWN" not in link
            )

            wg_show = self.runtime.exec(
                edge, f"wg show {iface} 2>/dev/null || true"
            ).strip()
            peer_present = expected in wg_show
            handshakes = self.runtime.exec(
                edge, f"wg show {iface} latest-handshakes 2>/dev/null || true"
            ).strip()
            handshake_ok = False
            for line in handshakes.splitlines():
                if expected not in line:
                    continue
                parts = line.split()
                if len(parts) >= 2 and parts[-1].isdigit():
                    handshake_ok = int(parts[-1]) == 0
                break

            iface_ok = conf_ok and iface_up and peer_present and handshake_ok
            all_ok = all_ok and iface_ok
            per_iface[iface] = {
                "peer_public_key": peer_key,
                "iface_link": link,
                "wg_show": wg_show,
                "latest_handshakes": handshakes,
                "conf_ok": conf_ok,
                "iface_up": iface_up,
                "peer_present": peer_present,
                "no_successful_handshake": handshake_ok,
            }

        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=all_ok,
            details={
                "host_name": edge,
                "intf_name": params.intf_name,
                "expected_public_key": expected,
                "ifaces": ifaces,
                "per_iface": per_iface,
            },
        )

    def recover_fault(self, params: WireGuardPeerKeyMisconfigParams) -> dict:
        edge = params.host_name
        native = native_fault_ops(self, edge, "set_tunnel_peer_public_key")
        ops = native or LinuxWireGuard(self.runtime, edge)
        original = getattr(self, "_original_peers", {})
        for iface, key in original.items():
            ops.set_tunnel_peer_public_key(iface, key)
        ok = bool(original) and all(
            ops.tunnel_peer(iface).public_key == key for iface, key in original.items()
        )
        expected = set(getattr(self, "_hub_tunnel_ips", []))
        # A combination checks service health once all members are restored.
        if ok and expected and recovery_checks_health():
            from nika.net_env.verify import frr_bgp_established_peers

            def healthy():
                peers = (
                    native.bgp_established_peers()
                    if native is not None
                    else frr_bgp_established_peers(
                        self.runtime.exec(edge, "vtysh -c 'show bgp summary json'")
                    )
                )
                return expected <= peers

            ok = wait_until(healthy, 180, interval_s=2)
        return build_verify_result(
            fault_type=self.root_cause_name, verified=ok, details={"host": edge}
        )


class WireGuardAllowedIpsMisconfigParams(BaseModel):
    """Parameters for omitting a remote business prefix from Branch→Hub AllowedIPs."""

    host_name: str = Field(description="Branch Site Edge router (e.g. br1_edge).")
    intf_name: str = Field(
        description="WireGuard tunnel interface toward the Hub (e.g. wg_hq)."
    )
    target_prefix: str = Field(
        description=(
            "Remote advertised enterprise prefix to omit from AllowedIPs "
            "(e.g. 10.0.20.0/24)."
        )
    )


class WireGuardAllowedIpsMisconfiguration(ProblemBase):
    """Omit one remote business prefix from Site Edge Hub-peer AllowedIPs.

    Handshake and overlay BGP over the tunnel stay up and FRR still installs the
    route, but WireGuard cryptokey routing drops packets to the omitted prefix.
    """

    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "path_ping"
    symptom_class = "unreachable"
    root_cause_name: str = "wireguard_allowed_ips_misconfiguration"
    root_cause_owner = "interface"
    description = "WireGuard AllowedIPs omits a required remote prefix."
    TAGS: str = ["vpn"]
    native_router_operations = frozenset(
        {
            "bgp_established_peers",
            "route_interface",
            "set_tunnel_peer_allowed_addresses",
            "tunnel_peer",
        }
    )
    Params = WireGuardAllowedIpsMisconfigParams
    BENCHMARK_TUNNEL_IFACE = True
    symptom_desc = (
        "A Branch Site Edge omits one remote enterprise business prefix from its "
        "Hub WireGuard peer AllowedIPs while keeping the Hub tunnel address. "
        "The WireGuard handshake and overlay BGP session stay healthy and the "
        "prefix remains in FRR/RIB and Linux routing, but cryptokey routing "
        "blocks data traffic to that prefix. Other business prefixes, other "
        "Branches, underlay, and BGP sessions stay healthy."
    )
    supported_backends: tuple[str, ...] = ("kathara",)

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self.logger = system_logger
        self._hub_tunnel_ip: str | None = None

    @classmethod
    def benchmark_inject_params(cls, ctx):
        edge, iface = _draw_hq_peer_target(ctx)
        spoke = _spoke_site_from_edge(edge)
        target_prefix = _prefer_hq_server_prefix(
            ctx.net_env.remote_prefixes_for_spoke(spoke)
        )
        if not target_prefix:
            raise ValueError(
                f"No remote advertised prefixes for spoke {spoke!r} "
                f"(topo_size={ctx.topo_size!r})"
            )
        return {"host_name": edge, "intf_name": iface, "target_prefix": target_prefix}

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        rows = []
        for node, intf in _hq_peer_targets(ctx.net_env, ctx.scenario):
            prefix = _prefer_hq_server_prefix(
                ctx.net_env.remote_prefixes_for_spoke(_spoke_site_from_edge(node))
            )
            if prefix:
                rows.append(
                    replace(base, host_name=node, intf_name=intf, target_prefix=prefix)
                )
        return rows

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        _validate_hq_peer_target(ctx, cls.root_cause_name, inject)
        target_prefix = inject.get("target_prefix")
        if target_prefix:
            spoke = _spoke_site_from_edge(inject.get("host_name") or "")
            remotes = ctx.net_env.remote_prefixes_for_spoke(spoke)
            if target_prefix not in remotes:
                raise ValueError(
                    f"{cls.root_cause_name} target_prefix="
                    f"{target_prefix!r} is not a remote advertised prefix for "
                    f"{spoke!r} (topo_size={ctx.topo_size!r}); remotes: {remotes}"
                )

    @classmethod
    def validate_combined_inject(cls, ctx, inject):
        # A combination may place the omission on a standby tunnel, which the
        # primary hides until it fails.
        eligible = {
            (edge_name_for(t.spoke), t.spoke_iface)
            for t in ctx.net_env.built_tunnels
            if t.spoke in ctx.net_env.spec.branch_names()
        }
        if (inject.get("host_name"), inject.get("intf_name")) not in eligible:
            raise ValueError(f"{cls.root_cause_name} needs a branch WireGuard tunnel")
        spoke = _spoke_site_from_edge(inject.get("host_name") or "")
        if inject.get("target_prefix") not in ctx.net_env.remote_prefixes_for_spoke(
            spoke
        ):
            raise ValueError(f"{cls.root_cause_name} needs a remote branch prefix")

    def root_cause_resources(self, params: WireGuardAllowedIpsMisconfigParams):
        return [interface_resource(params.host_name, params.intf_name)]

    def _spoke_site(self, edge_name: str) -> str:
        return _spoke_site_from_edge(edge_name)

    def _primary_tunnel(self, params: WireGuardAllowedIpsMisconfigParams) -> bool:
        spoke = self._spoke_site(params.host_name)
        return any(
            t.primary and t.spoke == spoke and t.spoke_iface == params.intf_name
            for t in getattr(self.net_env, "built_tunnels", None) or []
        )

    def _resolve_hub_tunnel_ip(self, params: WireGuardAllowedIpsMisconfigParams) -> str:
        spoke = self._spoke_site(params.host_name)
        tunnels = getattr(self.net_env, "built_tunnels", None) or []
        for tunnel in tunnels:
            if tunnel.spoke == spoke and tunnel.spoke_iface == params.intf_name:
                return tunnel.hub_tunnel_ip
        raise RuntimeError(
            f"Cannot resolve Hub tunnel IP for {params.host_name}/{params.intf_name}"
        )

    def _target_host_ip(self, prefix: str) -> str:
        """Primary host address on the LAN that owns *prefix*."""
        for site in self.net_env.spec.sites.values():
            for lan in site.lans:
                if lan.prefix == prefix:
                    return str(lan_host_ip(site.site_id, lan.role).ip)
        return str(ip_network(prefix, strict=False).network_address + 2)

    def oracle_playbook(
        self, params: WireGuardAllowedIpsMisconfigParams
    ) -> OraclePlaybook:
        edge, iface = params.host_name, params.intf_name
        target = str(ip_network(params.target_prefix, strict=False))
        target_ip = self._target_host_ip(target)
        hub_ip = self._resolve_hub_tunnel_ip(params)
        spoke = self._spoke_site(edge)
        native = native_router_profile(self.net_env, edge) == "routeros"
        corp_vrf = vrf_name("corp")
        source_ip = str(lan_edge_ip(self.net_env.spec.sites[spoke].site_id, "corp").ip)
        control = next(
            p
            for p in self.net_env.remote_prefixes_for_spoke(spoke)
            if str(ip_network(p, strict=False)) != target
        )
        control_ip = self._target_host_ip(control)
        escaped = target.replace(".", r"\.")
        return OraclePlaybook(
            finding=(
                f"The Hub peer AllowedIPs on {edge}:{iface} omit {target}, so "
                "WireGuard cryptokey routing refuses traffic that the routing "
                "table sends into the tunnel."
            ),
            steps=[
                router_cli(
                    self.net_env,
                    edge,
                    f"Find the route {edge} uses for {target}.",
                    contains(
                        (
                            rf"immediate-gw=\S+%{iface}\b"
                            if native
                            else rf"^{escaped} .*dev {iface}( |$)"
                        ),
                        f"the route to {target} points into {iface}",
                    ),
                    frr=f"ip route show vrf {corp_vrf} exact {target}",
                    routeros_command=f"/routing route print detail where routing-table={corp_vrf} and dst-address={target} and active",
                    evidence=True,
                ),
                router_cli(
                    self.net_env,
                    edge,
                    f"Check the tunnel itself: ping the Hub tunnel address {hub_ip}.",
                    contains(
                        r"\b[1-9]\d* (?:packets )?received|received=[1-9]\d*",
                        "the Hub tunnel address answers",
                    ),
                    frr=f"ping -c 3 -W 1 -I {iface} {hub_ip}",
                    routeros_command=f"/ping {hub_ip} vrf=overlay count=3",
                    evidence=True,
                ),
                router_cli(
                    self.net_env,
                    edge,
                    f"Inspect the cryptokey routing table of {edge}:{iface}.",
                    all_of(
                        contains(rf"{hub_ip}/32", "the Hub tunnel address is allowed"),
                        lacks(escaped, f"{target} is missing from AllowedIPs"),
                        (
                            contains(
                                r"last-handshake=\S+",
                                "the peer has completed a handshake",
                            )
                            if native
                            else _RECENT_HANDSHAKE
                        ),
                    ),
                    frr=f"wg show {iface} allowed-ips; wg show {iface} latest-handshakes",
                    routeros_command=f"/interface wireguard peers print detail where interface={iface}",
                    evidence=True,
                ),
                router_cli(
                    self.net_env,
                    edge,
                    "Check that overlay BGP remains Established.",
                    Check(
                        "the Hub has an Established BGP session",
                        (
                            lambda o: bool(
                                re.search(
                                    rf"remote\.address={re.escape(hub_ip)}@overlay\b", o
                                )
                            )
                        )
                        if native
                        else (lambda o: _bgp_neighbor_established(o, hub_ip)),
                    ),
                    frr="vtysh -c 'show bgp summary'",
                    routeros_command="/routing bgp session print detail where established=yes",
                    evidence=True,
                ),
                router_cli(
                    self.net_env,
                    edge,
                    f"Probe the omitted prefix at {target_ip} from the corporate VRF.",
                    contains(
                        r"received=0\b|100% packet loss|Destination Host Unreachable",
                        f"traffic to {target_ip} fails",
                    ),
                    frr=f"ping -c 2 -W 1 -I {corp_vrf} {target_ip}",
                    routeros_command=f"/ping {target_ip} vrf={corp_vrf} src-address={source_ip} count=2",
                    evidence=True,
                ),
                router_cli(
                    self.net_env,
                    edge,
                    f"Probe the allowed control prefix at {control_ip} from the corporate VRF.",
                    contains(
                        r"\b[1-9]\d* (?:packets )?received|received=[1-9]\d*",
                        f"{control_ip} answers through {iface}",
                    ),
                    frr=f"ping -c 2 -W 1 -I {corp_vrf} {control_ip}",
                    routeros_command=f"/ping {control_ip} vrf={corp_vrf} src-address={source_ip} count=2",
                    evidence=True,
                ),
            ],
        )

    def _local_and_advertised_prefixes(self, spoke: str) -> tuple[list[str], list[str]]:
        spec = getattr(self.net_env, "spec", None)
        if spec is None:
            raise RuntimeError(
                "enterprise_branch net_env.spec is required to build AllowedIPs"
            )
        site = spec.sites[spoke]
        local = [lan.prefix for lan in site.lans if lan.advertise]
        advertised = list(spec.advertised_prefixes())
        return local, advertised

    def inject_fault(self, params: WireGuardAllowedIpsMisconfigParams):
        iface = params.intf_name
        edge = params.host_name
        ops = native_fault_ops(self, edge, "set_tunnel_peer_allowed_addresses")
        spoke = self._spoke_site(edge)
        hub_tun_ip = self._resolve_hub_tunnel_ip(params)
        self._hub_tunnel_ip = hub_tun_ip
        local, advertised = self._local_and_advertised_prefixes(spoke)
        allowlist = allowed_ips_for_spoke_hub_peer(
            advertised_prefixes=advertised,
            local_prefixes=local,
            hub_tunnel_ip=hub_tun_ip,
            omit=params.target_prefix,
        )
        if f"{hub_tun_ip}/32" not in allowlist:
            raise RuntimeError("Hub tunnel /32 missing from AllowedIPs allowlist")
        if params.target_prefix in allowlist.split(", "):
            raise RuntimeError(
                f"target_prefix {params.target_prefix} still present in allowlist"
            )

        peer_ops = ops or LinuxWireGuard(self.runtime, edge)
        self._original_allowed = peer_ops.tunnel_peer(iface).allowed_addresses
        peer_ops.set_tunnel_peer_allowed_addresses(iface, allowlist.split(", "))
        self.logger.info(
            f"Injected WireGuard AllowedIPs omit of {params.target_prefix} "
            f"on {edge}/{iface} (hub tunnel {hub_tun_ip} retained; BGP untouched)."
        )
        time.sleep(_ALLOWED_IPS_SETTLE_SEC)

    def verify_fault(self, params: WireGuardAllowedIpsMisconfigParams) -> dict:
        iface = params.intf_name
        edge = params.host_name
        target = str(ip_network(params.target_prefix, strict=False))
        hub_tun_ip = self._hub_tunnel_ip or self._resolve_hub_tunnel_ip(params)
        hub_tun_cidr = f"{hub_tun_ip}/32"
        # First host in the target /24 for route lookup (LAN host is typically .2).
        target_net = ip_network(params.target_prefix, strict=False)
        target_host = str(target_net.network_address + 2)
        ops = native_fault_ops(self, edge, "tunnel_peer")
        if ops is not None:
            return self._verify_native(ops, params, target, hub_tun_ip)

        entries = list(
            LinuxWireGuard(self.runtime, edge).tunnel_peer(iface).allowed_addresses
        )
        conf_omits_target = (
            target not in entries and params.target_prefix not in entries
        )
        conf_keeps_tunnel = hub_tun_cidr in entries

        handshakes = self.runtime.exec(
            edge, f"wg show {iface} latest-handshakes 2>/dev/null || true"
        ).strip()
        handshake_ok = False
        for line in handshakes.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[-1].isdigit() and int(parts[-1]) > 0:
                handshake_ok = True
                break

        bgp_sum = self.runtime.exec(
            edge, "vtysh -c 'show bgp summary' 2>/dev/null || true"
        )
        bgp_ok = _bgp_neighbor_established(bgp_sum, hub_tun_ip)

        rib = self.runtime.exec(
            edge, f"vtysh -c 'show ip route {target}' 2>/dev/null || true"
        )
        linux_route = self.runtime.exec(
            edge, f"ip route get {target_host} 2>/dev/null || true"
        ).strip()
        route_ok = (
            target in rib or params.target_prefix in rib or target_host in linux_route
        ) and iface in linux_route

        verified = (
            conf_omits_target
            and conf_keeps_tunnel
            and handshake_ok
            and bgp_ok
            # A standby tunnel carries the prefix only after the primary fails.
            and (route_ok or not self._primary_tunnel(params))
        )
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=verified,
            details={
                "host_name": edge,
                "intf_name": iface,
                "target_prefix": params.target_prefix,
                "hub_tunnel_ip": hub_tun_ip,
                "allowed_addresses": entries,
                "conf_omits_target": conf_omits_target,
                "conf_keeps_tunnel": conf_keeps_tunnel,
                "latest_handshakes": handshakes,
                "handshake_ok": handshake_ok,
                "bgp_established": bgp_ok,
                "rib": rib,
                "linux_route": linux_route,
                "route_ok": route_ok,
            },
        )

    def _verify_native(
        self,
        ops: RouterFaultOps,
        params: WireGuardAllowedIpsMisconfigParams,
        target: str,
        hub_tun_ip: str,
    ) -> dict:
        edge, iface = params.host_name, params.intf_name
        peer = ops.tunnel_peer(iface)
        conf_omits_target = target not in peer.allowed_addresses
        conf_keeps_tunnel = f"{hub_tun_ip}/32" in peer.allowed_addresses
        # Peers rekey at least every two minutes while the tunnel is healthy.
        handshake_ok = (
            peer.handshake_age_sec is not None and peer.handshake_age_sec < 180
        )
        bgp_ok = hub_tun_ip in ops.bgp_established_peers()
        route_interface = ops.route_interface(target)
        route_ok = route_interface == iface
        verified = (
            conf_omits_target
            and conf_keeps_tunnel
            and handshake_ok
            and bgp_ok
            # A standby tunnel carries the prefix only after the primary fails.
            and (route_ok or not self._primary_tunnel(params))
        )
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=verified,
            details={
                "host_name": edge,
                "intf_name": iface,
                "target_prefix": params.target_prefix,
                "hub_tunnel_ip": hub_tun_ip,
                "allowed_addresses": list(peer.allowed_addresses),
                "conf_omits_target": conf_omits_target,
                "conf_keeps_tunnel": conf_keeps_tunnel,
                "handshake_age_sec": peer.handshake_age_sec,
                "handshake_ok": handshake_ok,
                "bgp_established": bgp_ok,
                "route_interface": route_interface,
                "route_ok": route_ok,
            },
        )

    def recover_fault(self, params: WireGuardAllowedIpsMisconfigParams) -> dict:
        edge, iface = params.host_name, params.intf_name
        ops = native_fault_ops(
            self, edge, "set_tunnel_peer_allowed_addresses"
        ) or LinuxWireGuard(self.runtime, edge)
        original = getattr(self, "_original_allowed", None)
        if original is not None:
            ops.set_tunnel_peer_allowed_addresses(iface, list(original))
        ok = original is not None and tuple(
            ops.tunnel_peer(iface).allowed_addresses
        ) == tuple(original)
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=ok,
            details={"host": edge, "interface": iface},
        )
