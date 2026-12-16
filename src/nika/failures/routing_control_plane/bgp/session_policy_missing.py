import ipaddress
import re

from pydantic import BaseModel, Field

from nika.failures.base import CustomProbes, Failure, FailureDomain, build_verify_result
from nika.failures.rca import node_resource
from nika.failures.support import oracle
from nika.failures.support.benchmark_targets import (
    NoValidTargetError,
    attached_end_hosts,
    choice,
    loaded_inventory,
)
from nika.failures.support.bgp import declared_ebgp
from nika.failures.support.polling import wait_until
from nika.failures.support.router_ops import (
    RouterFaultOps,
    native_fault_ops,
    native_router_profile,
)
from nika.runtime.base import RuntimeCapabilityError


class BGPSessionPolicyMissingParams(BaseModel):
    """Parameters for leaving a native router's eBGP sessions without a policy."""

    host_name: str = Field(description="Target IOS XR or RouterOS router.")
    peer: ipaddress.IPv4Address | None = Field(
        default=None, description="Target eBGP peer address; defaults to all sessions."
    )


class BGPSessionPolicyMissing(Failure):
    """The router's eBGP sessions have no route policy it can apply.

    On IOS XR, eBGP neighbors lose their ``route-policy`` and XR applies its
    RFC 8212 default, which drops every route in both directions. On
    RouterOS, the BGP connections name filter chains that no rule defines,
    and RouterOS rejects every route such a chain sees. The sessions stay
    Established in both cases. See RFC 8212:
    https://www.rfc-editor.org/rfc/rfc8212
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.validation.symptom import bgp_route_probes as probes

        return CustomProbes(
            baseline=probes.session_policy_baseline,
            symptom=probes.session_policy_drops_routes,
        )

    root_cause_name = "bgp_session_policy_missing"
    root_cause_owner = "node_or_interface"

    CONFUSABLE_WITH = (
        "bgp_address_family_not_activated",
        "bgp_prefix_list_length_mismatch",
        "bgp_route_leak",
    )
    description = (
        "BGP sessions have no usable route policy, so the router drops their routes."
    )
    effect_protocol = "bgp"
    TAGS = ["bgp"]
    # ISP routers also reach each other's hosts over the IGP, where the missing
    # policy changes no path.
    COMPATIBLE_COLUMNS = frozenset({"dc_clos", "enterprise_branch"})
    supported_backends = ("kathara",)
    native_router_operations = frozenset(
        {
            "drop_bgp_session_policy",
            "bgp_session_policy_dropped",
            "bgp_established_peers",
            "bgp_accepted_prefix_count",
            "remote_bgp_prefixes",
            "save_config",
            "restore_config",
            "restore_bgp_session_policy",
        }
    )
    Params = BGPSessionPolicyMissingParams

    @classmethod
    def is_compatible(cls, target, device_profile=None, *, backend=None):
        # FRR runs without ebgp-requires-policy in the current environments.
        from nika.failures.support.router_ops import router_platform_has_provider

        return (
            device_profile is not None
            and router_platform_has_provider(device_profile)
            and cls.runs_on_device_profile(device_profile)
            and super().is_compatible(target, device_profile, backend=backend)
        )

    @classmethod
    def benchmark_inject_params(cls, ctx):
        native = [
            router
            for router in ctx.routers
            if native_router_profile(ctx.net_env, router)
            and declared_ebgp(ctx.net_env, router)
            and attached_end_hosts(ctx.net_env, router)
        ]
        if not native:
            raise NoValidTargetError(
                f"{cls.root_cause_name} needs a native eBGP router with end hosts."
            )
        return {"host_name": choice(ctx.rng, native, ctx.router0)}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        host = inject.get("host_name")
        # The defaults that turn a missing policy into dropped routes are the
        # native platform's; FRR here runs without ``ebgp-requires-policy``.
        if not host or not native_router_profile(ctx.net_env, host):
            raise ValueError(f"{cls.root_cause_name} needs a native router target")
        if not declared_ebgp(ctx.net_env, host):
            raise ValueError(f"{cls.root_cause_name} needs a router with eBGP sessions")
        if not attached_end_hosts(ctx.net_env, host):
            raise ValueError(f"{cls.root_cause_name} needs a router with end hosts")

    @staticmethod
    def session_interfaces(net_env, host: str) -> dict[str, str | None]:
        """Declared eBGP peers and their physical or overlay interfaces, when present."""
        from nika.net_env.native_routers import router_sketches
        from nika.net_env.utils.frr_sketch import parse_frr, parse_startup

        bgp = loaded_inventory(net_env).get("bgp") or {}
        declared: dict[str, str | None] = {
            session["remote_ip"]: None
            for session in bgp.get("sessions", ())
            if session.get("local_device") == host
            and session.get("session_type") == "ebgp"
        }
        declared.update(
            {
                peer.remote_address: peer.interface
                for peer in net_env.bgp_import_peers()
                if peer.node == host
            }
        )
        if declared:
            return declared
        sketch = router_sketches(net_env).get(host)
        if sketch is None:
            return {}
        bgp, _, _ = parse_frr(sketch[0], host)
        if not bgp:
            return {}
        interfaces = parse_startup(sketch[1]).interfaces
        return {
            peer: next(
                (
                    name
                    for name, address in interfaces
                    if ipaddress.ip_address(peer)
                    in ipaddress.ip_interface(address).network
                ),
                None,
            )
            for peer, remote_as in bgp.neighbors.items()
            if remote_as != bgp.asn
        }

    def root_cause_resources(self, params: BGPSessionPolicyMissingParams):
        from nika.failures.rca.inventory import interface_on

        if params.peer is not None:
            intf = self.session_interfaces(self.net_env, params.host_name).get(
                str(params.peer)
            )
            if intf is not None:
                return [interface_on(self.net_env, params.host_name, intf)]
        return [node_resource(params.host_name)]

    def _native(self, host: str, operation: str) -> RouterFaultOps:
        ops = native_fault_ops(self, host, operation)
        if ops is None:
            raise RuntimeCapabilityError(
                f"{type(self).__name__} needs an IOS XR or RouterOS router; "
                f"{host!r} is not one."
            )
        return ops

    def inject_fault(self, params: BGPSessionPolicyMissingParams):
        host = params.host_name
        ops = self._native(host, "drop_bgp_session_policy")
        self._saved_config = ops.save_config()
        self._healthy_peers = ops.bgp_established_peers()
        self._healthy_routes = set(ops.remote_bgp_prefixes())
        peer = str(params.peer) if params.peer is not None else None
        if peer is not None:
            self._healthy_peers &= {peer}
        if not self._healthy_peers:
            raise RuntimeCapabilityError(
                "BGP session policy needs an established session."
            )
        ops.drop_bgp_session_policy(peer)
        self.logger.info(f"Dropped eBGP session policies on {params.host_name}.")

    def verify_fault(self, params: BGPSessionPolicyMissingParams) -> dict:
        host = params.host_name
        ops = self._native(host, "bgp_session_policy_dropped")
        return build_verify_result(
            self,
            ops.bgp_session_policy_dropped(str(params.peer) if params.peer else None),
            {
                "host": params.host_name,
                "profile": ops.profile,
                "peer": str(params.peer) if params.peer else None,
            },
        )

    def oracle_playbook(
        self, params: BGPSessionPolicyMissingParams
    ) -> oracle.OraclePlaybook:
        host = params.host_name
        profile = native_router_profile(self.net_env, host)
        peer = str(params.peer) if params.peer else None
        if profile == "iosxr":
            check = oracle.Check(
                "an Established eBGP session has the missing-policy marker (!), "
                "distinguishing policy rejection from a failed BGP transport",
                lambda o: bool(
                    re.search(
                        rf"^{re.escape(peer) if peer else r'\d+\.\d+\.\d+\.\d+'}\s+.*\s\d+!\s*$",
                        o,
                        re.M,
                    )
                ),
            )
        elif profile == "routeros":
            check = oracle.contains(
                r"^undefined-bgp-policies=\d*[1-9]\d*\s*$",
                "an Established eBGP session names undefined input and output chains, "
                "distinguishing missing policy from session loss or defined rejection",
            )
        else:
            raise RuntimeCapabilityError(f"No native BGP policy evidence on {host}.")
        return oracle.OraclePlaybook(
            finding=f"{host}'s Established BGP sessions have no usable route policy.",
            steps=[
                oracle.router_cli(
                    self.net_env,
                    host,
                    f"Inspect {host}'s BGP policy bindings and session state.",
                    check,
                    frr=oracle.vtysh("show bgp summary"),
                    iosxr_command="show bgp ipv4 unicast summary",
                    routeros_command=(
                        ":local missing 0; "
                        ":foreach s in=[/routing bgp session find where established=yes"
                        + (f' remote.address="{peer}"' if peer else "")
                        + "] do={ "
                        ":local inChain [/routing bgp session get $s input.filter]; "
                        ":local outChain [/routing bgp session get $s output.filter-chain]; "
                        ":if (([/routing bgp session get $s remote.as] != "
                        "[/routing bgp session get $s local.as]) && "
                        "([:len $inChain] > 0) && ([:len $outChain] > 0) && "
                        "([/routing filter rule print count-only where chain=$inChain] = 0) && "
                        "([/routing filter rule print count-only where chain=$outChain] = 0)) "
                        "do={ :set missing ($missing + 1) } }; "
                        ':put ("undefined-bgp-policies=" . $missing)'
                    ),
                    evidence=True,
                    attempts=12,
                    interval_sec=10,
                ),
                oracle.router_cli(
                    self.net_env,
                    host,
                    f"Read {host}'s configured BGP neighbors and policies.",
                    frr=oracle.vtysh("show running-config"),
                    iosxr_command="show running-config router bgp",
                    routeros_command="/routing/bgp/connection/print terse",
                ),
            ],
        )

    def recover_fault(self, params: BGPSessionPolicyMissingParams) -> dict:
        host = params.host_name
        ops = self._native(host, "restore_config")
        saved = getattr(self, "_saved_config", None)
        peers = getattr(self, "_healthy_peers", None)
        routes = getattr(self, "_healthy_routes", None)
        if not saved or not peers or routes is None:
            return {"verified": False, "details": {"error": "no_healthy_baseline"}}
        policy_restored = True
        peer = str(params.peer) if params.peer else None
        if peer is None:
            ops.restore_config(saved)
        else:
            policy_restored = ops.restore_bgp_session_policy(saved, peer)
        restored = wait_until(
            lambda: (
                peers <= ops.bgp_established_peers()
                and routes <= set(ops.remote_bgp_prefixes())
            ),
            180,
            interval_s=3,
        )
        dropped = ops.bgp_session_policy_dropped(peer)
        return {
            "verified": policy_restored and restored and not dropped,
            "details": {"host": params.host_name, "policy_dropped": dropped},
        }
