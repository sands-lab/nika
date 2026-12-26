import json
import re
import shlex

from pydantic import BaseModel, Field

from nika.failures.base import Failure, FailureDomain, build_verify_result
from nika.failures.rca import node_resource
from nika.failures.support import oracle
from nika.failures.support.benchmark_targets import loaded_inventory
from nika.failures.support.bgp import (
    apply_export_policy,
    profile_leaker,
    require_kathara,
    session_ip,
)
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.polling import wait_until

# Operator-style name for the customer prefix the misapplied policy matches.
RTBH_PREFIX_LIST = "CUSTOMER-PREFIXES"


class BGPBlackholeCommunityLeakParams(BaseModel):
    """Parameters for injecting a BGP blackhole community leak fault."""

    host_name: str = Field(
        description="Target router host name for the export-policy fault."
    )
    symptom_host: str | None = Field(
        default=None,
        description="Optional data-plane observer for symptom/verify probes.",
    )
    probe_dst_ip: str | None = Field(
        default=None,
        description="Optional ping destination for symptom/verify probes.",
    )
    peer_host: str | None = Field(
        default=None,
        description="Optional peer/stub host near the leaker.",
    )


class BGPBlackholeCommunityLeak(Failure):
    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "path_ping"
    symptom_class = "unreachable"
    root_cause_name = "bgp_blackhole_community_leak"
    description = "A provider blackhole BGP community is leaked on export."
    TAGS = ["bgp", "isp", "ebgp", "rtbh"]
    required_scenario_capabilities = frozenset({"bgp_rtbh"})

    Params = BGPBlackholeCommunityLeakParams

    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        from nika.net_env.capabilities import require_isp_bgp

        return require_isp_bgp(ctx.net_env).blackhole_target(ctx)

    @classmethod
    def enrich_benchmark_symptom_params(cls, ctx, params):
        if params.get("symptom_host") and params.get("probe_dst_ip"):
            return
        router = params.get("host_name")
        isp = ctx.net_env.isp_bgp_capability()
        if not router or isp is None:
            return
        for key, value in isp.rtbh_symptom_targets(router).items():
            params.setdefault(key, value)

    @classmethod
    def routing_validation_handler(cls):
        from ipaddress import IPv4Network

        from nika.net_env.experiment_spec import RoutingFailureCheck
        from nika.net_env.routing_checks import (
            FailureCheckHandler,
            already_checked,
            fault_contract,
        )

        def _build(design, case, ctx):
            failure, params = case["failure"], case["inject"]
            if already_checked(ctx, failure, params):
                return None
            info, healthy = design.env.bgp_plan.inventory, design.healthy
            route_map, prefix, community = (
                info["leaker_outbound_route_map"],
                info["target_prefix"],
                info["blackhole_community"],
            )
            old = f"route-map {route_map} permit 10"
            new = (
                f"ip prefix-list {RTBH_PREFIX_LIST} seq 5 permit {prefix} le 24\n"
                f"route-map {route_map} permit 5\n"
                f" match ip address prefix-list {RTBH_PREFIX_LIST}\n"
                f" set community {community} additive\n!\n" + old
            )
            failed = tuple(
                i.id for i in healthy.intents if i.id.startswith("rtbh.provider.")
            )
            unconstrained = tuple(
                i.id
                for i in healthy.intents
                if i.id.startswith("business.")
                and any(
                    entity is not None
                    and entity.address is not None
                    and IPv4Network(entity.address).subnet_of(IPv4Network(prefix))
                    for entity in (i.source, i.destination)
                )
            )
            return RoutingFailureCheck(
                name="benchmark-rtbh-community",
                failure=failure,
                params=params,
                restore_nodes=(info["leaker_device"],),
                expected_failed_ids=failed,
                unconstrained_ids=unconstrained,
                requirements=fault_contract(
                    healthy, failed, unconstrained, invert=True
                ),
                static_edits={info["leaker_device"]: (old, new)},
            )

        return FailureCheckHandler(build=_build)

    symptom_desc = (
        "Reachability to a legitimately originated business prefix is lost while "
        "BGP sessions remain up."
    )

    def root_cause_resources(self, params: BGPBlackholeCommunityLeakParams):
        bgp = self._rtbh_bgp_inventory()
        return [node_resource(profile_leaker(self, bgp, params.host_name))]

    def _rtbh_bgp_inventory(self) -> dict:
        bgp = loaded_inventory(self.net_env).get("bgp")
        if not isinstance(bgp, dict) or not bgp.get("rtbh"):
            raise RuntimeCapabilityError(
                f"{type(self).__name__} requires a named eBGP RTBH scenario."
            )
        return bgp

    def inject_fault(self, params: BGPBlackholeCommunityLeakParams):
        require_kathara(self, "inject_fault")
        bgp = self._rtbh_bgp_inventory()
        leaker = profile_leaker(self, bgp, params.host_name)
        target_prefix = str(bgp.get("target_prefix") or "")
        community = str(bgp.get("blackhole_community") or "")
        route_map = str(bgp.get("leaker_outbound_route_map") or "")
        neighbor_ip = str(bgp.get("leaker_to_rtbh_neighbor_ip") or "")
        if not target_prefix or not community or not route_map or not neighbor_ip:
            raise RuntimeCapabilityError(
                f"{type(self).__name__} missing RTBH inventory fields."
            )
        apply_export_policy(
            self.runtime,
            leaker,
            neighbor_ip,
            f"ip prefix-list {RTBH_PREFIX_LIST} seq 5 permit {target_prefix} le 24",
            f"route-map {route_map} permit 5",
            f"match ip address prefix-list {RTBH_PREFIX_LIST}",
            f"set community {community} additive",
        )
        provider = str(bgp.get("rtbh_provider_device") or "")
        if provider:
            wait_until(
                lambda: self._community_present(provider, target_prefix, community),
                60,
            )
        self.logger.info(
            f"Injected BGP blackhole community leak on {leaker} toward "
            f"{neighbor_ip} for {target_prefix} (community {community})."
        )

    def _bgp_sessions_established(self, devices: list[str]) -> bool:
        from nika.probes.routing import frr_bgp_established_peers

        return all(
            frr_bgp_established_peers(
                self.runtime.exec(
                    device, "vtysh -c 'show bgp summary json' 2>/dev/null || true"
                )
            )
            for device in devices
        )

    def _origin_preserved(
        self,
        *,
        leaker: str,
        origin_device: str,
        target_prefix: str,
        origin_asn: int,
    ) -> bool:
        origin_cfg = self.runtime.exec(
            origin_device, "vtysh -c 'show running-config' 2>/dev/null"
        )
        if f"network {target_prefix}" not in origin_cfg:
            return False
        leaker_bgp = self.runtime.exec(
            leaker,
            f"vtysh -c 'show bgp ipv4 unicast {target_prefix}' 2>/dev/null || true",
        )
        if "Network not in table" in leaker_bgp:
            return False
        if str(origin_asn) not in leaker_bgp:
            return False
        leaker_cfg = self.runtime.exec(
            leaker, "vtysh -c 'show running-config' 2>/dev/null"
        )
        if f"network {target_prefix}" in leaker_cfg:
            return False
        if f"ip route {target_prefix}" in leaker_cfg and "Null0" in leaker_cfg:
            return False
        return True

    def _community_present(
        self, provider: str, target_prefix: str, community: str
    ) -> bool:
        out = self.runtime.exec(
            provider,
            f"vtysh -c 'show bgp ipv4 unicast {target_prefix}' 2>/dev/null || true",
        )
        if "Network not in table" in out:
            return False
        return community in out

    def _rtbh_forwarding_active(
        self, provider: str, target_prefix: str, discard_nh: str
    ) -> bool:
        output = self.runtime.exec(
            provider,
            f"ip -j -4 route show exact {shlex.quote(target_prefix)} 2>/dev/null || true",
        )
        try:
            routes = json.loads(output)
        except (ValueError, TypeError):
            return False
        if not isinstance(routes, list):
            return False
        # An inactive RIB next hop is not forwarding state. FRR installs a
        # resolved Null0 route as a kernel blackhole for the target prefix.
        return any(
            isinstance(route, dict)
            and route.get("dst") == target_prefix
            and route.get("type") == "blackhole"
            for route in routes
        )

    def verify_fault(self, params: BGPBlackholeCommunityLeakParams) -> dict:
        require_kathara(self, "verify_fault")
        bgp = self._rtbh_bgp_inventory()
        leaker = profile_leaker(self, bgp, params.host_name)
        origin_device = str(bgp.get("legitimate_origin_device") or "")
        provider = str(bgp.get("rtbh_provider_device") or "")
        target_prefix = str(bgp.get("target_prefix") or "")
        community = str(bgp.get("blackhole_community") or "")
        ping_addr = params.probe_dst_ip or str(bgp.get("target_ping_address") or "")
        observer = params.symptom_host or str(bgp.get("data_plane_observer_host") or "")
        discard_nh = str(bgp.get("discard_next_hop") or "")
        origin_asn = int(bgp.get("legitimate_origin_asn") or 0)

        origin_ok = self._origin_preserved(
            leaker=leaker,
            origin_device=origin_device,
            target_prefix=target_prefix,
            origin_asn=origin_asn,
        )
        community_ok = self._community_present(provider, target_prefix, community)
        rtbh_ok = self._rtbh_forwarding_active(provider, target_prefix, discard_nh)
        # Data-plane impact is a symptom; src/nika/validation/symptom probes it.
        sessions_ok = self._bgp_sessions_established(
            [d for d in (leaker, origin_device, provider) if d]
        )

        verified = origin_ok and community_ok and rtbh_ok and sessions_ok
        return build_verify_result(
            self,
            verified,
            {
                "host": params.host_name,
                "leaker_device": leaker,
                "legitimate_origin_device": origin_device,
                "rtbh_provider_device": provider,
                "target_prefix": target_prefix,
                "blackhole_community": community,
                "observer": observer,
                "dst_ip": ping_addr,
                "origin_preserved": origin_ok,
                "community_present": community_ok,
                "rtbh_forwarding_active": rtbh_ok,
                "sessions_ok": sessions_ok,
            },
        )

    def oracle_playbook(
        self, params: BGPBlackholeCommunityLeakParams
    ) -> oracle.OraclePlaybook:
        bgp = self._rtbh_bgp_inventory()
        leaker = profile_leaker(self, bgp, params.host_name)
        provider = str(bgp.get("rtbh_provider_device") or "")
        prefix = str(bgp.get("target_prefix") or "")
        community = str(bgp.get("blackhole_community") or "")
        route_map = str(bgp.get("leaker_outbound_route_map") or "")
        observer = params.symptom_host or str(bgp.get("data_plane_observer_host") or "")
        dst = params.probe_dst_ip or str(bgp.get("target_ping_address") or "")
        leaker_ip = session_ip(bgp, provider, leaker)
        return oracle.OraclePlaybook(
            finding=(
                f"{leaker}'s outbound route-map {route_map} tags {prefix} with the "
                f"provider blackhole community {community}, so {provider} "
                "discards traffic to that prefix."
            ),
            steps=[
                oracle.ping(
                    observer,
                    dst,
                    f"Confirm {observer} cannot reach {dst} in {prefix}.",
                    # A router refuses locally sourced packets toward its own
                    # blackhole route with EINVAL.
                    oracle.contains(
                        r"100% packet loss|unreachable|0 received|Invalid argument",
                        "every probe is lost",
                    ),
                ),
                oracle.shell(
                    provider,
                    oracle.vtysh(f"show bgp ipv4 unicast {prefix}"),
                    f"Inspect the BGP paths for {prefix} on {provider}.",
                    oracle.contains(
                        rf"from (?:\S+\()?{re.escape(leaker_ip)}\)? [^\n]*\n"
                        rf"[^\n]*\bbest\b"
                        rf"[^\n]*\n\s+Community:[^\n]*\b{re.escape(community)}\b",
                        f"the best path is learned from {leaker} ({leaker_ip}) "
                        f"and carries community {community}",
                    ),
                    evidence=True,
                ),
                oracle.shell(
                    provider,
                    f"{oracle.vtysh(f'show ip route {prefix}')}; ip route get {dst} 2>&1",
                    f"Check how {provider} forwards {prefix}.",
                    oracle.contains(
                        r"\bblackhole\b",
                        "traffic to the prefix is discarded",
                    ),
                ),
                oracle.shell(
                    leaker,
                    oracle.vtysh(f"show bgp ipv4 unicast {prefix}"),
                    f"Check whether {leaker} received {prefix} already tagged.",
                    oracle.all_of(
                        oracle.contains(
                            r"Paths: \(\d+ available", f"{leaker} holds {prefix}"
                        ),
                        oracle.lacks(
                            rf"Community:[^\n]*\b{re.escape(community)}\b",
                            f"the path {leaker} received has no {community}",
                        ),
                    ),
                    evidence=True,
                ),
                oracle.shell(
                    leaker,
                    oracle.vtysh("show running-config")
                    + f" | grep -E '^route-map {route_map} |^ (match|set) |"
                    "^ip prefix-list |route-map .* out$'",
                    f"Inspect {leaker}'s export policy toward {provider}.",
                    oracle.contains(
                        rf"^route-map {re.escape(route_map)} permit \d+\n"
                        rf"(?: match [^\n]*\n)* set community [^\n]*"
                        rf"\b{re.escape(community)}\b",
                        f"route-map {route_map} sets {community} on export",
                    ),
                    evidence=True,
                ),
            ],
        )

    def recover_fault(self, params: BGPBlackholeCommunityLeakParams) -> dict:
        require_kathara(self, "recover_fault")
        bgp = self._rtbh_bgp_inventory()
        leaker = profile_leaker(self, bgp, params.host_name)
        route_map = str(bgp.get("leaker_outbound_route_map") or "")
        neighbor_ip = str(bgp.get("leaker_to_rtbh_neighbor_ip") or "")
        target_prefix = str(bgp.get("target_prefix") or "")
        community = str(bgp.get("blackhole_community") or "")
        provider = str(bgp.get("rtbh_provider_device") or "")
        ping_addr = params.probe_dst_ip or str(bgp.get("target_ping_address") or "")
        observer = params.symptom_host or str(bgp.get("data_plane_observer_host") or "")
        discard_nh = str(bgp.get("discard_next_hop") or "")

        apply_export_policy(
            self.runtime,
            leaker,
            neighbor_ip,
            f"no route-map {route_map} permit 5",
            f"no ip prefix-list {RTBH_PREFIX_LIST} seq 5",
        )
        state = {"community_gone": False, "rtbh_cleared": False, "dataplane_ok": False}

        def withdrawn() -> bool:
            # Read every condition on each poll and keep the last reading.
            state["community_gone"] = not self._community_present(
                provider, target_prefix, community
            )
            state["rtbh_cleared"] = not self._rtbh_forwarding_active(
                provider, target_prefix, discard_nh
            )
            state["dataplane_ok"] = bool(
                state["community_gone"]
                and state["rtbh_cleared"]
                and self.runtime.ping_ok(observer, ping_addr, count=3)
            )
            return state["dataplane_ok"]

        wait_until(withdrawn, 60, interval_s=3)
        community_gone = state["community_gone"]
        rtbh_cleared = state["rtbh_cleared"]
        dataplane_ok = state["dataplane_ok"]
        sessions_ok = self._bgp_sessions_established([leaker, provider])

        ok = community_gone and rtbh_cleared and dataplane_ok and sessions_ok
        details = {
            "host": params.host_name,
            "leaker_device": leaker,
            "observer": observer,
            "dst_ip": ping_addr,
            "community_gone": community_gone,
            "rtbh_cleared": rtbh_cleared,
            "dataplane_ok": dataplane_ok,
            "sessions_ok": sessions_ok,
        }
        self.logger.info(
            f"recover_fault bgp_blackhole_community_leak: ok={ok} {details}"
        )
        return {"verified": ok, "details": details}
