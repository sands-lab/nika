import re

from pydantic import BaseModel, Field

from nika.failures.addressing_neighbor_naming.host_config_helpers import (
    _BOOT_MARK,
    BOOT_LOG,
    _inject_ip_change,
    _keep_on_renewal,
    _read_host_ipv4,
    _recover_ipv4,
    _renewal_address,
    boot_gateway,
    boot_ipv4,
    dns_oracle_playbook,
    live_ipv4,
    netmask_oracle_playbook,
    running_vs_boot,
    running_vs_boot_cmd,
    segment_peer,
    widened_prefix_neighbors,
)
from nika.failures.base import (
    CustomProbes,
    Failure,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.rca.inventory import interface_on
from nika.failures.support.benchmark_targets import (
    choice_distinct,
    conflict_hosts,
    device_interfaces,
    endpoint_target,
    require_distinct_hosts,
    require_l2_capability,
    require_same_segment,
    same_segment_pairs,
    segment_host_pairs,
    segment_pair_options,
)
from nika.failures.support.dhcp import (
    DHCP_LEASE_CMD,
    default_gateway,
    lease_option,
)
from nika.failures.support.inject_resolve import (
    derive_incorrect_ip,
    derive_wrong_gateway,
    unused_address_near,
)
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    all_of,
    contains,
    lacks,
    shell,
)
from nika.failures.support.recovery import FileSnapshot, IPv4Snapshot

__all__ = [
    "BOOT_LOG",
    "HostIPConflict",
    "HostIPConflictParams",
    "HostIncorrectDNS",
    "HostIncorrectDNSParams",
    "HostIncorrectGateway",
    "HostIncorrectGatewayParams",
    "HostIncorrectIP",
    "HostIncorrectIPParams",
    "HostIncorrectNetmask",
    "HostIncorrectNetmaskParams",
    "HostMissingIP",
    "HostMissingIPParams",
    "boot_gateway",
    "boot_ipv4",
    "live_ipv4",
    "running_vs_boot",
    "running_vs_boot_cmd",
    "segment_peer",
    "widened_prefix_neighbors",
]


class _HostInterfaceIPv4Failure(Failure):
    """Shared base for interface-scoped host IPv4 configuration faults.

    Unlike node-scoped ``HostFailure`` subclasses (gateway/DNS), these faults
    target a specific host interface and recover through :class:`IPv4Snapshot`.
    """

    symptom_probe = "custom"
    symptom_class = "unreachable"
    root_cause_owner = "interface"

    def _target_host(self, params) -> str:
        return params.host_name

    def _target_intf(self, params) -> str:
        return "eth0"

    def root_cause_resources(self, params):
        return [
            interface_on(
                self.net_env, self._target_host(params), self._target_intf(params)
            )
        ]

    def recover_fault(self, params) -> dict:
        return _recover_ipv4(self, self._target_host(params))


# ==========================================
# Failure: Host missing IP address
# ==========================================


class HostMissingIPParams(BaseModel):
    """Parameters for injecting a params.host_name-missing-IP fault."""

    host_name: str = Field(description="Target host name.")
    intf_name: str = Field(default="eth0", description="Target interface name.")


class HostMissingIP(_HostInterfaceIPv4Failure):
    failure_domain = FailureDomain.ADDRESSING_NEIGHBOR_NAMING

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.addressing_neighbor_naming import addressing_probes as probes

        return CustomProbes(
            baseline=probes.assigned_address_baseline,
            symptom=probes.assigned_address_unreachable,
        )

    root_cause_name = "host_missing_ip"
    description = "Host interface has no IP address."
    TAGS = ["pc"]
    RECORDED_ATTRS = ("intf_name",)

    Params = HostMissingIPParams
    BENCHMARK_COORDINATES = frozenset({"link_down"})

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return endpoint_target(ctx, with_intf=True)

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        identity = (ctx.net_env.machine_identities or {}).get(
            inject.get("host_name", "")
        )
        if identity is not None and "dhcp_client" in identity.capabilities:
            raise ValueError(
                f"{cls.root_cause_name} on {inject['host_name']}: the next DHCP "
                "renewal would restore the address"
            )

    @classmethod
    def coordinate_benchmark_inject(cls, ctx, params_by_failure):
        # Keep the host fault off the downed link's endpoint so both are visible.
        net_env = ctx.net_env
        link = dict(params_by_failure["link_down"])
        host = dict(params_by_failure["host_missing_ip"])
        if link.get("host_name") == host.get("host_name"):
            web_hosts = list((getattr(net_env, "servers", None) or {}).get("web") or [])
            candidates = [h for h in web_hosts if h != link["host_name"]] or [
                h for h in net_env.hosts or [] if h != link["host_name"]
            ]
            if candidates:
                alt = ctx.rng.choice(candidates)
                host["host_name"] = alt
                host["intf_name"] = ctx.rng.choice(
                    device_interfaces(net_env).get(alt) or ["eth0"]
                )
        params_by_failure["host_missing_ip"] = host
        return params_by_failure

    symptom_desc = (
        "Some hosts are unable to communicate with other devices in the network."
    )

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self.intf_name = "eth0"

    def _target_intf(self, params: HostMissingIPParams) -> str:
        return params.intf_name

    def inject_fault(self, params: HostMissingIPParams):
        self._ipv4_snapshot = IPv4Snapshot.capture(
            self.runtime, params.host_name, params.intf_name
        )
        real_ip = self.runtime.get_host_ip(
            params.host_name, params.intf_name, with_prefix=True
        )
        real_gateway = self.runtime.get_default_gateway(params.host_name)
        self.runtime.exec(
            params.host_name, f"ip addr del {real_ip} dev {params.intf_name}"
        )
        self.logger.info(
            f"Injected missing IP on {params.host_name} from {real_ip} and gateway {real_gateway}."
        )

    def verify_fault(self, params: HostMissingIPParams) -> dict:
        """Verify that the params.host_name has no global IPv4 address on the interface."""
        current_ip = _read_host_ipv4(self.runtime, params.host_name, params.intf_name)
        return build_verify_result(
            self,
            current_ip is None,
            {
                "host": params.host_name,
                "intf": params.intf_name,
                "current_ip": current_ip,
            },
        )

    def oracle_playbook(self, params: HostMissingIPParams) -> OraclePlaybook:
        host, intf = params.host_name, params.intf_name
        return OraclePlaybook(
            finding=(
                f"{host}:{intf} is up but has lost the IPv4 address it was "
                "provisioned with, so the host cannot send or receive IP traffic."
            ),
            steps=[
                running_vs_boot(
                    host,
                    f"Compare the running address of {host}:{intf} with its boot config.",
                    all_of(
                        contains(rf"^{re.escape(intf)}(@\S+)?\s+UP\b", f"{intf} is up"),
                        Check(
                            f"{intf} has no IPv4 address now",
                            lambda o: live_ipv4(o) is None,
                        ),
                        Check(
                            f"{intf} was provisioned with an address",
                            lambda o: boot_ipv4(o, intf) is not None,
                        ),
                    ),
                    intf=intf,
                ),
                shell(
                    host,
                    DHCP_LEASE_CMD,
                    f"Check that {host} is not waiting for a DHCP lease.",
                    contains(r"^dhclient=none", "no DHCP client runs"),
                    evidence=True,
                ),
            ],
        )


# ==========================================
""" Failure: Host IP conflict """


class HostIPConflictParams(BaseModel):
    """Parameters for injecting a params.host_name IP conflict fault."""

    host_name: str = Field(description="Source params.host_name whose IP is copied.")
    host_name_2: str = Field(description="Target params.host_name to misconfigure.")


class HostIPConflict(_HostInterfaceIPv4Failure):
    failure_domain = FailureDomain.ADDRESSING_NEIGHBOR_NAMING

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.addressing_neighbor_naming import addressing_probes as probes

        return CustomProbes(
            baseline=probes.ip_conflict_baseline, symptom=probes.ip_conflict
        )

    root_cause_name = "host_ip_conflict"
    description = "Two hosts are configured with the same IP address."
    TAGS = ["pc"]

    Params = HostIPConflictParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        pairs = same_segment_pairs(ctx.net_env)
        if pairs:
            a, b = ctx.rng.choice(pairs)
            return {"host_name": a, "host_name_2": b}
        servers = ctx.servers
        conflict_pool = list(ctx.host_pool)
        for bucket in (servers.get("web") or [], servers.get("dns") or []):
            for name in bucket:
                if name not in conflict_pool:
                    conflict_pool.append(name)
        if len(conflict_pool) < 2:
            # Fall back to all declared hosts + web servers from inventory.
            conflict_pool = list(
                dict.fromkeys(
                    list(ctx.hosts)
                    + list(servers.get("web") or [])
                    + list(servers.get("dns") or [])
                )
            )
        # Both hosts must sit on one segment, so a third node sees the conflict.
        pairs = segment_host_pairs(ctx.net_env, conflict_hosts(ctx.net_env))
        if pairs:
            pair = ctx.rng.choice(pairs)
            return {"host_name": pair[0], "host_name_2": pair[1]}
        pair = choice_distinct(ctx.rng, conflict_pool, ctx.host0)
        if pair[0] == pair[1] and len(conflict_pool) >= 2:
            pair = [conflict_pool[0], conflict_pool[1]]
        return {"host_name": pair[0], "host_name_2": pair[1]}

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        pairs = same_segment_pairs(ctx.net_env)
        if pairs:
            return [{**base, "host_name": a, "host_name_2": b} for a, b in pairs]
        return segment_pair_options(ctx, base)

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        require_distinct_hosts(ctx, cls.root_cause_name, inject)
        require_same_segment(ctx, cls.root_cause_name, inject)
        require_l2_capability(ctx, cls.root_cause_name, "arp-broadcast")

    symptom_desc = "Some hosts experience intermittent connectivity issues."

    def _target_host(self, params: HostIPConflictParams) -> str:
        return params.host_name_2

    def inject_fault(self, params: HostIPConflictParams):
        self._ipv4_snapshot = IPv4Snapshot.capture(
            self.runtime, params.host_name_2, "eth0"
        )
        src_host = params.host_name
        dst_host = params.host_name_2
        self._recovery_injected_ip = self.runtime.get_host_ip(
            src_host, "eth0", with_prefix=True
        )
        self._recovery_injected_gateway = self.runtime.get_default_gateway(src_host)
        if self._recovery_injected_ip:
            _keep_on_renewal(
                self, dst_host, **_renewal_address(self._recovery_injected_ip)
            )
        _inject_ip_change(
            self.runtime,
            host_name=dst_host,
            old_ip=self.runtime.get_host_ip(dst_host, "eth0", with_prefix=True),
            new_ip=self._recovery_injected_ip,
            intf_name="eth0",
            new_gateway=self._recovery_injected_gateway,
        )

    def verify_fault(self, params: HostIPConflictParams) -> dict:
        """Verify both hosts share the same eth0 IP (conflict)."""
        host_a = params.host_name
        host_b = params.host_name_2
        ip_a_raw = _read_host_ipv4(self.runtime, host_a, "eth0") or ""
        ip_b_raw = _read_host_ipv4(self.runtime, host_b, "eth0") or ""
        ip_a = ip_a_raw.split("/")[0] if ip_a_raw else ""
        ip_b = ip_b_raw.split("/")[0] if ip_b_raw else ""
        verified = bool(ip_a) and ip_a == ip_b
        return build_verify_result(
            self,
            verified,
            {"host_a": host_a, "host_b": host_b, "ip_a": ip_a, "ip_b": ip_b},
        )

    def oracle_playbook(self, params: HostIPConflictParams) -> OraclePlaybook:
        owner, dup = params.host_name, params.host_name_2

        def duplicate(out):
            ip = live_ipv4(out.get("owner", ""))
            addr = str(ip.ip) if ip else "0.0.0.0"
            return {
                "host_name": dup,
                "command": (
                    f"{running_vs_boot_cmd()}; ip -4 -o addr show dev eth0 "
                    f"| grep -qwF '{addr}' && echo SAME_ADDRESS={addr} "
                    f"|| echo DIFFERENT_ADDRESS"
                ),
                "timeout": 15,
            }

        def drifted(o: str) -> bool:
            live, boot = live_ipv4(o), boot_ipv4(o)
            return live is not None and boot is not None and live.ip != boot.ip

        return OraclePlaybook(
            finding=(
                f"{dup}:eth0 is configured with the address of {owner}, so the "
                "two hosts conflict and traffic for that address reaches either."
            ),
            steps=[
                running_vs_boot(
                    owner,
                    f"Read the running and boot address of {owner}.",
                    Check(
                        f"{owner} runs the address it was provisioned with",
                        lambda o: bool(live_ipv4(o)) and live_ipv4(o) == boot_ipv4(o),
                    ),
                    save_as="owner",
                ),
                OracleStep(
                    f"Check whether {dup} holds the same address, and against its "
                    "own boot config.",
                    "exec_shell",
                    duplicate,
                    all_of(
                        contains(r"^SAME_ADDRESS=", f"{dup} holds {owner}'s address"),
                        Check(f"{dup} was provisioned with another address", drifted),
                    ),
                    evidence=True,
                ),
            ],
        )


# ==========================================
# Failure: Incorrect Host IP
# ==========================================


class HostIncorrectIPParams(BaseModel):
    """Parameters for injecting an incorrect params.host_name IP fault."""

    host_name: str = Field(description="Target host name.")
    incorrect_ip: str | None = Field(
        default=None,
        description="Incorrect CIDR IP. Derived at inject time if omitted.",
    )


class HostIncorrectIP(_HostInterfaceIPv4Failure):
    failure_domain = FailureDomain.ADDRESSING_NEIGHBOR_NAMING

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.addressing_neighbor_naming import addressing_probes as probes

        return CustomProbes(
            baseline=probes.assigned_address_baseline,
            symptom=probes.assigned_address_unreachable,
        )

    root_cause_name = "host_incorrect_ip"
    description = "Host IP address is incorrect."
    TAGS = ["pc"]

    Params = HostIncorrectIPParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return endpoint_target(ctx)

    symptom_desc = "Some hosts seem to be unreachable in the network."

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._original_ip: str | None = None
        self._injected_ip: str | None = None

    def inject_fault(self, params: HostIncorrectIPParams):
        self._ipv4_snapshot = IPv4Snapshot.capture(
            self.runtime, params.host_name, "eth0"
        )
        old_ip = _read_host_ipv4(
            self.runtime, params.host_name, "eth0", fallback_any_intf=True
        )
        self._original_ip = old_ip
        incorrect_ip = params.incorrect_ip or derive_incorrect_ip(
            self.runtime, params.host_name
        )
        _keep_on_renewal(self, params.host_name, **_renewal_address(incorrect_ip))
        self._injected_ip = incorrect_ip
        self._recovery_injected_ip = incorrect_ip
        _inject_ip_change(
            self.runtime,
            host_name=params.host_name,
            old_ip=old_ip,
            new_ip=incorrect_ip,
            intf_name="eth0",
            new_gateway=self.runtime.get_default_gateway(params.host_name),
        )

    def verify_fault(self, params: HostIncorrectIPParams) -> dict:
        """Verify that the params.host_name eth0 IP differs from the original address at inject time."""
        current_ip = _read_host_ipv4(self.runtime, params.host_name, "eth0")
        original = self._original_ip
        injected = self._injected_ip or params.incorrect_ip
        current_addr = current_ip.split("/")[0] if current_ip else None
        original_addr = original.split("/")[0] if original else None
        injected_addr = injected.split("/")[0] if injected else None
        if original_addr:
            verified = bool(current_addr) and current_addr != original_addr
        else:
            # No in-memory original (fresh process): require the live address
            # to be the configured incorrect one.
            verified = bool(current_addr) and current_addr == injected_addr
        return build_verify_result(
            self,
            verified,
            {
                "host": params.host_name,
                "original_ip": original,
                "injected_ip": injected,
                "current_ip": current_ip,
            },
        )

    def oracle_playbook(self, params: HostIncorrectIPParams) -> OraclePlaybook:
        host = params.host_name

        def wrong_address(o: str) -> bool:
            live, boot = live_ipv4(o), boot_ipv4(o)
            return (
                live is not None
                and boot is not None
                and live.ip != boot.ip
                and live.network.prefixlen == boot.network.prefixlen
            )

        def unique(out):
            ip = live_ipv4(out.get("cfg", ""))
            addr = str(ip.ip) if ip else "0.0.0.0"
            return {
                "host_name": host,
                "command": (
                    f"arping -D -c 2 -w 3 -I eth0 {addr} 2>&1 | tail -3; "
                    f"ip neigh show dev eth0 | head -5"
                ),
                "timeout": 15,
            }

        return OraclePlaybook(
            finding=(
                f"{host}:eth0 runs an address other than the one it was "
                "provisioned with, so traffic for its real address goes nowhere."
            ),
            steps=[
                running_vs_boot(
                    host,
                    f"Compare the running address of {host}:eth0 with its boot config.",
                    Check(
                        "the running address differs from the provisioned one "
                        "(same prefix length)",
                        wrong_address,
                    ),
                    save_as="cfg",
                ),
                OracleStep(
                    f"Check that no other node answers for the running address of {host}.",
                    "exec_shell",
                    unique,
                    # iputils prints "Received 0 response(s)"; Habets arping
                    # prints "100% unanswered" or "100% packet loss".
                    contains(
                        r"Received 0 response|100% (unanswered|packet loss)",
                        "no other node answers duplicate address detection",
                    ),
                    evidence=True,
                ),
            ],
        )


# ==========================================
# Failure: Incorrect Host Gateway
# ==========================================


class HostIncorrectGatewayParams(BaseModel):
    """Parameters for injecting an incorrect params.host_name gateway fault."""

    host_name: str = Field(description="Target host name.")
    new_gateway: str | None = Field(
        default=None,
        description="Incorrect gateway IP. Derived at inject time if omitted.",
    )


class HostIncorrectGateway(HostFailure):
    failure_domain = FailureDomain.ADDRESSING_NEIGHBOR_NAMING
    symptom_probe = "path_ping"
    symptom_class = "unreachable"
    root_cause_name = "host_incorrect_gateway"
    description = (
        "The host's own default route points at an incorrect gateway "
        "(set locally, not learned from DHCP)."
    )
    TAGS = ["pc", "frr"]

    Params = HostIncorrectGatewayParams
    BENCHMARK_COORDINATES = frozenset({"dns_record_error"})

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return endpoint_target(ctx)

    @classmethod
    def coordinate_benchmark_inject(cls, ctx, params_by_failure):
        # Misroute a client other than the DNS server so both faults are visible.
        net_env = ctx.net_env
        dns = dict(params_by_failure["dns_record_error"])
        gw = dict(params_by_failure["host_incorrect_gateway"])
        if dns.get("host_name") == gw.get("host_name"):
            hosts = net_env.target_roles().get("hosts") or net_env.hosts or []
            candidates = [h for h in hosts if h != dns.get("host_name")]
            if candidates:
                gw["host_name"] = ctx.rng.choice(candidates)
        params_by_failure["dns_record_error"] = dns
        params_by_failure["host_incorrect_gateway"] = gw
        return params_by_failure

    symptom_desc = "Some hosts seem to be unreachable in the network."

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._injected_gateway: str | None = None

    def inject_fault(self, params: HostIncorrectGatewayParams):
        self._ipv4_snapshot = IPv4Snapshot.capture(
            self.runtime, params.host_name, "eth0"
        )
        new_gateway = params.new_gateway or derive_wrong_gateway(
            self.runtime, params.host_name
        )
        self._injected_gateway = new_gateway
        self._recovery_injected_gateway = new_gateway
        _keep_on_renewal(self, params.host_name, routers=new_gateway)
        address = self.runtime.get_host_ip(params.host_name, "eth0", with_prefix=True)
        _inject_ip_change(
            self.runtime,
            host_name=params.host_name,
            old_ip=address,
            new_ip=address,
            intf_name="eth0",
            new_gateway=new_gateway,
        )

    def recover_fault(self, params: HostIncorrectGatewayParams) -> dict:
        return _recover_ipv4(self, params.host_name)

    def verify_fault(self, params: HostIncorrectGatewayParams) -> dict:
        """Verify that the default route uses the injected wrong gateway."""
        route_line = self.runtime.exec(
            params.host_name, "ip route show default"
        ).strip()
        expected_gateway = params.new_gateway or self._injected_gateway
        if not expected_gateway:
            # Fresh instance after workflow inject: .254 derivation is idempotent
            # once the wrong gateway is already installed.
            try:
                expected_gateway = derive_wrong_gateway(self.runtime, params.host_name)
            except ValueError:
                expected_gateway = None
        verified = bool(expected_gateway) and expected_gateway in route_line
        return build_verify_result(
            self,
            verified,
            {
                "host": params.host_name,
                "route_line": route_line,
                "expected_gateway": expected_gateway,
            },
        )

    def oracle_playbook(self, params: HostIncorrectGatewayParams) -> OraclePlaybook:
        host = params.host_name

        def static_wrong_gateway(o: str) -> bool:
            gw = default_gateway(o.split(_BOOT_MARK)[0])
            references = {boot_gateway(o), lease_option(o, "routers")} - {None}
            return bool(gw) and bool(references) and gw not in references

        def gateway_probe(out):
            gw = default_gateway(out.get("cfg", "").split(_BOOT_MARK)[0])
            gw = gw or "0.0.0.0"
            return {
                "host_name": host,
                "command": f"ping -c 2 -W 1 {gw} 2>&1 | tail -2; ip neigh show {gw}",
                "timeout": 15,
            }

        return OraclePlaybook(
            finding=(
                f"The default route on {host} points at a local, statically set "
                "next hop that no router answers for, so off-subnet traffic is lost."
            ),
            steps=[
                shell(
                    host,
                    running_vs_boot_cmd(),
                    f"Compare the default route of {host} with its boot config and "
                    "any DHCP lease.",
                    Check(
                        "a provisioned or leased gateway is known and the "
                        "default gateway is neither",
                        static_wrong_gateway,
                    ),
                    evidence=True,
                    save_as="cfg",
                ),
                OracleStep(
                    "Probe the configured default gateway.",
                    "exec_shell",
                    gateway_probe,
                    all_of(
                        contains(r" 0 received|100% packet loss", "no reply"),
                        lacks(r"lladdr", "no node answers ARP for it"),
                    ),
                    evidence=True,
                ),
            ],
        )


# ==========================================
# Failure: Incorrect Host netmask
# ==========================================


class HostIncorrectNetmaskParams(BaseModel):
    """Parameters for injecting an incorrect params.host_name netmask fault."""

    host_name: str = Field(description="Target host name.")
    netmask_prefix: int = Field(default=8, description="Incorrect prefix length.")


class HostIncorrectNetmask(_HostInterfaceIPv4Failure):
    failure_domain = FailureDomain.ADDRESSING_NEIGHBOR_NAMING

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.addressing_neighbor_naming import addressing_probes as probes

        return CustomProbes(
            baseline=probes.netmask_baseline,
            symptom=probes.netmask_offsubnet_unreachable,
        )

    root_cause_name = "host_incorrect_netmask"
    description = "Host netmask/prefix length is incorrect."
    TAGS = ["pc", "frr"]
    Params = HostIncorrectNetmaskParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        params = endpoint_target(ctx)
        params["netmask_prefix"] = "8"
        return params

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        host = inject.get("host_name")
        if not host:
            raise ValueError("A target host is required for a netmask change.")
        neighbors = widened_prefix_neighbors(
            ctx.net_env, host, int(inject.get("netmask_prefix") or 8)
        )
        if neighbors == []:
            raise ValueError(
                f"{cls.root_cause_name} on {host}: no lab address outside its "
                "subnet lies in the widened prefix, so the mask misdirects no traffic"
            )

    symptom_desc = "Some hosts seem to be unreachable in the network."

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self.netmask_prefix = 8

    def inject_fault(self, params: HostIncorrectNetmaskParams):
        self._ipv4_snapshot = IPv4Snapshot.capture(
            self.runtime, params.host_name, "eth0"
        )
        old_ip = self.runtime.get_host_ip(params.host_name, "eth0", with_prefix=True)
        if not old_ip:
            raise ValueError(f"Missing IPv4 address for {params.host_name}:eth0")
        ip_part = old_ip.split("/")[0]
        new_ip = f"{ip_part}/{params.netmask_prefix}"
        self._recovery_injected_ip = new_ip
        _keep_on_renewal(self, params.host_name, **_renewal_address(new_ip))
        _inject_ip_change(
            self.runtime,
            host_name=params.host_name,
            old_ip=old_ip,
            new_ip=new_ip,
            intf_name="eth0",
            new_gateway=self.runtime.get_default_gateway(params.host_name),
        )

    def verify_fault(self, params: HostIncorrectNetmaskParams) -> dict:
        """Verify that eth0 carries the injected ``netmask_prefix``."""
        current_ip = _read_host_ipv4(self.runtime, params.host_name, "eth0")
        prefix = (
            int(current_ip.split("/")[1]) if current_ip and "/" in current_ip else None
        )
        return build_verify_result(
            self,
            prefix == params.netmask_prefix,
            {
                "host": params.host_name,
                "current_ip": current_ip,
                "expected_prefix": params.netmask_prefix,
                "actual_prefix": prefix,
            },
        )

    def oracle_playbook(self, params: HostIncorrectNetmaskParams) -> OraclePlaybook:
        return netmask_oracle_playbook(
            self.net_env, params.host_name, int(params.netmask_prefix)
        )


# ==========================================
# Failure: Incorrect Host DNS resolvers
# =========================================


class HostIncorrectDNSParams(BaseModel):
    """Parameters for injecting an incorrect DNS resolver fault."""

    host_name: str = Field(description="Target host name.")
    fake_dns_ip: str | None = Field(
        default=None,
        description=(
            "Incorrect DNS IP. Defaults to an unused address next to the host's "
            "real resolver, like a stale or mistyped resolver entry."
        ),
    )


class HostIncorrectDNS(HostFailure):
    failure_domain = FailureDomain.ADDRESSING_NEIGHBOR_NAMING
    symptom_probe = "http_by_name"
    symptom_class = "unreachable"
    root_cause_name = "host_incorrect_dns"
    description = "Host is configured with an incorrect DNS resolver."
    TAGS = ["dns"]

    Params = HostIncorrectDNSParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return endpoint_target(ctx)

    symptom_desc = "Some hosts are unable to access web services."

    def _resolver(self, params: HostIncorrectDNSParams, resolv: str) -> str:
        if params.fake_dns_ip:
            return params.fake_dns_ip
        servers = re.findall(r"^\s*nameserver\s+(\d+\.\d+\.\d+\.\d+)", resolv, re.M)
        real = next((ip for ip in servers if not ip.startswith("127.")), None)
        real = real or self.runtime.get_default_gateway(params.host_name)
        if not real:
            raise ValueError(f"No resolver or gateway on {params.host_name}")
        return unused_address_near(self.runtime, real)

    def inject_fault(self, params: HostIncorrectDNSParams):
        self._dns_snapshots = [
            FileSnapshot.capture(self.runtime, params.host_name, path)
            for path in (
                "/etc/resolv.conf",
                "/etc/hosts",
                "/etc/dhcp/dhclient-enter-hooks.d/nameservers",
            )
        ]
        resolv = self.runtime.exec(params.host_name, "cat /etc/resolv.conf 2>/dev/null")
        fake = self._resolver(params, resolv)
        self._fake_dns_ip = fake
        # Swap only the nameserver entries; search and options stay as they were.
        lines = [
            line for line in resolv.splitlines() if not line.startswith("nameserver")
        ]
        self.runtime.exec(
            params.host_name,
            # dhclient rewrites resolv.conf at lease renewal. Keep the same
            # incorrect resolver in its renewal path on DHCP-backed hosts.
            "if test -d /etc/dhcp/dhclient-enter-hooks.d; then "
            "printf '%s\\n' 'new_domain_name_servers=\""
            f"{fake}"
            "\"' > /etc/dhcp/dhclient-enter-hooks.d/nameservers; fi; "
            # Drop static hosts overrides so name lookups must use DNS.
            "sed -i -E '/\\sweb0\\.(local|pod0)\\s*$/d' /etc/hosts 2>/dev/null || true; "
            "sed -i -E '/\\swebserver/d' /etc/hosts 2>/dev/null || true",
        )
        # Install the renewal override before changing the live resolver, so
        # a lease renewal between the two writes cannot restore the real DNS.
        self.runtime.write_file(
            params.host_name,
            "/etc/resolv.conf",
            "\n".join([*lines, f"nameserver {fake}"]) + "\n",
        )

    def recover_fault(self, params: HostIncorrectDNSParams) -> dict:
        snapshots = getattr(self, "_dns_snapshots", None)
        if snapshots is None:
            return build_verify_result(
                self, False, {"error": "Pre-injection DNS state is unavailable."}
            )
        for snapshot in reversed(snapshots):
            snapshot.restore(self.runtime, params.host_name)
        return build_verify_result(self, True, {"host": params.host_name})

    def verify_fault(self, params: HostIncorrectDNSParams) -> dict:
        """Verify the incorrect-DNS fault by checking /etc/resolv.conf contains the fake DNS IP."""
        resolv = self.runtime.exec(
            params.host_name, "cat /etc/resolv.conf 2>/dev/null || echo ''"
        )
        fake = params.fake_dns_ip or getattr(self, "_fake_dns_ip", None)
        verified = bool(fake) and f"nameserver {fake}" in resolv
        return build_verify_result(
            self,
            verified,
            {
                "host": params.host_name,
                "fake_dns_ip": fake,
                "resolv_conf": resolv.strip(),
            },
        )

    def oracle_playbook(self, params: HostIncorrectDNSParams) -> OraclePlaybook:
        return dns_oracle_playbook(self.net_env, params.host_name)
