import re

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.routing_control_plane.bgp_oracle import (
    oracle_bgp_config,
    oracle_bgp_peers,
)
from nika.failures.support import oracle
from nika.failures.support.bgp import (
    bgp_neighbors_by_instance,
    declared_ebgp,
    wait_for_peers,
)
from nika.failures.support.frr import frr_config_command, frr_save_config
from nika.failures.support.router_ops import native_fault_ops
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
        from nika.validation.symptom import routing_probes as probes

        return CustomProbes(baseline=probes.bgp_baseline, symptom=probes.bgp_some_lost)

    root_cause_name = "bgp_ttl_security_mismatch"
    CONFUSABLE_WITH = ("bgp_acl_block", "bgp_md5_password_mismatch")
    description = "BGP TTL security is configured on one side of the sessions only."
    effect_protocol = "bgp"
    TAGS = ["bgp"]
    # Route-reflector ISP labs peer over iBGP, where directly connected peers
    # keep their sessions, so the router may lose none of its routes.
    isp_protocol = {"igp": "ospf", "bgp_mode": "ebgp", "rpki": False}
    supported_backends = None
    native_router_operations = frozenset(
        {
            "enable_bgp_ttl_security",
            "bgp_established_peers",
            "ipv4_addresses",
            "bgp_ttl_security_enabled",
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
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.failures.support.benchmark_targets import require_node_capability

        host = inject.get("host_name")
        require_node_capability(ctx, cls.root_cause_name, host, "bgp")
        if not host or declared_ebgp(ctx.net_env, host) is False:
            raise ValueError(f"{cls.root_cause_name} needs a router with eBGP sessions")

    def _neighbors(self, host: str) -> dict[str, list[str]]:
        return bgp_neighbors_by_instance(
            self.runtime.exec(host, "vtysh -c 'show running-config' 2>/dev/null")
        )

    def _apply(self, host: str, *, enable: bool) -> None:
        prefix = "" if enable else "no "
        for block, neighbors in self._neighbors(host).items():
            self.runtime.exec(
                host,
                frr_config_command(
                    block,
                    *(
                        f"{prefix}neighbor {neighbor} ttl-security hops {GTSM_HOPS}"
                        for neighbor in neighbors
                    ),
                ),
            )
        frr_save_config(self.runtime, host)
        # Sessions that are already up keep running until they reset.
        self.runtime.exec(
            host,
            "vtysh -c 'clear bgp *' -c 'clear bgp vrf all *' >/dev/null 2>&1",
        )

    def _secured(self, host: str) -> tuple[list[str], list[str]]:
        config = self.runtime.exec(host, "vtysh -c 'show running-config' 2>/dev/null")
        neighbors = sorted(
            {n for group in bgp_neighbors_by_instance(config).values() for n in group}
        )
        secured = sorted(
            set(
                re.findall(
                    rf"^\s+neighbor (\S+) ttl-security hops {GTSM_HOPS}$", config, re.M
                )
            )
        )
        return neighbors, secured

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
        ops = native_fault_ops(self, params.host_name, "enable_bgp_ttl_security")
        if ops is not None:
            self._saved_config = ops.save_config()
            ops.enable_bgp_ttl_security()
            return
        if not self._neighbors(params.host_name):
            raise RuntimeCapabilityError(
                f"{type(self).__name__}: {params.host_name!r} has no BGP neighbors."
            )
        self._apply(params.host_name, enable=True)
        self.logger.info(
            f"Injected BGP TTL security (hops {GTSM_HOPS}) on {params.host_name}."
        )

    def verify_fault(self, params: BGPTtlSecurityMismatchParams) -> dict:
        ops = native_fault_ops(self, params.host_name, "bgp_ttl_security_enabled")
        if ops is not None:
            return build_verify_result(
                self,
                ops.bgp_ttl_security_enabled(),
                {"host": params.host_name, "profile": ops.profile},
            )
        neighbors, secured = self._secured(params.host_name)
        return build_verify_result(
            self,
            bool(neighbors) and set(neighbors) <= set(secured),
            {
                "host": params.host_name,
                "neighbors": neighbors,
                "ttl_security": secured,
            },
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
        ops = native_fault_ops(self, params.host_name, "restore_config")
        if ops is not None:
            saved = getattr(self, "_saved_config", None)
            if saved:
                ops.restore_config(saved)
            reset = native_fault_ops(self, params.host_name, "reset_bgp")
            if reset is not None:
                reset.reset_bgp()
            restored = bool(saved) and wait_for_peers(
                self._established, params.host_name, baseline
            )
            return {
                "verified": restored and not ops.bgp_ttl_security_enabled(),
                "details": {"host": params.host_name},
            }
        self._apply(params.host_name, enable=False)
        restored = wait_for_peers(self._established, params.host_name, baseline)
        neighbors, secured = self._secured(params.host_name)
        return {
            "verified": restored and not secured,
            "details": {"host": params.host_name, "neighbors": neighbors},
        }
