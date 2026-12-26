"""Site Edge WireGuard peer identity and AllowedIPs misconfigurations."""

from __future__ import annotations

import re
import time
from ipaddress import ip_network
from typing import Any, Literal

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    Failure,
    FailureDomain,
    build_verify_result,
)
from nika.failures.forwarding_encapsulation_policy.wireguard_helpers import (
    _ALLOWED_IPS_SETTLE_SEC,
    _RECENT_HANDSHAKE,
    _SETTLE_SEC,
    WRONG_HUB_PEER_PUBLIC_KEY,
    _bgp_neighbor_established,
    _draw_hq_peer_target,
    _hq_peer_targets,
    _prefer_hq_server_prefix,
    _spoke_site_from_edge,
    _validate_hq_peer_target,
    allowed_ips_for_spoke_hub_peer,
    peer_key_oracle_playbook,
)
from nika.failures.rca import interface_resource
from nika.failures.support.benchmark_targets import replace
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    all_of,
    contains,
    lacks,
    router_cli,
)
from nika.failures.support.wireguard import LinuxWireGuard
from nika.net_env.capabilities import require_branch_overlay
from nika.platforms.fault_ops import (
    RouterFaultOps,
    native_fault_ops,
    native_router_profile,
)
from nika.utils.polling import wait_until

__all__ = [
    "WRONG_HUB_PEER_PUBLIC_KEY",
    "WireGuardAllowedIpsMisconfigParams",
    "WireGuardAllowedIpsMisconfiguration",
    "WireGuardPeerKeyMisconfigParams",
    "WireGuardPeerKeyMisconfiguration",
    "allowed_ips_for_spoke_hub_peer",
]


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


class WireGuardPeerKeyMisconfiguration(Failure):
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

    @staticmethod
    def custom_probes() -> CustomProbes:
        return CustomProbes(
            baseline=lambda f, p: (
                require_branch_overlay(f.net_env)
                .symptom_probes()
                .peer_key_baseline(f, p)
            ),
            symptom=lambda f, p: (
                require_branch_overlay(f.net_env)
                .symptom_probes()
                .peer_key_unreachable(f, p)
            ),
        )

    root_cause_name = "wireguard_peer_key_misconfiguration"
    root_cause_owner = "interface"
    description = "WireGuard peer public key is incorrect."
    TAGS = ["vpn"]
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
    supported_backends = ("kathara",)

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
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
            branch = require_branch_overlay(ctx.net_env)
            eligible = {
                (branch.edge_name_for(t.spoke), t.spoke_iface)
                for t in branch.built_tunnels
                if t.spoke in branch.spec.branch_names()
            }
            if (inject.get("host_name"), inject.get("intf_name")) not in eligible:
                raise ValueError("Interface scope requires a branch WireGuard tunnel")
        else:
            _validate_hq_peer_target(ctx, cls.root_cause_name, inject)

    @classmethod
    def coordinate_benchmark_inject(cls, ctx, params_by_failure):
        branch = ctx.net_env.branch_overlay_capability()
        targets = branch.wireguard_failover_targets() if branch is not None else []
        if not targets:
            raise ValueError("No independent standby tunnel and primary WAN targets")
        edge, iface, host, intf = ctx.rng.choice(targets)
        params_by_failure[cls.root_cause_name] = {
            "host_name": edge,
            "intf_name": iface,
            "scope": "interface",
        }
        params_by_failure["link_down"] = {"host_name": host, "intf_name": intf}
        return params_by_failure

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

    def target_tunnels(self, params: WireGuardPeerKeyMisconfigParams) -> list[Any]:
        return [
            t
            for t in self._spoke_tunnels(params.host_name)
            if params.scope == "branch" or t.spoke_iface == params.intf_name
        ]

    _target_tunnels = target_tunnels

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
        return peer_key_oracle_playbook(
            self.net_env,
            params.host_name,
            params.intf_name,
            self._target_tunnels(params),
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
            self,
            all_ok,
            {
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
            self,
            all_ok,
            {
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
        if ok and expected:
            from nika.probes.routing import frr_bgp_established_peers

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
        return build_verify_result(self, ok, {"host": edge})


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


class WireGuardAllowedIpsMisconfiguration(Failure):
    """Omit one remote business prefix from Site Edge Hub-peer AllowedIPs.

    Handshake and overlay BGP over the tunnel stay up and FRR still installs the
    route, but WireGuard cryptokey routing drops packets to the omitted prefix.
    """

    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "path_ping"
    symptom_class = "unreachable"
    root_cause_name = "wireguard_allowed_ips_misconfiguration"
    root_cause_owner = "interface"
    description = "WireGuard AllowedIPs omits a required remote prefix."
    TAGS = ["vpn"]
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
    supported_backends = ("kathara",)

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._hub_tunnel_ip: str | None = None

    @classmethod
    def benchmark_inject_params(cls, ctx):
        edge, iface = _draw_hq_peer_target(ctx)
        spoke = _spoke_site_from_edge(edge)
        target_prefix = _prefer_hq_server_prefix(
            require_branch_overlay(ctx.net_env).remote_prefixes_for_spoke(spoke)
        )
        if not target_prefix:
            raise ValueError(
                f"No remote advertised prefixes for spoke {spoke!r} "
                f"(topo_size={ctx.topo_size!r})"
            )
        return {"host_name": edge, "intf_name": iface, "target_prefix": target_prefix}

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        branch = require_branch_overlay(ctx.net_env)
        rows = []
        for node, intf in _hq_peer_targets(ctx.net_env, ctx.scenario):
            prefix = _prefer_hq_server_prefix(
                branch.remote_prefixes_for_spoke(_spoke_site_from_edge(node))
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
            remotes = require_branch_overlay(ctx.net_env).remote_prefixes_for_spoke(
                spoke
            )
            if target_prefix not in remotes:
                raise ValueError(
                    f"{cls.root_cause_name} target_prefix="
                    f"{target_prefix!r} is not a remote advertised prefix for "
                    f"{spoke!r} (topo_size={ctx.topo_size!r}); remotes: {remotes}"
                )

    def root_cause_resources(self, params: WireGuardAllowedIpsMisconfigParams):
        return [interface_resource(params.host_name, params.intf_name)]

    def _spoke_site(self, edge_name: str) -> str:
        return _spoke_site_from_edge(edge_name)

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
        branch = require_branch_overlay(self.net_env)
        for site in branch.spec.sites.values():
            for lan in site.lans:
                if lan.prefix == prefix:
                    return str(branch.lan_host_ip(site.site_id, lan.role).ip)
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
        branch = require_branch_overlay(self.net_env)
        corp_vrf = branch.vrf_name("corp")
        source_ip = str(branch.lan_edge_ip(branch.spec.sites[spoke].site_id, "corp").ip)
        control = next(
            p
            for p in branch.remote_prefixes_for_spoke(spoke)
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
                "branch overlay net_env.spec is required to build AllowedIPs"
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
            and route_ok
        )
        return build_verify_result(
            self,
            verified,
            {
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
            and route_ok
        )
        return build_verify_result(
            self,
            verified,
            {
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
        return build_verify_result(self, ok, {"host": edge, "interface": iface})
