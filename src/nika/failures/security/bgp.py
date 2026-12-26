import ipaddress
import json
import re
import shlex
import time

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.support.benchmark_targets import (
    access_router_victim,
    require_role_member,
)
from nika.failures.support.frr import (
    FRR_CONF,
    FRR_DIR,
    frr_config_command,
    frr_config_without_housekeeping,
    frr_save_config,
)
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    all_of,
    compare,
    contains,
    shell,
    srl,
    srl_cli,
    vtysh,
)
from nika.failures.support.recovery import FileSnapshot, checked_exec
from nika.failures.support.srlinux import srl_api
from nika.net_env.utils.kathara.frr_origin import (
    BGP_ORIGIN_IFACE,
    ENSURE_BGP_ORIGIN_IFACE_CMD,
)
from nika.platforms.fault_ops import native_fault_ops, native_router_profile
from nika.platforms.srlinux.common import srl_bgp_prefix_paths, srl_json
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.polling import wait_until

# FRR bgpd selects and sends an originated path shortly after the config applies.
_ORIGIN_CONVERGENCE_SEC = 8.0


class BGPHijackingParams(BaseModel):
    """Parameters for injecting a BGP hijacking fault."""

    host_name: str = Field(description="Target router host name.")
    target_network: str | None = Field(
        default=None,
        description="Network prefix to advertise. Defaults to runtime selection.",
    )
    symptom_host: str | None = Field(
        default=None,
        description="Optional remote router that should learn the hijacked prefix.",
    )
    probe_dst_ip: str | None = Field(
        default=None,
        description="Optional address inside the hijacked prefix for symptom probes.",
    )
    peer_host: str | None = Field(
        default=None,
        description="Optional stub host attached to the hijacking router.",
    )
    observer_host: str | None = Field(
        default=None,
        description=(
            "Optional end host routed through symptom_host whose traffic should "
            "follow the hijack. Defaults to the ISP stub host of symptom_host."
        ),
    )
    export_prefix_list: str | None = Field(
        default=None,
        description=(
            "Optional prefix-list of the hijacker's outbound BGP policy that the "
            "misconfiguration also extends with the target, letting it out."
        ),
    )


def _bgp_paths(output: str) -> list[tuple[str, bool]]:
    """``(origin, best)`` per path of ``show bgp ipv4 unicast <prefix>`` output.

    The origin is ``AS<n>`` (last AS of a non-empty AS path) or, for a path
    from the local AS, the originator (or next hop) address.
    """
    paths = []
    for block in re.split(r"\n(?=  \S)", output):
        lines = block.splitlines()
        if len(lines) < 3 or not re.search(r"^\s+Origin ", block, re.M):
            continue
        as_path = [t for t in lines[0].split(",")[0].split() if t.isdigit()]
        if as_path:
            origin = f"AS{as_path[-1]}"
        else:
            originator = re.search(r"Originator: ([\d.]+)", block)
            # FRR may print the next hop as ``<address>(<hostname>)``.
            hop = lines[1].split()[0].split("(")[0] if lines[1].split() else ""
            origin = originator.group(1) if originator else hop
        best = bool(re.search(r"^\s+Origin [^\n]*\bbest\b", block, re.M))
        paths.append((origin, best))
    return paths


def _router_addresses(output: str) -> set[str]:
    addresses = set(re.findall(r"^\s*inet (\d+\.\d+\.\d+\.\d+)/", output, re.M))
    # Large interface dumps can be truncated after the BGP summary.
    addresses.update(re.findall(r"^BGP router identifier ([\d.]+),", output, re.M))
    return addresses


def _other_origin_seen(output: str) -> bool:
    """Besides its own, the hijacker holds a path from another origin (the
    owner)."""
    asn = re.search(r"local AS number (\d+)", output)
    own = {"0.0.0.0", *_router_addresses(output)}
    if asn:
        own.add(f"AS{asn.group(1)}")
    return any(origin not in own for origin, _ in _bgp_paths(output))


def _srl_bgp_routes(data):
    """Iterate route records in an SR Linux JSON subtree."""
    if isinstance(data, dict):
        if "prefix" in data or "ipv4-prefix" in data:
            yield data
        for value in data.values():
            yield from _srl_bgp_routes(value)
    elif isinstance(data, list):
        for value in data:
            yield from _srl_bgp_routes(value)


def _scenario_targets(net_env) -> list:
    """Hijacks the scenario knows to win over the owner's route, if any."""
    targets = getattr(net_env, "bgp_hijack_targets", None)
    return list(targets()) if targets is not None else []


def _target_params(target) -> dict[str, str]:
    return {
        "host_name": target.hijacker,
        "target_network": target.prefix,
        "symptom_host": target.observer,
        "observer_host": target.observer_host,
        "probe_dst_ip": target.probe_ip,
    }


class BGPHijacking(HostFailure):
    failure_domain = FailureDomain.SECURITY
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.security import bgp_probes as probes

        return CustomProbes(
            baseline=probes.hijack_baseline, symptom=probes.hijack_attracts
        )

    root_cause_name = "bgp_hijacking"
    description = "An unauthorized BGP prefix is advertised (hijack)."
    TAGS = ["bgp"]
    native_router_operations = frozenset(
        {
            "bgp_advertised_to",
            "originate_bgp_prefix",
            "save_config",
            "restore_config",
            "bgp_networks",
        }
    )
    required_scenario_capabilities = frozenset({"bgp_origin_hijack"})
    supported_backends = ("kathara", "containerlab")
    BENCHMARK_TARGET_ROLE = "access_routers"

    Params = BGPHijackingParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        targets = _scenario_targets(ctx.net_env)
        if targets:
            return _target_params(ctx.rng.choice(targets))
        isp = ctx.net_env.isp_bgp_capability()
        if isp is not None:
            host, prefix = isp.hijack_speaker_and_prefix()
            return {"host_name": host, "target_network": prefix}
        return access_router_victim(ctx)

    @classmethod
    def enrich_benchmark_symptom_params(cls, ctx, params):
        if params.get("symptom_host") and params.get("probe_dst_ip"):
            return
        router = params.get("host_name")
        isp = ctx.net_env.isp_bgp_capability()
        if not router or isp is None:
            return
        prefix = params.get("target_network") or "198.18.0.0/24"
        for key, value in isp.bgp_prefix_symptom_targets(router, prefix).items():
            params.setdefault(key, value)

    @classmethod
    def routing_validation_handler(cls):
        from ipaddress import IPv4Network

        from nika.net_env.experiment_spec import RoutingFailureCheck
        from nika.net_env.routing_checks import (
            FailureCheckHandler,
            fault_contract,
            hijack_impact,
            hijack_origin_probes,
            ibgp_check_name,
            next_ibgp_occurrence,
        )
        from nika.net_env.utils.kathara.frr_origin import BGP_ORIGIN_IFACE

        def _build(design, case, ctx):
            failure, params = case["failure"], case["inject"]
            occurrence = next_ibgp_occurrence(ctx, failure, params)
            if occurrence is None:
                return None
            target = params["host_name"]
            prefix = str(IPv4Network(params["target_network"]))
            failed, uncertain = hijack_impact(design, params, prefix)
            return RoutingFailureCheck(
                name=ibgp_check_name(failure, occurrence),
                failure=failure,
                params=params,
                restore_nodes=(target,),
                requirements=fault_contract(
                    design.healthy, failed, uncertain, invert=True
                ),
                expected_failed_ids=tuple(sorted(failed)),
                unconstrained_ids=tuple(sorted(uncertain)),
                recovery_commands={
                    target: (
                        f"vtysh -c 'configure terminal' -c 'interface {BGP_ORIGIN_IFACE}' -c 'no ip address {prefix}' -c 'end'",
                        f"ip route del local {prefix} dev {BGP_ORIGIN_IFACE} table local 2>/dev/null || true",
                        f"ip addr del {prefix} dev {BGP_ORIGIN_IFACE} 2>/dev/null || true",
                    )
                },
            )

        return FailureCheckHandler(
            build=_build,
            bgp_modes=frozenset({"ibgp_rr"}),
            extra_probes=hijack_origin_probes,
        )

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        targets = _scenario_targets(ctx.net_env)
        if targets:
            return [_target_params(target) for target in targets]
        return super().benchmark_inject_options(ctx, base)

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        targets = _scenario_targets(ctx.net_env)
        # Rows without a target prefix (published before the scenario declared
        # its hijacks) hijack the default target from an access router.
        if targets and inject.get("target_network"):
            wanted = (inject.get("host_name"), inject.get("target_network"))
            if wanted not in {(t.hijacker, t.prefix) for t in targets}:
                raise ValueError(
                    f"bgp_hijacking {wanted!r} does not divert a victim's traffic "
                    f"on {ctx.scenario} (topo_size={ctx.topo_size!r})"
                )
            return
        require_role_member(
            ctx,
            cls.root_cause_name,
            inject.get("host_name"),
            "access_routers",
            reason="has no attached end host",
        )

    def _default_target_network(self) -> str:
        servers = getattr(self.net_env, "servers", None) or {}
        web_servers = servers.get("web", [])
        if web_servers:
            target_host = web_servers[-1]
        elif hosts := getattr(self.net_env, "hosts", None):
            target_host = hosts[-1]
        else:
            nodes = self.runtime.list_nodes()
            hosts = sorted(
                name for name in nodes if any(key in name for key in ("client", "pc"))
            )
            if not hosts:
                raise ValueError("Cannot derive hijack target network: no hosts found")
            target_host = hosts[-1]
        iface = (
            "eth1" if any(key in target_host for key in ("client", "pc")) else "eth0"
        )
        target_network = self.runtime.get_host_ip(target_host, iface, with_prefix=True)
        if not target_network:
            target_network = self.runtime.get_host_ip(target_host, with_prefix=True)
        if not target_network:
            raise ValueError(
                f"Cannot derive hijack target network: no IP on {target_host}"
            )
        net = ipaddress.ip_network(target_network, strict=False)
        if net.prefixlen >= 31:
            return str(net)
        if net.prefixlen >= 25:
            return str(net.supernet(new_prefix=24))
        return str(next(net.subnets(new_prefix=25)))

    def _prefix_owners(self, prefix: str, hijacker: str) -> list[str]:
        """Routers that legitimately originate ``prefix`` (scenario inventory)."""
        bgp = (getattr(self.net_env, "inventory", None) or {}).get("bgp") or {}
        owners = {
            str(row.get("device"))
            for row in bgp.get("originated") or []
            if row.get("prefix") == prefix and row.get("device") != hijacker
        }
        return sorted(owners)

    def _node_asns(self, nodes: list[str]) -> set[str]:
        """ASNs of ``nodes`` from the scenario's BGP inventory."""
        bgp = (getattr(self.net_env, "inventory", None) or {}).get("bgp") or {}
        return {
            str(row.get("asn"))
            for row in bgp.get("nodes") or []
            if row.get("device") in nodes and row.get("asn") is not None
        }

    def oracle_playbook(self, params: BGPHijackingParams) -> OraclePlaybook:
        hijacker = params.host_name
        prefix = str(
            ipaddress.ip_network(
                params.target_network or self._default_target_network(), strict=False
            )
        )
        if srl_cli(self.net_env, hijacker):
            return self._srl_playbook(params, prefix)
        owners = self._prefix_owners(prefix, hijacker)
        owner_asns = self._node_asns(owners)
        # Without a known owner, the owner's path on the hijacker shows it.
        owner_seen = (
            []
            if owners
            else [
                Check(
                    f"{hijacker} also holds a path for {prefix} from another origin",
                    _other_origin_seen,
                )
            ]
        )
        steps = []
        if params.observer_host and params.probe_dst_ip:
            steps.append(
                shell(
                    params.observer_host,
                    f"traceroute -n -w 1 -q 1 -m 12 {params.probe_dst_ip} 2>&1 "
                    f"|| ping -c 3 -W 1 {params.probe_dst_ip}",
                    f"Trace where {params.observer_host}'s traffic to "
                    f"{params.probe_dst_ip} ends.",
                    timeout=40,
                )
            )
        steps.append(
            shell(
                hijacker,
                vtysh(
                    f"show bgp ipv4 unicast {prefix}",
                    "show bgp summary",
                    "show interface",
                ),
                f"Check whether {hijacker} originates {prefix} into BGP.",
                all_of(
                    contains(
                        r"\bsourced\b[^\n]*\bbest\b",
                        f"{hijacker} sources {prefix} as its best path",
                    ),
                    contains(
                        r"Advertised to (?:non peer-group )?peers:\n\s+\S",
                        f"{hijacker} advertises it to its peers",
                    ),
                    *owner_seen,
                ),
                evidence=True,
                save_as="hijacker",
            )
        )
        observer = params.symptom_host
        if observer and observer != hijacker:

            def best_from_hijacker(output, outputs) -> bool:
                text = outputs.get("hijacker", "")
                ids = _router_addresses(text)
                asn = re.search(r"local AS number (\d+)", text)
                # The AS identifies the hijacker only when the owner sits in
                # another AS; otherwise match its addresses alone.
                owner_origins = {o for o, _ in _bgp_paths(text)} - {"0.0.0.0"}
                if asn and not (
                    f"AS{asn.group(1)}" in owner_origins or asn.group(1) in owner_asns
                ):
                    ids.add(f"AS{asn.group(1)}")
                return any(
                    best and origin in ids for origin, best in _bgp_paths(output)
                )

            check = compare(
                f"{observer}'s best path for {prefix} originates at {hijacker}",
                best_from_hijacker,
            )
            steps.append(
                shell(
                    observer,
                    vtysh(f"show bgp ipv4 unicast {prefix}"),
                    f"Check which origin {observer} prefers for {prefix}.",
                    check,
                    evidence=True,
                )
            )
        for owner in owners[:1]:
            steps.append(
                shell(
                    owner,
                    vtysh(f"show bgp ipv4 unicast {prefix}"),
                    f"Check the legitimate origin of {prefix} on {owner}.",
                    contains(r"\bsourced\b", f"{owner} originates {prefix} as well"),
                    evidence=True,
                )
            )
        return OraclePlaybook(
            finding=(
                f"{hijacker} originates {prefix}, a prefix it does not own, into BGP "
                "and attracts traffic meant for the legitimate origin."
            ),
            steps=steps,
        )

    def _srl_advertised_to(self, host: str, prefix: str) -> list[str]:
        data = srl_api(self.runtime).srl_read(
            host,
            "network-instance default bgp-rib afi-safi ipv4-unicast "
            "ipv4-unicast rib-in-out rib-out-post",
        )
        return sorted(
            {
                row["neighbor"]
                for row in _srl_bgp_routes(data)
                if row.get("prefix") == prefix
            }
        )

    def _srl_observer_paths(self, params, prefix):
        if not params.symptom_host:
            return None
        paths = srl_bgp_prefix_paths(
            srl_api(self.runtime).srl_exec_cli(
                params.symptom_host,
                "info from state network-instance default bgp-rib | as json",
            ),
            prefix,
        )
        return sorted(
            (row["aspath"], tuple(row["nexthops"]), row["originator"] or "")
            for row in paths
            if row["best"]
        )

    def _inject_srl(self, params: BGPHijackingParams, prefix: str) -> None:
        host = params.host_name
        api = srl_api(self.runtime)
        network = ipaddress.ip_network(prefix, strict=False)
        self._target_network = str(network)
        if not self._prefix_owners(str(network), host):
            raise RuntimeCapabilityError(
                "SR Linux hijacking needs an existing business prefix owned by another router"
            )
        self._srl_exports_before = self._srl_advertised_to(host, str(network))
        self._srl_observer_before = self._srl_observer_paths(params, str(network))
        data = api.srl_read(host, "interface lo0", state=False)
        interfaces = data.get("interface", [])
        self._srl_lo0_before = data
        self._srl_had_lo0 = bool(interfaces)
        used = {
            row["index"]
            for interface in interfaces
            for row in interface.get("subinterface", [])
        }
        index = next(i for i in range(1, 4095) if i not in used)
        self._srl_origin = f"lo0.{index}"
        self._srl_origin_index = index
        address = params.probe_dst_ip or str(network.network_address + 1)
        if ipaddress.ip_address(address) not in network:
            raise ValueError(f"Probe address {address} is outside {network}")
        routing_policy = api.srl_read(host, "routing-policy", state=False)
        self._srl_policy_before = routing_policy
        policy = routing_policy["routing-policy"]
        bgp = api.srl_read(host, "network-instance default protocols bgp")[
            "network-instance"
        ][0]["protocols"]["bgp"]
        exports = {
            name
            for neighbor in bgp.get("neighbor", [])
            for family in neighbor.get("afi-safi", [])
            if family["afi-safi-name"].split(":")[-1] == "ipv4-unicast"
            for name in family.get("export-policy", [])
        }
        # Admit the local origin through the existing export gates, including
        # a renderer's prefix allow-list before the business-prefix policy.
        prefix_sets = {
            statement["match"]["prefix-set"]
            for rule in policy.get("policy", [])
            if rule["name"] in exports
            for statement in rule.get("statement", [])
            if statement.get("match", {}).get("prefix-set")
            and not statement["match"].get("protocol")
            and statement.get("action", {}).get("policy-result")
            in {"accept", "next-policy", "next-statement"}
        }
        self._srl_export_additions = [
            row["name"]
            for row in policy.get("prefix-set", [])
            if row["name"] in prefix_sets
            and not any(
                entry["ip-prefix"] == str(network) for entry in row.get("prefix", [])
            )
        ]
        api.srl_configure(
            host,
            *(
                f"/routing-policy prefix-set {name} prefix {network} mask-length-range exact"
                for name in self._srl_export_additions
            ),
            *([] if interfaces else ["/interface lo0 admin-state enable"]),
            f"/interface lo0 subinterface {index} admin-state enable",
            f"/interface lo0 subinterface {index} ipv4 admin-state enable",
            f"/interface lo0 subinterface {index} ipv4 address {address}/{network.prefixlen}",
            f"/network-instance default interface {self._srl_origin}",
        )
        if not wait_until(
            lambda: self._srl_advertised_to(host, str(network)), 60, interval_s=3
        ):
            raise RuntimeError(f"{host} did not advertise hijacked prefix {network}")

    def _srl_playbook(self, params, prefix):
        host = params.host_name
        steps = [
            srl(
                host,
                "info from state network-instance default bgp-rib afi-safi "
                "ipv4-unicast ipv4-unicast rib-in-out rib-out-post | as json",
                f"Check that {host} exports {prefix} to BGP peers.",
                Check(
                    "the unauthorized prefix is advertised to a peer",
                    lambda output: any(
                        row.get("prefix") == prefix
                        for row in _srl_bgp_routes(srl_json(output))
                    ),
                ),
                evidence=True,
            ),
        ]
        # Read the route origin as well as export; an exported transit route
        # alone does not show unauthorized local origination.
        steps.append(
            srl(
                host,
                "info from state network-instance default route-table ipv4-unicast | as json",
                f"Check that {host} locally originates {prefix}.",
                Check(
                    "the business prefix is locally connected on the hijacker",
                    lambda output: any(
                        row.get("ipv4-prefix") == prefix
                        and row.get("active")
                        and row.get("route-type", "").split(":")[-1] == "local"
                        for row in _srl_bgp_routes(srl_json(output))
                    ),
                ),
                evidence=True,
            )
        )
        if params.symptom_host:
            observed = {}
            hijacker_asns = self._node_asns([host])
            owner_asns = self._node_asns(self._prefix_owners(prefix, host))

            def remember(output):
                data = srl_json(output)
                observed["addresses"] = {
                    str(ipaddress.ip_interface(address["ip-prefix"]).ip)
                    for interface in data.get("interface", [])
                    for subinterface in interface.get("subinterface", [])
                    for address in subinterface.get("ipv4", {}).get("address", [])
                    if ipaddress.ip_interface(address["ip-prefix"]).ip
                    not in ipaddress.ip_network(prefix)
                }
                return bool(observed["addresses"])

            steps.extend(
                [
                    srl(
                        host,
                        "info from running interface * | as json",
                        f"Read {host}'s addresses to identify its BGP next hop.",
                        Check(
                            "the hijacker has an address outside the target prefix",
                            remember,
                        ),
                    ),
                    srl(
                        params.symptom_host,
                        "info from state network-instance default bgp-rib | as json",
                        f"Check that {params.symptom_host} prefers the unauthorized origin.",
                        Check(
                            "the observer's best BGP path originates at the hijacker",
                            lambda output: any(
                                row["best"]
                                and (
                                    row["aspath"].split()[-1:]
                                    in [[asn] for asn in hijacker_asns - owner_asns]
                                    if hijacker_asns - owner_asns
                                    else (
                                        set(row["nexthops"])
                                        & observed.get("addresses", set())
                                        or row["originator"]
                                        in observed.get("addresses", set())
                                    )
                                )
                                for row in srl_bgp_prefix_paths(output, prefix)
                            ),
                        ),
                        evidence=True,
                        attempts=6,
                    ),
                ]
            )
        for owner in self._prefix_owners(prefix, host)[:1]:
            steps.append(
                srl(
                    owner,
                    "info from state network-instance default route-table ipv4-unicast | as json",
                    f"Check that {owner} also owns {prefix}.",
                    Check(
                        "the same prefix is connected at its legitimate owner",
                        lambda output: any(
                            row.get("ipv4-prefix") == prefix
                            and row.get("active")
                            and row.get("route-type", "").split(":")[-1] == "local"
                            for row in _srl_bgp_routes(srl_json(output))
                        ),
                    ),
                    evidence=True,
                )
            )
        return OraclePlaybook(
            finding=f"{host} originates and exports {prefix}, which belongs to another router.",
            steps=steps,
        )

    def inject_fault(self, params: BGPHijackingParams):
        target_network = (
            params.target_network
            if params.target_network is not None
            else self._default_target_network()
        )
        self._target_network = target_network
        if srl_cli(self.net_env, params.host_name):
            self._inject_srl(params, target_network)
            return
        ops = native_fault_ops(self, params.host_name, "originate_bgp_prefix")
        if ops is not None:
            # Recovery needs this instance: it records what it adds outside the
            # router configuration.
            self._native_bgp_ops = ops
            self._native_bgp_config = ops.save_config()
            self._native_bgp_networks = sorted(ops.bgp_networks())
            # The provider also admits the prefix through the router's export
            # policy, the native form of ``export_prefix_list``.
            ops.originate_bgp_prefix(target_network)
            # Routers may hold updates for their minimum advertisement
            # interval (30 s for eBGP on IOS XR); inject returns once sent.
            network = str(ipaddress.ip_network(target_network, strict=False))
            if not wait_until(lambda: ops.bgp_advertised_to(network), 60, interval_s=5):
                raise RuntimeError(
                    f"{type(self).__name__}: {ops.profile} on {params.host_name!r} "
                    f"did not advertise hijacked prefix {network}."
                )
            self.logger.info(
                f"Injected BGP hijacking on {params.host_name}: {target_network} "
                f"({ops.profile})."
            )
            return
        match self.lab_backend:
            case "kathara":
                asn_number = self.runtime.frr_get_bgp_asn_number(params.host_name)
                self._bgp_asn = asn_number
                self._bgp_running = checked_exec(
                    self.runtime, params.host_name, "vtysh -c 'show running-config'"
                )
                paths = checked_exec(
                    self.runtime,
                    params.host_name,
                    'for file in /etc/frr/*.conf; do test ! -f "$file" || printf \'%s\\n\' "$file"; done',
                )
                self._bgp_files = [
                    FileSnapshot.capture(self.runtime, params.host_name, path)
                    for path in sorted(
                        set(paths.splitlines())
                        | {FRR_CONF, f"{FRR_DIR}/bgpd.conf", f"{FRR_DIR}/zebra.conf"}
                    )
                ]
                self._origin_link = checked_exec(
                    self.runtime,
                    params.host_name,
                    f"if ip link show {BGP_ORIGIN_IFACE} >/dev/null 2>&1; then echo present; fi",
                )
                self._origin_link_up = not self._origin_link or "UP" in json.loads(
                    checked_exec(
                        self.runtime,
                        params.host_name,
                        f"ip -j link show dev {BGP_ORIGIN_IFACE}",
                    )
                )[0].get("flags", [])
                self._origin_local_routes = checked_exec(
                    self.runtime,
                    params.host_name,
                    f"ip -4 route show table local exact {shlex.quote(target_network)}",
                )
                # Off ``lo`` so the IGP does not carry it: only BGP spreads a hijack.
                self.runtime.exec(params.host_name, ENSURE_BGP_ORIGIN_IFACE_CMD)
                # Behind a prefix-list export policy the operator error includes
                # admitting the prefix there, or the hijack never leaves the router.
                export = (
                    [
                        f"ip prefix-list {params.export_prefix_list} seq 1 permit {target_network}"
                    ]
                    if params.export_prefix_list
                    else []
                )
                self.runtime.exec(
                    params.host_name,
                    frr_config_command(
                        f"interface {BGP_ORIGIN_IFACE}",
                        f"ip address {target_network}",
                        "exit",
                        *export,
                        f"router bgp {asn_number}",
                        f"network {target_network}",
                    ),
                )
                frr_save_config(self.runtime, params.host_name)
                # The local-table route keeps answering every address in the
                # prefix, as an address with that prefix on ``lo`` did.
                self.runtime.exec(
                    params.host_name,
                    f"ip route replace local {target_network} "
                    f"dev {BGP_ORIGIN_IFACE} table local",
                )
                # Wait for bgpd to select the originated route, as the native path does.
                wait_until(
                    lambda: self.verify_fault(params)["details"]["originated_best"],
                    60,
                    interval_s=3,
                )
                self.logger.info(
                    f"Injected BGP hijacking on {params.host_name}: {target_network}."
                )
            case backend:
                raise RuntimeCapabilityError(
                    f"{type(self).__name__} cannot inject_fault: unsupported backend {backend!r}."
                )

    def recover_fault(self, params: BGPHijackingParams) -> dict:
        host = params.host_name
        target = getattr(self, "_target_network", None)
        if target is None:
            return build_verify_result(
                self, False, {"error": "Pre-injection BGP state is unavailable."}
            )
        if srl_cli(self.net_env, host):
            api = srl_api(self.runtime)
            api.srl_configure(
                host,
                *(
                    f"delete /routing-policy prefix-set {name} prefix {target} mask-length-range exact"
                    for name in self._srl_export_additions
                ),
                f"delete /network-instance default interface {self._srl_origin}",
                (
                    f"delete /interface lo0 subinterface {self._srl_origin_index}"
                    if self._srl_had_lo0
                    else "delete /interface lo0"
                ),
            )
            restored = wait_until(
                lambda: (
                    self._srl_advertised_to(host, target) == self._srl_exports_before
                    and self._srl_observer_paths(params, target)
                    == self._srl_observer_before
                ),
                60,
                interval_s=3,
            )
            return build_verify_result(
                self,
                restored
                and api.srl_read(host, "interface lo0", state=False)
                == self._srl_lo0_before
                and api.srl_read(host, "routing-policy", state=False)
                == self._srl_policy_before,
                {"host": host, "target_network": target},
            )
        if native_router_profile(self.net_env, host) is not None:
            ops = getattr(self, "_native_bgp_ops", None)
            saved = getattr(self, "_native_bgp_config", None)
            if ops is None or saved is None:
                return build_verify_result(
                    self,
                    False,
                    {
                        "error": "Pre-injection native router configuration is unavailable."
                    },
                )
            ops.restore_config(saved)
            verified = sorted(ops.bgp_networks()) == self._native_bgp_networks
        elif self.lab_backend == "kathara":
            if not hasattr(self, "_bgp_running"):
                return build_verify_result(
                    self,
                    False,
                    {"error": "Pre-injection FRR configuration is unavailable."},
                )
            running = self._bgp_running
            current_running = checked_exec(
                self.runtime, host, "vtysh -c 'show running-config'"
            )
            commands = []
            network_line = rf"^[ \t]+network {re.escape(target)}$"
            if not re.search(network_line, running, re.M) and re.search(
                network_line, current_running, re.M
            ):
                commands.extend(
                    [f"router bgp {self._bgp_asn}", f"no network {target}", "exit"]
                )
            if not self._origin_link:
                if re.search(rf"^interface {BGP_ORIGIN_IFACE}$", current_running, re.M):
                    commands.append(f"no interface {BGP_ORIGIN_IFACE}")
            else:
                block = re.search(
                    rf"^interface {BGP_ORIGIN_IFACE}\n(.*?)(?=^!)", running, re.M | re.S
                )
                current_block = re.search(
                    rf"^interface {BGP_ORIGIN_IFACE}\n(.*?)(?=^!)",
                    current_running,
                    re.M | re.S,
                )
                if (
                    (not block or f" ip address {target}" not in block[1].splitlines())
                    and current_block
                    and f" ip address {target}" in current_block[1].splitlines()
                ):
                    commands.extend(
                        [
                            f"interface {BGP_ORIGIN_IFACE}",
                            f"no ip address {target}",
                            "exit",
                        ]
                    )
            if params.export_prefix_list:
                name = params.export_prefix_list
                pattern = rf"^ip prefix-list {re.escape(name)} seq 1 .*$"
                old = re.search(pattern, running, re.M)
                current = re.search(pattern, current_running, re.M)
                if (old[0] if old else None) != (current[0] if current else None):
                    if current:
                        commands.append(f"no ip prefix-list {name} seq 1")
                    if old:
                        commands.append(old[0])
            if not self._origin_link:
                # FRR rejects deleting an interface that still exists in the kernel.
                checked_exec(
                    self.runtime,
                    host,
                    f"if ip link show {BGP_ORIGIN_IFACE} >/dev/null 2>&1; then ip link del {BGP_ORIGIN_IFACE}; fi",
                )
            if commands:
                checked_exec(self.runtime, host, frr_config_command(*commands))
            if self._origin_link and not self._origin_link_up:
                checked_exec(
                    self.runtime, host, f"ip link set dev {BGP_ORIGIN_IFACE} down"
                )
            route = checked_exec(
                self.runtime,
                host,
                f"ip -4 route show table local exact {shlex.quote(target)}",
            )
            if route and not self._origin_local_routes:
                checked_exec(
                    self.runtime,
                    host,
                    f"ip route del local {shlex.quote(target)} table local",
                )
            for original in self._origin_local_routes.splitlines():
                checked_exec(
                    self.runtime, host, "ip route replace " + original + " table local"
                )
            for snapshot in self._bgp_files:
                snapshot.restore(self.runtime, host)
            current = checked_exec(self.runtime, host, "vtysh -c 'show running-config'")
            verified = frr_config_without_housekeeping(
                current
            ) == frr_config_without_housekeeping(running)
        else:
            raise RuntimeCapabilityError(
                f"BGP recovery is unsupported on {self.lab_backend!r}."
            )
        return build_verify_result(
            self, verified, {"host": host, "target_network": target}
        )

    def verify_fault(self, params: BGPHijackingParams) -> dict:
        """Verify the router is advertising the hijacked network via BGP."""
        target_network = (
            params.target_network
            if params.target_network is not None
            else getattr(self, "_target_network", None)
            or self._default_target_network()
        )
        if srl_cli(self.net_env, params.host_name):
            target_network = str(ipaddress.ip_network(target_network, strict=False))
            advertised = self._srl_advertised_to(params.host_name, target_network)
            return build_verify_result(
                self,
                bool(advertised)
                and target_network
                in srl_api(self.runtime).srl_routes(params.host_name, "local"),
                {"host": params.host_name, "advertised_to": advertised},
            )
        ops = native_fault_ops(self, params.host_name, "bgp_advertised_to")
        if ops is not None:
            network = str(ipaddress.ip_network(target_network, strict=False))
            advertised_to = ops.bgp_advertised_to(network)
            return build_verify_result(
                self,
                bool(advertised_to),
                {
                    "host": params.host_name,
                    "target_network": network,
                    "advertised_to": advertised_to,
                },
            )
        match self.lab_backend:
            case "kathara":
                # The hijacker's BGP table must source the prefix as its best
                # path and send it to a peer; whether peers accept it is the symptom.
                details = {"host": params.host_name, "target_network": target_network}

                def settled() -> bool:
                    table = self.runtime.exec(
                        params.host_name,
                        f"vtysh -c 'show bgp ipv4 unicast {target_network} json' 2>/dev/null",
                    )
                    try:
                        entry = json.loads(table) or {}
                    except ValueError:
                        entry = {}
                    origin = self.runtime.exec(
                        params.host_name, f"ip addr show {BGP_ORIGIN_IFACE} 2>/dev/null"
                    )
                    details["originated_best"] = any(
                        path.get("sourced")
                        and (path.get("bestpath") or {}).get("overall")
                        for path in entry.get("paths") or []
                    )
                    details["advertised_to"] = sorted(entry.get("advertisedTo") or {})
                    details["has_origin_ip"] = target_network.split("/")[0] in origin
                    converged = details["originated_best"] and details["advertised_to"]
                    return bool(converged) or not details["has_origin_ip"]

                deadline = time.monotonic() + _ORIGIN_CONVERGENCE_SEC
                while not settled() and time.monotonic() < deadline:
                    time.sleep(0.5)
                verified = bool(
                    details["originated_best"]
                    and details["advertised_to"]
                    and details["has_origin_ip"]
                )
                return build_verify_result(self, verified, details)
            case backend:
                raise RuntimeCapabilityError(
                    f"{type(self).__name__} cannot verify_fault: unsupported backend {backend!r}."
                )
