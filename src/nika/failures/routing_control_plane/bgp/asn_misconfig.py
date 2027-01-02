import re

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.rca import node_resource
from nika.failures.routing_control_plane.bgp.peers import symmetric_bgp_peer
from nika.failures.routing_control_plane.bgp_oracle import (
    asn_playbook,
    external_interfaces,
    upstream_asn,
)
from nika.failures.support.bgp import bgp_provider
from nika.failures.support.frr import frr_config_command
from nika.failures.support.oracle import OraclePlaybook, vtysh
from nika.failures.support.recovery import FileSnapshot
from nika.failures.support.srlinux import srl_api
from nika.net_env.experiment_spec import RoutingFailureCheck
from nika.net_env.routing_checks import (
    FailureCheckHandler,
    fault_contract,
    ibgp_check_name,
    next_ibgp_occurrence,
    session_impact,
)
from nika.net_env.synthesis.changes import DesignChange
from nika.platforms.fault_ops import (
    RouterFaultOps,
    platform_fault_ops,
    router_fault_ops,
)
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.polling import wait_until

# bgp_asn_misconfig moves the local ASN by this fixed offset.
ASN_MISCONFIG_OFFSET = 600


class BGPAsnMisconfigParams(BaseModel):
    """Parameters for injecting a BGP ASN misconfiguration fault."""

    host_name: str = Field(description="Target router host name.")


class BGPAsnMisconfig(HostFailure):
    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.routing_control_plane import bgp_probes as probes

        return CustomProbes(
            baseline=probes.bgp_baseline, symptom=probes.bgp_bad_peer_as
        )

    root_cause_name = "bgp_asn_misconfig"
    root_cause_resource_match = "any"
    # SR Linux splits gNMI payloads at byte boundaries, including inside "default".
    NATIVE_LOG_KEYWORDS = (r"(\{part#[0-9]+/[0-9]+\} )fault_bgp_export",)
    NATIVE_LOG_COPIES = tuple(
        (
            f"/var/log/srlinux/debug/ramdisk/{name}.log",
            f"/var/log/srlinux/debug/shadow/{name}.log.shadow",
        )
        for name in ("sr_cli", "trace_events_gnmi")
    )
    CONFUSABLE_WITH = (
        "bgp_address_family_not_activated",
        "bgp_acl_block",
        "bgp_missing_route_advertisement",
    )
    description = "BGP local ASN is misconfigured relative to peer expectation."
    effect_protocol = "bgp"
    TAGS = ["bgp"]
    supported_backends = ("kathara", "containerlab")
    native_router_operations = frozenset({"bgp_asn", "set_bgp_asn"})

    Params = BGPAsnMisconfigParams
    BENCHMARK_COORDINATES = frozenset({"bgp_acl_block"})

    @classmethod
    def routing_validation_handler(cls) -> FailureCheckHandler:
        def _build(design, case, ctx):
            failure, params = case["failure"], case["inject"]
            occurrence = next_ibgp_occurrence(ctx, failure, params)
            if occurrence is None:
                return None
            target = params["host_name"]
            asn = next(
                n.asn for n in design.env.bgp_plan.nodes if n.device_name == target
            )
            old = f"router bgp {asn}\n"
            new = f"router bgp {asn + ASN_MISCONFIG_OFFSET}\n"
            failed, uncertain = session_impact(design, target, acl=False)
            return RoutingFailureCheck(
                name=ibgp_check_name(failure, occurrence),
                failure=failure,
                params=params,
                restore_nodes=(target,),
                requirements=fault_contract(design.healthy, failed, uncertain),
                expected_failed_ids=tuple(sorted(failed)),
                unconstrained_ids=tuple(sorted(uncertain)),
                static_edits={target: (old, new)},
                changes=(
                    DesignChange(
                        kind="local_asn",
                        node=target,
                        asn=asn + ASN_MISCONFIG_OFFSET,
                    ),
                ),
            )

        return FailureCheckHandler(build=_build, bgp_modes=frozenset({"ibgp_rr"}))

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": ctx.router0}

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        from nika.failures.support.benchmark_targets import node_target_options

        return node_target_options(cls, ctx, base, node=base["host_name"])

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.failures.support.benchmark_targets import require_node_capability

        # Transit routers without BGP (enterprise ISP cores) have no session.
        require_node_capability(
            ctx, cls.root_cause_name, inject.get("host_name"), "bgp"
        )

    @classmethod
    def coordinate_benchmark_inject(cls, ctx, params_by_failure):
        # Misconfigure a BGP router other than the ACL-blocked one.
        acl = dict(params_by_failure["bgp_acl_block"])
        asn = dict(params_by_failure["bgp_asn_misconfig"])
        if acl.get("host_name") == asn.get("host_name"):
            routers = (
                ctx.net_env.target_roles().get("routers") or ctx.net_env.routers or []
            )
            identities = ctx.net_env.machine_identities
            alternatives = [
                r
                for r in routers
                if r != acl.get("host_name")
                and r in identities
                and "bgp" in identities[r].capabilities
            ]
            if alternatives:
                asn["host_name"] = ctx.rng.choice(alternatives)
        params_by_failure["bgp_asn_misconfig"] = asn
        return params_by_failure

    symptom_desc = "Some hosts are experiencing connectivity issues."

    def root_cause_resources(self, params: BGPAsnMisconfigParams):
        peer = symmetric_bgp_peer(self.net_env, params.host_name)
        if peer is not None:
            return [node_resource(params.host_name), node_resource(peer)]
        return [node_resource(params.host_name)]

    def oracle_playbook(self, params: BGPAsnMisconfigParams) -> OraclePlaybook:
        return asn_playbook(self.net_env, params.host_name)

    def inject_fault(self, params: BGPAsnMisconfigParams):
        ops = bgp_provider(self, params.host_name, "inject_fault")
        if ops is not None:
            self._inject_asn_misconfig_native(params, ops)
        elif self.lab_backend == "containerlab":
            self._inject_asn_misconfig_containerlab(params)
        else:
            self._inject_asn_misconfig_kathara(params)

    def _inject_asn_misconfig_containerlab(self, params: BGPAsnMisconfigParams) -> None:
        as_number = platform_fault_ops(self, params.host_name, "bgp_asn").bgp_asn()
        self._orig_asn = as_number
        wrong_asn = as_number + ASN_MISCONFIG_OFFSET
        bgp = self._srl_bgp_config(params.host_name)
        groups = {group["group-name"]: group for group in bgp.get("group", [])}
        self._asn_srl_multihop = {}
        commands = []
        for neighbor in bgp.get("neighbor", []):
            group = groups.get(neighbor.get("peer-group"), {})
            peer_as = neighbor.get("peer-as", group.get("peer-as"))
            multihop = {**group.get("multihop", {}), **neighbor.get("multihop", {})}
            if (
                peer_as != as_number
                or neighbor.get("local-as", group.get("local-as"))
                or multihop.get("admin-state") == "enable"
            ):
                continue
            peer = neighbor["peer-address"]
            self._asn_srl_multihop[peer] = neighbor.get("multihop", {})
            path = f"/network-instance default protocols bgp neighbor {peer} multihop"
            # Renumbering infers eBGP, enabling the single-hop connected check
            # and lowering TTL from 64 to 1. Preserve the iBGP transport so the
            # peer can receive and refuse the wrong-AS OPEN.
            commands.extend([f"{path} admin-state enable", f"{path} maximum-hops 64"])
        srl_api(self.runtime).srl_configure(
            params.host_name,
            *commands,
            f"/network-instance default protocols bgp autonomous-system {wrong_asn}",
        )
        self._wrong_asn = wrong_asn
        self.logger.info(
            f"Injected BGP ASN misconfiguration on {params.host_name} "
            f"from ASN {as_number} to {wrong_asn} (SRL)."
        )

    def _srl_bgp_config(self, host: str) -> dict:
        data = srl_api(self.runtime).srl_read(
            host, "network-instance default protocols bgp", state=False
        )
        return data["network-instance"][0]["protocols"]["bgp"]

    def _recover_srl_asn(self, host: str, original: int) -> bool:
        bgp = self._srl_bgp_config(host)
        neighbors = {n["peer-address"]: n for n in bgp.get("neighbor", [])}
        saved = getattr(self, "_asn_srl_multihop", {})
        commands = []
        if bgp["autonomous-system"] != original:
            commands.append(
                f"/network-instance default protocols bgp autonomous-system {original}"
            )
        for peer, before in saved.items():
            current = neighbors[peer].get("multihop", {})
            if current == before:
                continue
            path = f"/network-instance default protocols bgp neighbor {peer} multihop"
            if current:
                commands.append(f"delete {path}")
            commands.extend(f"{path} {key} {value}" for key, value in before.items())
        if commands:
            srl_api(self.runtime).srl_configure(host, *commands)
            bgp = self._srl_bgp_config(host)
            neighbors = {n["peer-address"]: n for n in bgp.get("neighbor", [])}
        return bgp["autonomous-system"] == original and all(
            neighbors[peer].get("multihop", {}) == before
            for peer, before in saved.items()
        )

    def _inject_asn_misconfig_kathara(self, params: BGPAsnMisconfigParams) -> None:
        as_number = self.runtime.frr_get_bgp_asn_number(params.host_name)
        self._asn_running_config = self.runtime.exec(
            params.host_name, "vtysh -c 'show running-config'", timeout=30
        )
        wrong_asn = as_number + ASN_MISCONFIG_OFFSET
        if external_interfaces(self._asn_running_config):
            # With remote-as external a different external number is legal.
            # Collide with the common upstream AS so peers reject the OPEN.
            summary = self.runtime.exec(
                params.host_name, vtysh("show bgp summary"), timeout=30
            )
            wrong_asn = upstream_asn(self._asn_running_config, summary) or wrong_asn
        self._asn_config_files = {}
        self._orig_asn = as_number
        # k8s_lab uses split FRR configs (/etc/frr/bgpd.conf); campus etc. use frr.conf.
        # Patch the on-disk config so it matches what the running bgpd will use.
        # Avoid shell "$vars" inside runtime.exec wrapping (quote escaping breaks loops).
        patched: list[str] = []
        for conf in ("/etc/frr/frr.conf", "/etc/frr/bgpd.conf"):
            exists = self.runtime.exec(
                params.host_name,
                f"test -f {conf} && echo yes || echo no",
                timeout=10,
            ).strip()
            if exists != "yes":
                continue
            self._asn_config_files[conf] = FileSnapshot.capture(
                self.runtime, params.host_name, conf
            )
            self.runtime.exec(
                params.host_name,
                f"sed -i -E 's/^router bgp [0-9]+/router bgp {wrong_asn}/' {conf}",
                timeout=10,
            )
            patched.append(conf)
        verify_files = self.runtime.exec(
            params.host_name,
            "grep -E '^router bgp' /etc/frr/frr.conf /etc/frr/bgpd.conf 2>/dev/null || true",
            timeout=10,
        )
        if not patched or f"router bgp {wrong_asn}" not in verify_files:
            raise RuntimeCapabilityError(
                f"{type(self).__name__}: could not patch BGP ASN files on "
                f"{params.host_name!r}: patched={patched!r} grep={verify_files!r}"
            )
        # FRR cannot renumber a live BGP instance in place, so delete it and
        # reload the patched config through vtysh. The daemons keep running:
        # killing them leaves watchfrr holding its pid lock, so a restart fails
        # and bgpd stays down instead of running with the wrong ASN (#265).
        # VRF instances depend on the default one and must be removed first.
        instances = [
            line.strip()
            for line in self.runtime.exec(
                params.host_name,
                "vtysh -c 'show running-config' 2>/dev/null | grep -E '^router bgp '",
                timeout=20,
            ).splitlines()
            if line.startswith("router bgp ")
        ]
        instances.sort(key=lambda line: " vrf " not in line)
        if instances:
            remove = " ".join(f"-c 'no {line}'" for line in instances)
            self.runtime.exec(
                params.host_name,
                f"vtysh -c 'configure terminal' {remove}",
                timeout=30,
            )
        for conf in patched:
            self.runtime.exec(params.host_name, f"vtysh -f {conf}", timeout=60)
        self._preserve_ibgp_transport(
            params.host_name, self._asn_running_config, as_number, wrong_asn
        )
        wait_until(lambda: self._running_asn(params.host_name) == wrong_asn, 45)
        running = self._running_asn(params.host_name)
        if running != wrong_asn:
            raise RuntimeCapabilityError(
                f"{type(self).__name__}: FRR on {params.host_name!r} "
                f"did not apply ASN change ({as_number} -> {wrong_asn}); "
                f"running={running}."
            )
        self._wrong_asn = wrong_asn
        self.logger.info(
            f"Injected BGP ASN misconfiguration on {params.host_name} from ASN {as_number} to {wrong_asn}."
        )

    def _preserve_ibgp_transport(self, host, config, original, wrong):
        """Keep loopback peers reachable when renumbering makes them external."""
        # Scope the edit to the original default instance. Both backends
        # recreate the instance from the original file during recovery.
        block = re.search(
            rf"^router bgp {original}\n((?:[ \t].*\n|!\n)*)", config, re.M
        )
        if not block:
            return
        body = block[1]
        peers = re.findall(rf"^ +neighbor ([0-9.]+) remote-as {original}$", body, re.M)
        commands = [
            f"neighbor {peer} ebgp-multihop 255"
            for peer in peers
            if re.search(
                rf"^ +neighbor {re.escape(peer)} update-source (?:lo|Loopback\d+)$",
                body,
                re.M,
            )
            and not re.search(
                rf"^ +neighbor {re.escape(peer)} (?:ebgp-multihop|ttl-security|local-as)\b",
                body,
                re.M,
            )
        ]
        if not commands:
            return
        output = self.runtime.exec(
            host,
            vtysh("configure terminal", f"router bgp {wrong}", *commands),
            timeout=30,
        )
        running = self.runtime.exec(host, vtysh("show running-config"))
        # FRR may omit the default maximum hop count in its rendering.
        applied = {line.strip() for line in running.splitlines()}
        if re.search(r"^%|^\[TIMEOUT\]", output, re.M) or any(
            command not in applied and command.removesuffix(" 255") not in applied
            for command in commands
        ):
            raise RuntimeCapabilityError(f"Could not preserve BGP transport on {host}")

    def _inject_asn_misconfig_native(
        self, params: BGPAsnMisconfigParams, ops: RouterFaultOps
    ) -> None:
        as_number = ops.bgp_asn()
        self._orig_asn = as_number
        self._native_config = ops.save_config()
        wrong_asn = as_number + ASN_MISCONFIG_OFFSET
        config = (
            ops.frr_shell(vtysh("show running-config"))
            if ops.profile == "sonic"
            else ""
        )
        ops.set_bgp_asn(wrong_asn)
        if config:
            self._preserve_ibgp_transport(
                params.host_name, config, as_number, wrong_asn
            )
        wait_until(lambda: ops.bgp_asn() == wrong_asn, 8)
        running = ops.bgp_asn()
        if running != wrong_asn:
            raise RuntimeCapabilityError(
                f"{type(self).__name__}: {ops.profile} on {params.host_name!r} "
                f"did not apply ASN change ({as_number} -> {wrong_asn}); "
                f"running={running}."
            )
        self._wrong_asn = wrong_asn
        self.logger.info(
            f"Injected BGP ASN misconfiguration on {params.host_name} "
            f"from ASN {as_number} to {wrong_asn} ({ops.profile})."
        )

    def recover_fault(self, params: BGPAsnMisconfigParams) -> dict:
        original = getattr(self, "_orig_asn", None)
        if original is None:
            return build_verify_result(self, False, {"error": "no_recovery_snapshot"})
        host = params.host_name
        if (ops := router_fault_ops(self, host)) is not None:
            try:
                ops.set_bgp_asn(original)
            except (RuntimeError, ValueError):
                # The change removes the BGP instance first. If it stopped
                # there, only the saved configuration can bring it back.
                ops.restore_config(self._native_config)
            restored = wait_until(lambda: ops.bgp_asn() == original, 30)
        elif self.lab_backend == "containerlab":
            restored = self._recover_srl_asn(host, original)
        else:
            pattern = r"^router bgp .+\n(?:[ \t].*\n|!\n)*"
            blocks = re.findall(pattern, self._asn_running_config, re.M)
            running = self.runtime.exec(host, "vtysh -c 'show running-config'")
            if (
                re.findall(pattern, running, re.M) == blocks
                and self._running_asn(host) == original
                and all(
                    snapshot.matches(self.runtime, host)
                    for snapshot in self._asn_config_files.values()
                )
            ):
                return build_verify_result(
                    self, True, {"host": host, "original_asn": original}
                )
            instances = sorted(
                re.findall(r"^router bgp .+$", running, re.M),
                key=lambda line: " vrf " not in line,
            )
            if instances:
                self.runtime.exec(
                    host, frr_config_command(*(f"no {line}" for line in instances))
                )
            # Reapply the original BGP instances, including every VRF and address family.
            for block in blocks:
                lines = [
                    line.strip() for line in block.splitlines() if line.strip() != "!"
                ]
                self.runtime.exec(host, frr_config_command(*lines))
            for snapshot in self._asn_config_files.values():
                snapshot.restore(self.runtime, host)
            restored = wait_until(lambda: self._running_asn(host) == original, 30)
            restored = restored and all(
                snapshot.matches(self.runtime, host)
                for snapshot in self._asn_config_files.values()
            )
            running = self.runtime.exec(host, "vtysh -c 'show running-config'")
            restored = restored and re.findall(pattern, running, re.M) == blocks
        return build_verify_result(
            self, bool(restored), {"host": host, "original_asn": original}
        )

    def _running_asn(self, host: str) -> int | None:
        """Local AS of the running bgpd, or ``None`` while it does not answer."""
        summary = self.runtime.exec(
            host, "vtysh -c 'show bgp summary json' 2>/dev/null"
        )
        match = re.search(r'"as"\s*:\s*(\d+)', summary)
        return int(match.group(1)) if match else None

    def verify_fault(self, params: BGPAsnMisconfigParams) -> dict:
        """FRR must run the injected ASN. Native and SR Linux also accept a changed ASN."""
        host = params.host_name
        ops = bgp_provider(self, host, "verify_fault")
        original = getattr(self, "_orig_asn", None)
        expected = getattr(self, "_wrong_asn", None)
        if ops is not None:
            try:
                running = ops.bgp_asn()
            except RuntimeCapabilityError:
                raise
            except Exception:  # noqa: BLE001 - treat query failure as no running ASN
                running = None
            changed = running is not None and running != original
        elif self.lab_backend == "containerlab":
            running = platform_fault_ops(self, host, "bgp_asn").bgp_asn()
            changed = running != original
        else:
            # The on-disk file is what injection wrote. Only running bgpd counts.
            running = self._running_asn(host)
            changed = False
        return build_verify_result(
            self,
            (expected is not None and running == expected)
            or (original is not None and changed),
            {
                "host": host,
                "orig_asn": original,
                "running_asn": running,
                "wrong_asn": expected,
            },
        )
