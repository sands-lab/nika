import json
import re
import shlex
from abc import ABC, abstractmethod

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.forwarding_encapsulation_policy.acl_helpers import (
    _frr_bgp_all_down,
    _gateway_probe,
    _nft_drops,
    _nft_table_rule,
    _NftAcl,
    _probe_path,
    _routeros_ospf_drop_applied,
    _srl_bgp_all_down,
    _srl_cpm_drop,
    _srl_cpm_drop_179,
    _tcp_still_works,
    _xr_ospf_drop_applied,
    _xr_ospf_no_adjacencies,
)
from nika.failures.support.benchmark_targets import (
    arp_l2_endpoint_host,
)
from nika.failures.support.dns import dns_client_steps
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    all_of,
    any_of,
    contains,
    http_probe,
    iosxr,
    iptables_rule,
    lacks,
    ping_works,
    process_running,
    routeros,
    shell,
    srl,
    srl_cli,
    vtysh,
)
from nika.failures.support.recovery import checked_exec
from nika.net_env.verify import frr_bgp_has_established_session
from nika.platforms.fault_ops import (
    RouterFaultOps,
    native_fault_ops,
    native_router_profile,
)
from nika.platforms.routeros.parse import routeros_filter_rules
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.polling import wait_until

__all__ = [
    "ARPAclBlock",
    "ARPAclBlockParams",
    "BGPAclBlock",
    "BGPAclBlockParams",
    "DNSPortBlocked",
    "DNSPortBlockedParams",
    "HttpAclBlock",
    "HttpAclBlockParams",
    "IcmpAclBlock",
    "IcmpAclBlockParams",
    "OSPFAclBlock",
    "OSPFAclBlockParams",
    "_xr_ospf_drop_applied",
    "_xr_ospf_no_adjacencies",
]


class _RoutingAcl[Entries: (dict[int, str], list[int])](_NftAcl, ABC):
    supported_backends = ("kathara", "containerlab")
    _srl_acl_entries: Entries | None = None
    _native_block: str
    _native_check: str
    _native_saved: tuple[RouterFaultOps, str, bool] | None = None

    @abstractmethod
    def _blocked(self, ops: RouterFaultOps) -> bool: ...

    @abstractmethod
    def _install_native(self, ops: RouterFaultOps) -> None: ...

    @abstractmethod
    def _install_srl(self, host: str) -> None: ...

    @abstractmethod
    def _verify_srl(self, host: str) -> dict: ...

    @abstractmethod
    def _srl_removed(self, host: str, entries: Entries) -> bool: ...

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": ctx.router0}

    def _install(self, host: str) -> None:
        self._srl_acl_entries = None
        self._native_saved = None
        ops = native_fault_ops(self, host, self._native_block)
        if ops is not None:
            self._native_saved = (ops, ops.save_config(), self._blocked(ops))
            self._install_native(ops)
        elif self.lab_backend == "containerlab":
            self._install_srl(host)
        elif self.lab_backend == "kathara":
            self._install_nft(host)
        else:
            raise RuntimeCapabilityError(
                f"{type(self).__name__} cannot inject_fault: unsupported backend {self.lab_backend!r}."
            )

    def verify_fault(self, params) -> dict:
        host = params.host_name
        ops = native_fault_ops(self, host, self._native_check)
        if ops is not None:
            return build_verify_result(
                self,
                self._blocked(ops),
                {"host": host, "profile": ops.profile},
            )
        if self.lab_backend == "containerlab":
            return self._verify_srl(host)
        if self.lab_backend == "kathara":
            return super()._verify_nft(host)
        raise RuntimeCapabilityError(
            f"{type(self).__name__} cannot verify_fault: unsupported backend {self.lab_backend!r}."
        )

    def _restore(self, host: str) -> bool:
        if self._native_saved is not None:
            ops, saved, was_blocked = self._native_saved
            ops.restore_config(saved)
            return self._blocked(ops) == was_blocked
        if self._srl_acl_entries is None:
            return super()._restore(host)
        entries = self._srl_acl_entries
        self.runtime.srl_run_script(
            host,
            [
                "enter candidate",
                *(
                    f"delete /acl acl-filter cpm type ipv4 entry {seq}"
                    for seq in entries
                ),
                "commit now",
            ],
        )
        return self._srl_removed(host, entries)


# ==================================================================
# Failure: BGP Access Policy Misconfiguration - ACL blocking BGP traffic
# ==================================================================


class BGPAclBlockParams(BaseModel):
    """Parameters for injecting a BGP ACL block fault."""

    host_name: str = Field(description="Target router host name.")


class BGPAclBlock(_RoutingAcl[dict[int, str]], HostFailure):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.support import routing_adjacencies as probes

        return CustomProbes(baseline=probes.bgp_baseline, symptom=probes.bgp_all_lost)

    root_cause_name = "bgp_acl_block"
    description = "BGP control-plane traffic is blocked by an ACL."
    TAGS = ["bgp"]
    _native_block = "block_bgp_transport"
    _native_check = "bgp_transport_blocked"
    native_router_operations = frozenset(
        {
            "bgp_established_peers",
            _native_check,
            _native_block,
            "save_config",
            "restore_config",
        }
    )
    Params = BGPAclBlockParams

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.failures.support.benchmark_targets import require_node_capability

        # Transit routers without BGP (enterprise ISP cores) have no session.
        require_node_capability(
            ctx, cls.root_cause_name, inject.get("host_name"), "bgp"
        )

    @classmethod
    def routing_validation_handler(cls):
        from nika.net_env.experiment_spec import RoutingFailureCheck
        from nika.net_env.routing_checks import (
            FailureCheckHandler,
            fault_contract,
            ibgp_check_name,
            next_ibgp_occurrence,
            session_impact,
        )

        def _build(design, case, ctx):
            failure, params = case["failure"], case["inject"]
            occurrence = next_ibgp_occurrence(ctx, failure, params)
            if occurrence is None:
                return None
            target = params["host_name"]
            acl = design.env.device_profile != "nokia_srlinux"
            failed, uncertain = session_impact(design, target, acl=acl)
            return RoutingFailureCheck(
                name=ibgp_check_name(failure, occurrence),
                failure=failure,
                params=params,
                restore_nodes=(target,),
                requirements=fault_contract(design.healthy, failed, uncertain),
                expected_failed_ids=tuple(sorted(failed)),
                unconstrained_ids=tuple(sorted(uncertain)),
                restore_nft_nodes=(target,) if acl else (),
            )

        return FailureCheckHandler(
            build=_build,
            bgp_modes=frozenset({"ibgp_rr"}),
            preserves_ibgp_transport=True,
        )

    _rules = ("tcp dport 179 drop", "tcp sport 179 drop")

    def _blocked(self, ops: RouterFaultOps) -> bool:
        return ops.bgp_transport_blocked()

    def _install_native(self, ops: RouterFaultOps) -> None:
        ops.block_bgp_transport()
        wait_until(lambda: not ops.bgp_established_peers(), 8)

    def _install_nft(self, host: str) -> None:
        super()._install_nft(host)
        # Reset every session now instead of waiting out the 180 s hold timer.
        self.runtime.exec(host, "vtysh -c 'clear ip bgp *' 2>/dev/null || true")
        wait_until(lambda: not frr_bgp_has_established_session(self.runtime, host), 8)

    def _install_srl(self, host: str) -> None:
        self._srl_acl_entries = self.runtime.srl_bgp_acl_drop_179_entries(host)
        self.runtime.srl_add_bgp_acl_drop_179(host, self._srl_acl_entries)

    def _verify_srl(self, host: str) -> dict:
        entries = self._srl_acl_entries or {}
        verified = self.runtime.srl_bgp_acl_drop_179_present(host, entries)
        return build_verify_result(
            self,
            verified,
            {
                "host": host,
                "srl_acl": verified,
                "srl_acl_entries": sorted(entries),
            },
        )

    def _srl_removed(self, host: str, entries: dict) -> bool:
        return all(
            not self.runtime.srl_bgp_acl_drop_179_present(host, {seq: port})
            for seq, port in entries.items()
        )

    def oracle_playbook(self, params: BGPAclBlockParams) -> OraclePlaybook:
        host = params.host_name
        finding = (
            f"An ACL on {host} drops BGP's TCP port 179, so its BGP sessions "
            "cannot re-establish and the routes they carried are lost."
        )
        profile = native_router_profile(self.net_env, host)
        if profile == "routeros":

            def blocks_bgp(output):
                rules = routeros_filter_rules(output)
                return all(
                    any(
                        rule.get("action") == "drop"
                        and rule.get("chain") == chain
                        and rule.get("protocol") == "tcp"
                        and rule.get(port) == "179"
                        and rule.get("disabled") != "yes"
                        for rule in rules
                    )
                    for chain in ("input", "output")
                    for port in ("src-port", "dst-port")
                )

            return OraclePlaybook(
                finding,
                [
                    routeros(
                        host,
                        "/routing/bgp/session/print count-only where established=yes",
                        f"Count established BGP sessions on {host}.",
                        contains(r"^0\s*$"),
                        evidence=True,
                        attempts=6,
                        interval_sec=10,
                    ),
                    routeros(
                        host,
                        "/ip/firewall/filter/print terse",
                        f"Read the active BGP transport filters on {host}.",
                        Check("input and output rules drop TCP port 179", blocks_bgp),
                        evidence=True,
                    ),
                ],
            )
        if profile == "iosxr":

            def blocks_bgp(output):
                for name, body in re.findall(
                    r"^ipv4 access-list (\S+)\n(.*?)(?=^!|\Z)", output, re.M | re.S
                ):
                    if (
                        re.search(r"deny tcp any any eq (?:179|bgp)\b", body)
                        and re.search(r"deny tcp any eq (?:179|bgp) any\b", body)
                        and re.search(
                            rf"^ ipv4 access-group {re.escape(name)} ingress$",
                            output,
                            re.M,
                        )
                        and re.search(
                            rf"^ ipv4 access-group {re.escape(name)} egress$",
                            output,
                            re.M,
                        )
                    ):
                        return True
                return False

            return OraclePlaybook(
                finding,
                [
                    iosxr(host, "show bgp summary", f"Read BGP peer states on {host}."),
                    iosxr(
                        host,
                        "show running-config",
                        f"Read bound BGP transport ACLs on {host}.",
                        Check(
                            "an ingress and egress ACL denies both TCP source and destination port 179",
                            blocks_bgp,
                        ),
                        evidence=True,
                    ),
                ],
            )
        if srl_cli(self.net_env, host):
            return OraclePlaybook(
                finding=finding,
                steps=[
                    OracleStep(
                        f"Check BGP session state on {host}.",
                        "srl_exec_cli",
                        {
                            "device_name": host,
                            "command": "show network-instance default protocols bgp neighbor",
                        },
                        Check(
                            "every BGP peer is down (none established)",
                            _srl_bgp_all_down,
                        ),
                        evidence=True,
                        attempts=6,
                        interval_sec=10,
                    ),
                    OracleStep(
                        f"Inspect the CPM (control-plane) IPv4 ACL on {host}.",
                        "srl_exec_cli",
                        {
                            "device_name": host,
                            "command": "info flat from running acl acl-filter cpm type ipv4 "
                            '| grep -E "value 179|action"',
                        },
                        Check(
                            "a CPM filter entry drops TCP port 179",
                            _srl_cpm_drop_179,
                        ),
                        evidence=True,
                    ),
                ],
            )
        return OraclePlaybook(
            finding=finding,
            steps=[
                shell(
                    host,
                    vtysh("show bgp summary"),
                    f"Check BGP session state on {host}.",
                    Check(
                        "every BGP peer is down (no Established session)",
                        _frr_bgp_all_down,
                    ),
                    evidence=True,
                    attempts=6,
                    interval_sec=10,
                    timeout=20,
                ),
                *(
                    []
                    if native_router_profile(self.net_env, host) == "sonic"
                    else [
                        shell(
                            host,
                            "ss -tn state all '( sport = :179 or dport = :179 )' | head -20",
                            f"Look at BGP TCP connections on {host}.",
                            lacks(r"^ESTAB", "no BGP TCP connection is established"),
                        )
                    ]
                ),
                _nft_drops(
                    host,
                    any_of(
                        all_of(
                            _nft_table_rule(
                                "inet",
                                r"tcp dport 179 drop",
                                "a rule drops TCP destination port 179",
                            ),
                            _nft_table_rule(
                                "inet",
                                r"tcp sport 179 drop",
                                "a rule drops TCP source port 179",
                            ),
                        ),
                        all_of(
                            iptables_rule(
                                r"-p tcp .*--dport 179",
                                "a rule drops TCP destination port 179",
                            ),
                            iptables_rule(
                                r"-p tcp .*--sport 179",
                                "a rule drops TCP source port 179",
                            ),
                        ),
                    ),
                    f"Inspect the packet filter on {host} for rules on BGP's TCP port 179.",
                    sonic=native_router_profile(self.net_env, host) == "sonic",
                ),
            ],
        )


# ==================================================================
# Failure: OSPF Access Policy Misconfiguration - ACL blocking OSPF traffic
# ==================================================================


class OSPFAclBlockParams(BaseModel):
    """Parameters for injecting an OSPF ACL block fault."""

    host_name: str = Field(description="Target router host name.")


class OSPFAclBlock(_RoutingAcl[list[int]], HostFailure):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.support import routing_adjacencies as probes

        return CustomProbes(baseline=probes.ospf_baseline, symptom=probes.ospf_all_lost)

    root_cause_name = "ospf_acl_block"
    description = "OSPF control-plane traffic is blocked by an ACL."
    TAGS = ["ospf"]
    _native_block = "block_ospf"
    _native_check = "ospf_blocked"
    native_router_operations = frozenset({_native_block, _native_check})
    Params = OSPFAclBlockParams

    _rules = ("ip protocol ospf drop",)

    def _blocked(self, ops: RouterFaultOps) -> bool:
        return ops.ospf_blocked()

    def _install_native(self, ops: RouterFaultOps) -> None:
        ops.block_ospf()

    def _install_srl(self, host: str) -> None:
        sequence = self.runtime.srl_ospf_acl_drop_entry(host)
        self._srl_acl_entries = [sequence]
        self.runtime.srl_add_ospf_acl_drop(host, sequence)
        # Neighbor clear is best-effort; the OSPF dead interval is 40s.
        if not wait_until(
            lambda: not self.runtime.srl_ospf_neighbor_interfaces(host), 40
        ):
            neighbors = self.runtime.srl_ospf_neighbor_interfaces(host)
            raise RuntimeError(
                f"OSPF ACL drop on {host} left Full adjacencies: {neighbors}"
            )

    def _verify_srl(self, host: str) -> dict:
        entries = self._srl_acl_entries or []
        neighbors = self.runtime.srl_ospf_neighbor_interfaces(host)
        verified = (
            self.runtime.srl_ospf_acl_drop_present(host, entries) and not neighbors
        )
        return build_verify_result(
            self,
            verified,
            {
                "host": host,
                "srl_acl_entries": entries,
                "ospf_full_neighbors": neighbors,
            },
        )

    def _srl_removed(self, host: str, entries: list) -> bool:
        return bool(entries) and all(
            not self.runtime.srl_ospf_acl_drop_present(host, [seq]) for seq in entries
        )

    def oracle_playbook(self, params: OSPFAclBlockParams) -> OraclePlaybook:
        host = params.host_name
        finding = (
            f"An ACL on {host} drops OSPF (IP protocol 89), so its OSPF "
            "adjacencies time out and routes through it are withdrawn."
        )
        profile = native_router_profile(self.net_env, host)
        neighbor_purpose = f"Check OSPF adjacencies on {host}."
        filter_purpose = f"Inspect the active packet filter on {host} for OSPF drops."
        if profile == "iosxr":
            steps = [
                iosxr(
                    host,
                    "show ospf interface",
                    neighbor_purpose,
                    Check(
                        "OSPF interfaces report zero adjacent neighbors",
                        _xr_ospf_no_adjacencies,
                    ),
                    evidence=True,
                    attempts=8,
                    interval_sec=10,
                ),
                iosxr(
                    host,
                    "show running-config",
                    filter_purpose,
                    Check(
                        "an ingress ACL drops OSPF on every OSPF data interface",
                        _xr_ospf_drop_applied,
                    ),
                    evidence=True,
                ),
            ]
        elif profile == "routeros":
            steps = [
                routeros(
                    host,
                    "/routing/ospf/neighbor/print count-only where state=full",
                    neighbor_purpose,
                    contains(r"^0\s*$", "no OSPF neighbor is Full"),
                    evidence=True,
                    attempts=8,
                    interval_sec=10,
                ),
                routeros(
                    host,
                    "/routing/ospf/interface/print terse",
                    f"Confirm OSPF is still enabled on {host}'s interfaces.",
                    contains(r"\barea=", "OSPF runs on the interfaces"),
                    evidence=True,
                ),
                routeros(
                    host,
                    "/ip/firewall/filter/print terse",
                    filter_purpose,
                    Check(
                        "input and output rules drop OSPF", _routeros_ospf_drop_applied
                    ),
                    evidence=True,
                ),
            ]
        elif srl_cli(self.net_env, host):
            steps = [
                srl(
                    host,
                    "info flat from state network-instance default protocols ospf instance * area * interface *",
                    neighbor_purpose,
                    all_of(
                        contains(
                            r"\barea \S+ interface \S+", "OSPF reports interface state"
                        ),
                        lacks(r"adjacency-state full\b", "no OSPF neighbor is Full"),
                    ),
                    evidence=True,
                    attempts=8,
                    interval_sec=10,
                ),
                srl(
                    host,
                    "info flat from running acl acl-filter cpm type ipv4",
                    filter_purpose,
                    Check(
                        "a CPM filter entry drops OSPF",
                        lambda output: _srl_cpm_drop(
                            output, r"match ipv4 protocol (?:ospf|89)"
                        ),
                    ),
                    evidence=True,
                ),
            ]
        else:
            steps = [
                shell(
                    host,
                    vtysh("show ip ospf neighbor"),
                    neighbor_purpose,
                    all_of(
                        contains(r"Neighbor ID", "OSPF answers"),
                        lacks(r"\bFull/", "no OSPF neighbor is Full"),
                    ),
                    evidence=True,
                    attempts=8,
                    interval_sec=10,
                    timeout=20,
                ),
                shell(
                    host,
                    vtysh("show ip ospf interface")
                    + (
                        ""
                        if profile == "sonic"
                        else " | grep -E 'is up|Area|Hello|Neighbor Count' | head -40"
                    ),
                    f"Confirm OSPF is still enabled on {host}'s interfaces with its configured area and timers.",
                    contains(r"Area \S+", "OSPF runs on the interfaces"),
                    timeout=20,
                ),
                _nft_drops(
                    host,
                    any_of(
                        _nft_table_rule(
                            "inet", r"ip protocol (ospf|89) drop", "a rule drops OSPF"
                        ),
                        iptables_rule(r"-p (ospf|89)\b", "a rule drops OSPF"),
                    ),
                    filter_purpose,
                    sonic=profile == "sonic",
                ),
            ]
        return OraclePlaybook(finding=finding, steps=steps)


# ==================================================================


class ARPAclBlockParams(BaseModel):
    """Parameters for injecting an ARP ACL block fault."""

    host_name: str = Field(description="Target host name.")


class ARPAclBlock(_NftAcl, HostFailure):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "path_ping"
    symptom_class = "unreachable"
    root_cause_name = "arp_acl_block"
    description = "ARP is blocked by an ACL."
    TAGS = ["arp"]
    required_scenario_capabilities = frozenset({"arp_acl_host"})

    Params = ARPAclBlockParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {
            "host_name": arp_l2_endpoint_host(ctx.roles, ctx.rng, fallback=ctx.host0)
        }

    _family = "arp"
    _rules = ("drop",)

    def _permanent_neighbors(self, host: str) -> list[dict]:
        return json.loads(
            checked_exec(self.runtime, host, "ip -j neigh show nud permanent")
        )

    def _install_nft(self, host: str) -> None:
        self._neighbors = self._permanent_neighbors(host)
        super()._install_nft(host)
        # Clos/P4 startups install nud permanent GW neigh; flush all leaves those.
        self.runtime.exec(host, "ip neigh flush nud permanent")
        self.runtime.exec(host, "ip neigh flush all")

    def _restore(self, host: str) -> bool:
        ok = super()._restore(host)
        if self._nft_recovery is None:
            return False
        for row in self._neighbors:
            args = [
                row["dst"],
                "dev",
                row["dev"],
                "lladdr",
                row["lladdr"],
                "nud",
                "permanent",
            ]
            checked_exec(self.runtime, host, "ip neigh replace " + shlex.join(args))
        present = {
            (r["dst"], r["dev"], r.get("lladdr"))
            for r in self._permanent_neighbors(host)
        }
        return ok and all(
            (r["dst"], r["dev"], r.get("lladdr")) in present for r in self._neighbors
        )

    def oracle_playbook(self, params: ARPAclBlockParams) -> OraclePlaybook:
        host = params.host_name
        return OraclePlaybook(
            finding=(
                f"An ARP-family nftables rule on {host} drops all ARP, so it "
                "cannot resolve its gateway or neighbors."
            ),
            steps=[
                shell(
                    host,
                    "ip -br addr; ip -4 route",
                    f"Show addressing and routes on {host}.",
                ),
                _gateway_probe(
                    host,
                    f"Ping the default gateway from {host} and read its neighbor entry.",
                    all_of(
                        contains(
                            r"\b0 received|100% packet loss",
                            "the gateway does not answer",
                        ),
                        contains(
                            r"\b(FAILED|INCOMPLETE)\b",
                            "ARP resolution for the gateway fails (FAILED/INCOMPLETE)",
                        ),
                    ),
                    evidence=True,
                ),
                _nft_drops(
                    host,
                    _nft_table_rule(
                        "arp", r"^\d+:\s*drop$", "a rule drops every ARP frame"
                    ),
                    f"Inspect the packet filter on {host}, including the ARP family.",
                ),
            ],
        )


# ==================================================================
# Failure: ACL blocking ICMP traffic
# ==================================================================


class IcmpAclBlockParams(BaseModel):
    """Parameters for injecting an ICMP ACL block fault."""

    host_name: str = Field(description="Target host name.")


class IcmpAclBlock(_NftAcl, HostFailure):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "path_ping"
    symptom_class = "unreachable"
    root_cause_name = "icmp_acl_block"
    description = "ICMP is blocked by an ACL."
    supported_backends = ("kathara", "containerlab")
    TAGS = ["icmp"]

    Params = IcmpAclBlockParams

    _family = "ip"
    _rules = ("ip protocol icmp drop",)

    def oracle_playbook(self, params: IcmpAclBlockParams) -> OraclePlaybook:
        host = params.host_name
        return OraclePlaybook(
            finding=(
                f"An nftables rule on {host} drops ICMP, so its pings fail "
                "while ARP and other traffic still work."
            ),
            steps=[
                _gateway_probe(
                    host,
                    f"Ping the default gateway from {host} and read its neighbor entry.",
                    all_of(
                        contains(
                            r"\b0 received|100% packet loss",
                            "the gateway does not answer pings",
                        ),
                        contains(
                            r"lladdr [0-9a-f:]{17}", "the gateway's MAC is resolved"
                        ),
                        lacks(r"\b(FAILED|INCOMPLETE)\b", "ARP resolution succeeds"),
                    ),
                    evidence=True,
                ),
                _tcp_still_works(self, host),
                _nft_drops(
                    host,
                    _nft_table_rule(
                        "ip", r"ip protocol icmp drop", "a rule drops IP protocol ICMP"
                    ),
                    f"Inspect the packet filter on {host}.",
                ),
            ],
        )


# ==================================================================
# Failure: ACL blocking HTTP traffic
# ==================================================================


class HttpAclBlockParams(BaseModel):
    """Parameters for injecting an HTTP ACL block fault."""

    host_name: str = Field(description="Target host name.")


class HttpAclBlock(_NftAcl, HostFailure):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "path_http"
    symptom_class = "unreachable"
    root_cause_name = "http_acl_block"
    description = "HTTP traffic is blocked by an ACL."
    TAGS = ["http", "pc"]

    Params = HttpAclBlockParams

    _rules = ("tcp dport 80 drop",)

    def oracle_playbook(self, params: HttpAclBlockParams) -> OraclePlaybook:
        host = params.host_name
        path = _probe_path(self)
        steps = []
        if path is not None and (destination := path.echo_ip):
            steps.append(
                ping_works(
                    host,
                    destination,
                    f"Check that {host} still reaches the service host by ICMP.",
                    evidence=True,
                )
            )
        if path is not None and path.http_url:
            steps.append(
                http_probe(
                    host,
                    path.http_url,
                    f"Fetch the service URL from {host}.",
                    contains(r"http_code:000", "HTTP requests get no response"),
                    evidence=True,
                    times=2,
                )
            )
        steps.append(
            _nft_drops(
                host,
                _nft_table_rule(
                    "inet", r"tcp dport 80 drop", "a rule drops TCP destination port 80"
                ),
                f"Inspect the packet filter on {host}.",
            )
        )
        return OraclePlaybook(
            finding=(
                f"An nftables rule on {host} drops TCP port 80, so its HTTP "
                "requests time out."
            ),
            steps=steps,
        )


# ==================================================================
# Failure: DNS listener port blocked
# ==================================================================


class DNSPortBlockedParams(BaseModel):
    """Parameters for injecting a DNS port blocked fault."""

    host_name: str = Field(description="Target DNS server host name.")


class DNSPortBlocked(_NftAcl, HostFailure):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.support import dns_probes as probes

        return CustomProbes(
            baseline=probes.dns_baseline, symptom=probes.dns_name_unresolvable
        )

    root_cause_name = "dns_port_blocked"

    description = "DNS service port is blocked."
    TAGS = ["dns", "http"]

    Params = DNSPortBlockedParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": ctx.dns0}

    @classmethod
    def benchmark_node_targets(cls, ctx, targets):
        return [host for host in targets if host in ctx.servers.get("dns", ())]

    _rules = ("tcp dport 53 drop", "udp dport 53 drop")

    def oracle_playbook(self, params: DNSPortBlockedParams) -> OraclePlaybook:
        host = params.host_name
        steps = dns_client_steps(
            self.net_env,
            host,
            contains(
                r"timed out|no servers could be reached",
                "DNS queries time out without any reply",
            ),
            evidence=True,
        )
        steps += [
            process_running(
                host,
                "named",
                f"Check that the DNS daemon still runs on {host}.",
                evidence=True,
            ),
            shell(
                host,
                "ss -lnu | grep -E ':53\\b' | head -5 || true",
                f"Check that {host} still listens on UDP port 53.",
                contains(r":53\b", "a UDP :53 listener is present"),
                evidence=True,
            ),
            _nft_drops(
                host,
                all_of(
                    _nft_table_rule(
                        "inet", r"udp dport 53 drop", "a rule drops UDP port 53"
                    ),
                    _nft_table_rule(
                        "inet", r"tcp dport 53 drop", "a rule drops TCP port 53"
                    ),
                ),
                f"Inspect the packet filter on {host}.",
            ),
        ]
        return OraclePlaybook(
            finding=(
                f"The DNS daemon on {host} is running, but an nftables rule "
                "drops port 53, so clients' queries time out."
            ),
            steps=steps,
        )
