import re

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.rca import node_resource
from nika.failures.routing_control_plane.bgp.peers import ttl_security_symmetric_peer
from nika.failures.routing_control_plane.bgp_oracle import (
    oracle_bgp_config,
    oracle_bgp_peers,
)
from nika.failures.support import oracle
from nika.failures.support.bgp import declared_ebgp, wait_for_peers
from nika.platforms import native_fault_ops, platform_fault_ops
from nika.runtime.base import RuntimeCapabilityError

GTSM_HOPS = 1


class BGPTtlSecurityMismatchParams(BaseModel):
    """Parameters for injecting a one-sided BGP TTL security setting."""

    host_name: str = Field(description="Target router host name.")


class BGPTtlSecurityMismatch(HostFailure):
    """TTL security (RFC 5082 GTSM) on one router's BGP neighbors only.

    FRR then drops every BGP packet whose TTL is below 255. Its eBGP
    peers still send with TTL 1, and iBGP packets from peers more than one
    hop away arrive below 255, so those sessions never reach Established;
    a directly connected iBGP peer still gets through. Nothing filters TCP
    179: the kernel drops the packets through the socket's minimum TTL. Native
    providers enable the platform's receive-TTL check for eBGP. See
    the AWS Direct Connect note on TTL security:
    https://docs.aws.amazon.com/directconnect/latest/UserGuide/ts-ttl-security.html
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.routing_control_plane import bgp_probes as probes

        return CustomProbes(baseline=probes.bgp_baseline, symptom=probes.bgp_some_lost)

    root_cause_name = "bgp_ttl_security_mismatch"
    root_cause_resource_match = "any"
    CONFUSABLE_WITH = ("bgp_acl_block", "bgp_md5_password_mismatch")
    description = "BGP TTL security is configured on one side of the sessions only."
    effect_protocol = "bgp"
    TAGS = ["bgp"]
    # Route-reflector ISP labs peer over iBGP, where directly connected peers
    # keep their sessions, so the router may lose none of its routes.
    required_protocols = {"igp": "ospf", "bgp_mode": "ebgp", "rpki": False}
    supported_backends = None
    native_router_operations = frozenset(
        {
            "enable_bgp_ttl_security",
            "bgp_established_peers",
            "ipv4_addresses",
            "bgp_ttl_security_enabled",
            "bgp_ttl_secured_neighbors",
            "save_config",
            "restore_config",
            "reset_bgp",
        }
    )
    Params = BGPTtlSecurityMismatchParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        # GTSM protects external sessions; prefer router0 when it has one.
        ebgp = [r for r in ctx.routers if declared_ebgp(ctx.net_env, r) is not False]
        host = ctx.router0 if ctx.router0 in ebgp else next(iter(ebgp), ctx.router0)
        return {"host_name": host}

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        from nika.failures.support.benchmark_targets import node_target_options

        return node_target_options(cls, ctx, base, node=base["host_name"])

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.failures.support.benchmark_targets import require_node_capability

        host = inject.get("host_name")
        require_node_capability(ctx, cls.root_cause_name, host, "bgp")
        if not host or declared_ebgp(ctx.net_env, host) is False:
            raise ValueError(f"{cls.root_cause_name} needs a router with eBGP sessions")

    def root_cause_resources(self, params: BGPTtlSecurityMismatchParams):
        peer = ttl_security_symmetric_peer(self.net_env, params.host_name)
        if peer is not None:
            return [node_resource(params.host_name), node_resource(peer)]
        return [node_resource(params.host_name)]

    def _established(self, host: str) -> set[str]:
        from nika.probes.routing import bgp_neighbors

        ops = native_fault_ops(self, host, "bgp_established_peers")
        if ops is not None:
            return ops.bgp_established_peers()
        peers = bgp_neighbors(self.runtime, host)
        if peers is None:
            raise RuntimeCapabilityError(f"Unreadable BGP sessions on {host!r}.")
        return {peer for peer, row in peers.items() if row["state"] == "Established"}

    def inject_fault(self, params: BGPTtlSecurityMismatchParams):
        self._healthy_peers = self._established(params.host_name)
        if not self._healthy_peers:
            raise RuntimeCapabilityError(
                "BGP TTL security needs an established session."
            )
        ops = platform_fault_ops(self, params.host_name, "enable_bgp_ttl_security")
        if not ops.supports("disable_bgp_ttl_security"):
            self._saved_config = ops.save_config()
        ops.enable_bgp_ttl_security()
        self.logger.info(
            f"Injected BGP TTL security (hops {GTSM_HOPS}) on {params.host_name}."
        )

    def verify_fault(self, params: BGPTtlSecurityMismatchParams) -> dict:
        ops = platform_fault_ops(self, params.host_name, "bgp_ttl_security_enabled")
        return build_verify_result(
            self,
            ops.bgp_ttl_security_enabled(),
            {"host": params.host_name, "profile": ops.profile},
        )

    def oracle_playbook(
        self, params: BGPTtlSecurityMismatchParams
    ) -> oracle.OraclePlaybook:
        host = params.host_name
        peers = oracle_bgp_peers(self.net_env, host)
        if not peers:
            raise RuntimeCapabilityError(f"No BGP peer declared for {host}.")
        steps = [
            oracle.router_cli(
                self.net_env,
                host,
                f"Read {host}'s receive TTL requirement for BGP.",
                oracle.contains(
                    r"^\s+(?:neighbor \S+ )?ttl-security(?: hops 1)?\s*$",
                    "the target requires GTSM receive TTL, distinguishing it from "
                    "an MD5 password or TCP port filter",
                ),
                frr=oracle.vtysh("show running-config"),
                iosxr_command="show running-config router bgp",
                evidence=True,
            ),
            oracle.router_cli(
                self.net_env,
                host,
                f"Inspect BGP session states on {host} after the reset.",
                oracle.contains(
                    r"BGP state = (?:Idle|Active|Connect|OpenSent|OpenConfirm)\b",
                    "at least one BGP session cannot establish under the TTL requirement",
                ),
                frr=oracle.vtysh("show bgp neighbors"),
                iosxr_command="show bgp neighbors",
                evidence=True,
                attempts=18,
                interval_sec=10,
            ),
        ]
        for peer in peers:
            steps.append(
                oracle.router_cli(
                    self.net_env,
                    peer,
                    f"Compare {peer}'s BGP TTL settings with {host}'s requirement.",
                    oracle.Check(
                        "the peer has BGP neighbors but no GTSM or multihop TTL "
                        "setting, proving the receive TTL requirement is one-sided",
                        lambda o: (
                            oracle_bgp_config(o)
                            and not re.search(r"ttl-security|ebgp-multihop", o)
                        ),
                    ),
                    frr=oracle.vtysh("show running-config"),
                    iosxr_command="show running-config router bgp",
                    evidence=True,
                )
            )
        return oracle.OraclePlaybook(
            finding=f"{host} requires GTSM TTL on BGP sessions whose peers do not enable it.",
            steps=steps,
        )

    def recover_fault(self, params: BGPTtlSecurityMismatchParams) -> dict:
        baseline = getattr(self, "_healthy_peers", None)
        if not baseline:
            return {"verified": False, "details": {"error": "no_healthy_baseline"}}
        ops = platform_fault_ops(self, params.host_name, "bgp_ttl_secured_neighbors")
        if ops.supports("disable_bgp_ttl_security"):
            ops.disable_bgp_ttl_security()
            restored = wait_for_peers(self._established, params.host_name, baseline)
            return {
                "verified": restored and not ops.bgp_ttl_secured_neighbors(),
                "details": {"host": params.host_name},
            }
        saved = getattr(self, "_saved_config", None)
        if saved:
            ops.restore_config(saved)
        ops.reset_bgp()
        restored = bool(saved) and wait_for_peers(
            self._established, params.host_name, baseline
        )
        return {
            "verified": restored and not ops.bgp_ttl_secured_neighbors(),
            "details": {"host": params.host_name},
        }
