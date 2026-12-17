import ipaddress
import re
import shlex

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.routing_control_plane.bgp_oracle import withdrawal_playbook
from nika.failures.support.benchmark_targets import (
    choice,
    first,
    require_role_member,
    role_subset,
)
from nika.failures.support.bgp import bgp_provider
from nika.failures.support.frr import frr_config_command, frr_save_config
from nika.failures.support.inject_resolve import resolve_victim_host_ip
from nika.failures.support.oracle import OraclePlaybook
from nika.platforms.fault_ops import router_fault_ops
from nika.runtime.base import RuntimeCapabilityError


def _srl_flat_config(runtime, host: str, path: str) -> tuple[str, ...]:
    output = runtime.exec(host, "sr_cli " + shlex.quote(f"info flat {path}"))
    return tuple(
        sorted(
            line.strip()
            for line in output.splitlines()
            if line.strip().startswith("set ")
        )
    )


class BGPMissingAdvertiseParams(BaseModel):
    """Parameters for injecting a BGP missing route advertisement fault."""

    host_name: str = Field(description="Target router host name.")
    prefix: str | None = Field(
        default=None,
        description="Optional BGP prefix to withdraw (ISP originators).",
    )
    symptom_host: str | None = Field(
        default=None,
        description="Optional probe source host for symptom checks.",
    )
    probe_dst_ip: str | None = Field(
        default=None,
        description="Optional probe destination IP for symptom checks.",
    )
    peer_host: str | None = Field(
        default=None,
        description="Optional peer/stub host near the victim originator.",
    )


class BGPMissingAdvertise(HostFailure):
    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    # Remote speakers lose the route; alternate paths may preserve reachability.
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.routing_control_plane import bgp_route_probes as probes

        return CustomProbes(
            baseline=probes.advertisement_baseline,
            symptom=probes.advertisement_withdrawn,
        )

    root_cause_name = "bgp_missing_route_advertisement"
    CONFUSABLE_WITH = (
        "bgp_prefix_list_length_mismatch",
        "lb_advertisement_missing",
        "rib_fib_inconsistency",
        "bgp_asn_misconfig",
    )
    description = "An expected BGP route advertisement is missing."
    effect_property = "reachability"
    TAGS = ["bgp"]
    supported_backends = ("kathara", "containerlab")
    native_router_operations = frozenset(
        {"bgp_networks", "withdraw_bgp_network", "save_config", "restore_config"}
    )

    Params = BGPMissingAdvertiseParams

    BENCHMARK_TARGET_ROLE = "bgp_originators"

    def withdrawal_prefixes(self, params: BGPMissingAdvertiseParams) -> set[str] | None:
        """Network statements this failure withdraws, or all origins for redistribution."""
        if params.prefix:
            return {str(ipaddress.ip_network(params.prefix, strict=False))}
        ops = router_fault_ops(self, params.host_name)
        if ops is not None:
            return set(ops.bgp_networks()) or None
        if self.lab_backend != "kathara" or self._is_enterprise_branch():
            return None
        cfg = self.runtime.exec(
            params.host_name, "vtysh -c 'show running-config' 2>/dev/null"
        )
        return self._frr_networks(cfg) or None

    @staticmethod
    def _frr_networks(cfg: str) -> set[str]:
        prefixes = set()
        in_bgp = False
        for line in cfg.splitlines():
            text = line.lstrip()
            if text.startswith("router bgp"):
                in_bgp = True
                continue
            if text.startswith("router "):
                in_bgp = False
            if in_bgp and text.startswith("network ") and " area " not in text:
                tokens = text[len("network ") :].split()
                if tokens:
                    prefixes.add(tokens[0])
        return prefixes

    @classmethod
    def benchmark_inject_params(cls, ctx):
        isp = ctx.net_env.isp_bgp_capability()
        if isp is not None:
            return isp.advertisement_target(ctx, cls.required_protocols)
        advertise_pool = role_subset(ctx.router_pool, ctx.roles, "bgp_originators")
        return {
            "host_name": choice(
                ctx.rng, advertise_pool, first(advertise_pool) or ctx.router0
            )
        }

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        isp = ctx.net_env.isp_bgp_capability()
        if isp is not None:
            return isp.advertisement_options(ctx, base, cls.required_protocols)
        return super().benchmark_inject_options(ctx, base)

    @classmethod
    def enrich_benchmark_symptom_params(cls, ctx, params):
        if params.get("symptom_host") and params.get("probe_dst_ip"):
            return
        router = params.get("host_name")
        isp = ctx.net_env.isp_bgp_capability()
        if not router or isp is None:
            return
        prefix = params.get("prefix") or isp.originated_prefix_for(router)
        if not prefix:
            return
        for key, value in isp.bgp_prefix_symptom_targets(router, prefix).items():
            params.setdefault(key, value)

    @classmethod
    def routing_validation_handler(cls):
        from nika.net_env.experiment_spec import RoutingFailureCheck
        from nika.net_env.routing_checks import (
            FailureCheckHandler,
            business_flows,
            fault_contract,
            ibgp_check_name,
            next_ibgp_occurrence,
        )

        def _build(design, case, ctx):
            failure, params = case["failure"], case["inject"]
            occurrence = next_ibgp_occurrence(ctx, failure, params)
            if occurrence is None:
                return None
            target = params["host_name"]
            if not any(
                o.device == target and o.prefix == params["prefix"]
                for o in design.env.bgp_plan.originated
            ):
                raise ValueError(
                    "Benchmark withdrawal must name an original owned prefix"
                )
            failed = business_flows(design.healthy, target)
            return RoutingFailureCheck(
                name=ibgp_check_name(failure, occurrence),
                failure=failure,
                params=params,
                restore_nodes=(target,),
                requirements=fault_contract(design.healthy, failed, set()),
                expected_failed_ids=tuple(sorted(failed)),
                unconstrained_ids=(),
            )

        return FailureCheckHandler(build=_build, bgp_modes=frozenset({"ibgp_rr"}))

    @staticmethod
    def validate_confusable_target(net_env, params):
        """A withdrawal needs a declared origin even on an untargeted neighbor run."""
        host = params.get("host_name")
        if not host or params.get("prefix"):
            return
        attached = getattr(getattr(net_env, "topology", None), "leaf_nodes", None)
        if (
            attached
            and getattr(net_env, "kubernetes_nodes", None)
            and host not in attached
        ):
            raise ValueError(f"{host} originates no Kubernetes access networks")
        routers = getattr(net_env, "sonic_routers", None)
        if isinstance(routers, dict) and host in routers:
            config = routers[host].frr_conf
            blocks = re.findall(r"^router bgp \d+.*\n((?:[ \t].*\n)*)", config, re.M)
            if blocks and not any(
                re.search(r"^ +network \S+", block, re.M) for block in blocks
            ):
                raise ValueError(f"{host} has no SONiC BGP network to withdraw")

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        host_name = inject.get("host_name")
        if not host_name:
            return
        isp = ctx.net_env.isp_bgp_capability()
        originators = isp.advertising_routers() if isp is not None else None
        if originators is None:
            if not ctx.net_env.target_roles().get("bgp_originators"):
                raise ValueError(
                    f"{cls.root_cause_name}: no router on {ctx.scenario} "
                    "announces a BGP network statement"
                )
            require_role_member(
                ctx,
                cls.root_cause_name,
                host_name,
                "bgp_originators",
                reason="has no BGP network statement",
            )
        elif originators and host_name not in originators:
            raise ValueError(
                f"{cls.root_cause_name} host_name={host_name!r} is "
                f"not a BGP originator on {ctx.scenario}; use one of: {originators}"
            )

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._inject_mode: str | None = None
        self._withdrawn_prefix: str | None = None

    def oracle_playbook(self, params: BGPMissingAdvertiseParams) -> OraclePlaybook:
        return withdrawal_playbook(
            self.net_env, params, enterprise=self._is_enterprise_branch()
        )

    def _is_enterprise_branch(self) -> bool:
        net_env = getattr(self, "net_env", None)
        cap_fn = getattr(net_env, "branch_overlay_capability", None)
        return callable(cap_fn) and cap_fn() is not None

    def inject_fault(self, params: BGPMissingAdvertiseParams):
        host = params.host_name
        ops = bgp_provider(self, host, "inject_fault")
        if ops is not None:
            self._advertise_native_config = ops.save_config()
            self._advertise_networks = ops.bgp_networks()
        elif self.lab_backend == "containerlab":
            self._advertise_srl = {
                path: _srl_flat_config(self.runtime, host, path)
                for path in ("routing-policy", "network-instance default protocols bgp")
            }
            if not self._advertise_srl["network-instance default protocols bgp"]:
                raise RuntimeCapabilityError(
                    f"Cannot snapshot BGP configuration on {host!r} before withdrawal."
                )
            prefix = self._resolve_withdraw_prefix(params)
            self._withdrawn_prefix = prefix
            self._inject_mode = "srl_prefix"
            self.runtime.srl_withdraw_bgp_prefix(host, prefix)
            self.logger.info(
                f"Injected BGP missing route on {host} (SRL export-policy block for {prefix})."
            )
            return
        else:
            self._advertise_running = self.runtime.exec(
                host, "vtysh -c 'show running-config'"
            )
            if self._is_enterprise_branch():
                self._inject_missing_adv_enterprise_redistribute(params)
                return

        # Withdraw exactly the origins captured for recovery. A second read
        # could include routes that were absent from the saved configuration.
        if params.prefix:
            prefixes = [str(ipaddress.ip_network(params.prefix, strict=False))]
        elif ops is not None:
            prefixes = sorted(set(self._advertise_networks))
        else:
            prefixes = sorted(self._frr_networks(self._advertise_running))
        provider = f"{ops.profile} " if ops is not None else ""
        if not prefixes:
            suffix = f" ({ops.profile})" if ops is not None else ""
            raise RuntimeCapabilityError(
                f"{type(self).__name__}: no BGP network statements on {host!r} to withdraw{suffix}."
            )
        if ops is not None:
            for prefix in prefixes:
                ops.withdraw_bgp_network(prefix)
        else:
            asn = self.runtime.frr_get_bgp_asn_number(host)
            remove = [f"no network {prefix}" for prefix in prefixes]
            self.runtime.exec(
                host,
                frr_config_command(
                    f"router bgp {asn}", *remove, "address-family ipv4 unicast", *remove
                ),
            )
            self._refresh_advertisements(host)

        mode = "prefix" if params.prefix else "bgp_network"
        self._inject_mode = f"native_{mode}" if ops is not None else mode
        if len(prefixes) == 1:
            self._withdrawn_prefix = prefixes[0]
        target = (
            f"network {prefixes[0]}" if params.prefix else f"BGP networks {prefixes}"
        )
        self.logger.info(
            f"Injected BGP missing route on {host} ({provider}withdrew {target})."
        )

    def _refresh_advertisements(self, host: str) -> None:
        frr_save_config(self.runtime, host)
        self.runtime.exec(
            host, "vtysh -c 'clear ip bgp * soft out' 2>/dev/null || true"
        )

    def _resolve_withdraw_prefix(self, params: BGPMissingAdvertiseParams) -> str:
        if params.prefix:
            return str(ipaddress.ip_network(params.prefix, strict=False))
        return str(
            ipaddress.ip_network(
                resolve_victim_host_ip(self.runtime, params.host_name),
                strict=False,
            )
        )

    def _redistributing_vrfs(self) -> list[str]:
        """BGP VRF instances in the snapshot that redistribute connected routes."""
        vrfs: list[str] = []
        vrf = None
        for line in self._advertise_running.splitlines():
            if not line.startswith(" "):
                header = re.match(r"router bgp \d+ vrf (\S+)", line)
                vrf = header.group(1) if header else None
            elif vrf and line.strip() == "redistribute connected" and vrf not in vrfs:
                vrfs.append(vrf)
        return vrfs

    def _inject_missing_adv_enterprise_redistribute(
        self, params: BGPMissingAdvertiseParams
    ) -> None:
        asn = self.runtime.frr_get_bgp_asn_number(params.host_name)
        # Overlay VRFs advertise LAN prefixes via redistribute connected. Edit
        # only the VRF instances the router has: entering a missing one would
        # create an empty instance that was not there before the fault.
        vrfs = self._redistributing_vrfs()
        if not vrfs:
            raise RuntimeCapabilityError(
                f"{params.host_name!r} has no BGP VRF that redistributes "
                "connected routes."
            )
        lines: list[str] = []
        for vrf in vrfs:
            lines += [
                f"router bgp {asn} vrf {vrf}",
                "address-family ipv4 unicast",
                "no redistribute connected",
                "exit",
                "exit",
            ]
        cmd = frr_config_command(*lines)
        self.runtime.exec(params.host_name, f"{cmd} 2>/dev/null || true")
        self._refresh_advertisements(params.host_name)
        self._inject_mode = "redistribute"
        self.logger.info(
            f"Injected BGP missing route on {params.host_name} "
            "(disabled redistribute connected under BGP VRFs)."
        )

    def recover_fault(self, params: BGPMissingAdvertiseParams) -> dict:
        host = params.host_name
        ops = router_fault_ops(self, host)
        if self.lab_backend == "containerlab" and ops is None:
            snapshot = getattr(self, "_advertise_srl", None)
            if snapshot is None:
                return build_verify_result(
                    self, False, {"error": "no_recovery_snapshot"}
                )
            from nika.service.containerlab.srl_api import (
                BGP_EXPORT_POLICY,
                BGP_EXPORT_PREFIX_SET,
            )

            if all(
                _srl_flat_config(self.runtime, host, path) == config
                for path, config in snapshot.items()
            ):
                return build_verify_result(
                    self, True, {"host": host, "configuration_restored": True}
                )
            peers = {
                match[1]
                for line in snapshot["network-instance default protocols bgp"]
                if (
                    match := re.match(
                        r"set /\s*network-instance default protocols bgp neighbor (\S+)",
                        line,
                    )
                )
            }
            commands = []
            for peer in sorted(peers):
                af = f"/network-instance default protocols bgp neighbor {peer} afi-safi ipv4-unicast"
                existed = any(
                    re.match(
                        rf"set /\s*network-instance default protocols bgp neighbor {re.escape(peer)} afi-safi ipv4-unicast(?: |$)",
                        line,
                    )
                    for line in snapshot["network-instance default protocols bgp"]
                )
                # Remove the AF container when injection created it for an inherited policy.
                commands.append(f"delete {af}" + (" export-policy" if existed else ""))
            commands += [
                f"delete /routing-policy policy {BGP_EXPORT_POLICY}",
                f"delete /routing-policy prefix-set {BGP_EXPORT_PREFIX_SET}",
            ]
            for config in snapshot.values():
                commands.extend(line.removeprefix("set ") for line in config)
            script = (
                "sr_cli <<'NIKA_RECOVER'\nenter candidate\n"
                + "\n".join(commands)
                + "\ncommit now\nNIKA_RECOVER"
            )
            self.runtime.exec(host, script)
            restored = all(
                _srl_flat_config(self.runtime, host, path) == text
                for path, text in snapshot.items()
            )
        elif ops is not None:
            if not hasattr(self, "_advertise_native_config"):
                return build_verify_result(
                    self, False, {"error": "no_recovery_snapshot"}
                )
            ops.restore_config(self._advertise_native_config)
            restored = set(ops.bgp_networks()) == set(self._advertise_networks)
        else:
            snapshot = getattr(self, "_advertise_running", None)
            if snapshot is None:
                return build_verify_result(
                    self, False, {"error": "no_recovery_snapshot"}
                )

            def original_statements(config):
                statements = []
                router = None
                family = None
                for line in config.splitlines():
                    text = line.strip()
                    if line.startswith("router bgp "):
                        router, family = text, None
                    elif line and not line[0].isspace():
                        router, family = None, None
                    elif router and text.startswith("address-family "):
                        family = text
                    elif text == "exit-address-family":
                        family = None
                    elif router and (
                        (
                            self._is_enterprise_branch()
                            and text.startswith("redistribute connected")
                        )
                        or (
                            not self._is_enterprise_branch()
                            and text.startswith("network ")
                            and (
                                not params.prefix
                                or text.split()[1]
                                == str(
                                    ipaddress.ip_network(params.prefix, strict=False)
                                )
                            )
                        )
                    ):
                        statements.append((router, family, text))
                return statements

            statements = original_statements(snapshot)
            for router, family, statement in statements:
                lines = [router, *([family] if family else []), statement]
                self.runtime.exec(host, frr_config_command(*lines))
            frr_save_config(self.runtime, host)
            running = self.runtime.exec(host, "vtysh -c 'show running-config'")
            restored = bool(statements) and set(statements).issubset(
                original_statements(running)
            )
        return build_verify_result(
            self,
            bool(restored),
            {"host": host, "configuration_restored": bool(restored)},
        )

    def verify_fault(self, params: BGPMissingAdvertiseParams) -> dict:
        """Verify the withdrawal against the source of routes for this router."""
        host = params.host_name
        ops = bgp_provider(self, host, "verify_fault")
        mode = self._inject_mode
        prefix = params.prefix or self._withdrawn_prefix
        if ops is not None:
            mode = mode or ("native_prefix" if params.prefix else "native_bgp_network")
            networks = ops.bgp_networks()
            if mode == "native_prefix" and prefix:
                prefix = str(ipaddress.ip_network(prefix, strict=False))
                verified = prefix not in networks
                details = {"prefix": prefix}
            else:
                verified = len(networks) == 0
                details = {"bgp_network_count": len(networks), "networks": networks}
        elif self.lab_backend == "containerlab":
            mode = mode or "srl_prefix"
            prefix = self._withdrawn_prefix or self._resolve_withdraw_prefix(params)
            verified = self.runtime.srl_bgp_prefix_withdrawn(host, prefix)
            details = {"prefix": prefix}
        else:
            if mode is None:
                mode = (
                    "redistribute"
                    if self._is_enterprise_branch()
                    else ("prefix" if params.prefix else "bgp_network")
                )
            cfg = self.runtime.exec(host, "vtysh -c 'show running-config'")
            # Each withdrawal leaves the BGP instance in place, so its absence
            # means that the configuration could not be read.
            if not re.search(r"^router bgp ", cfg, re.M):
                verified = False
                details = {"error": "BGP configuration is unreadable"}
            elif mode == "redistribute":
                count = len(re.findall(r"^\s*redistribute connected", cfg, re.M))
                verified = count == 0
                details = {"redistribute_connected_count": count}
            elif mode == "prefix" and prefix:
                prefix = str(ipaddress.ip_network(prefix, strict=False))
                # Match BGP network line only (not OSPF ``network … area``).
                present = prefix in self._frr_networks(cfg)
                verified = not present
                details = {"prefix": prefix, "network_present": present}
            else:
                networks = self._frr_networks(cfg)
                verified = not networks
                details = {"bgp_network_count": len(networks)}
        return build_verify_result(
            self, verified, {"host": host, "mode": mode, **details}
        )
