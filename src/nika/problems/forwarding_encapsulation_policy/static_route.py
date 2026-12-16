"""Static forwarding-state failure implementations."""

import ipaddress
import json
import re
import shlex

from pydantic import BaseModel, Field

from nika.problems.support.benchmark_targets import (
    access_router_victim,
    loaded_inventory,
    require_role_member,
)
from nika.problems.support.inject_resolve import resolve_victim_host_ip
from nika.problems.support.polling import wait_until
from nika.problems.support.recovery import route_lines
from nika.problems.support.router_ops import native_fault_ops

from nika.problems.compat import PUBLISHED_RELEASES, is_published_legacy_release
from nika.problems.rca import node_resource
from nika.problems.support.oracle import (
    srl_cli,
    Check,
    router_cli,
    OraclePlaybook,
    OracleStep,
    contains,
    shell,
    vtysh,
)

from nika.problems.base import (
    FailureDomain,
    build_verify_result,
    ProblemBase,
)

from nika.runtime.base import RuntimeCapabilityError

from nika.utils.logger import system_logger


class StaticBlackHoleParams(BaseModel):
    """Parameters for injecting a static blackhole route fault."""

    host_name: str = Field(description="Target router host name.")


def _first_route_prefix(route_output: str) -> str | None:
    for line in route_output.splitlines():
        match = re.match(r"^(\d+\.\d+\.\d+\.\d+/\d+)\b", line.strip())
        if match:
            return match.group(1)
    return None


def _is_endpoint_host(name: str, *, kind: str = "") -> bool:
    lowered = kind.lower()
    return any(key in name for key in ("client", "pc", "host")) or lowered == "linux"


# Kernel route protocols whose routes a routing daemon installs and reinstalls.
_DAEMON_PROTOS = frozenset({"bgp", "ospf", "isis", "rip", "eigrp", "babel"})


def _route_proto(route: str) -> str | None:
    words = route.split()
    return words[words.index("proto") + 1] if "proto" in words[:-1] else None


def _routes_restored(current: list[str], saved: list[str]) -> bool:
    """Other routes return exactly; a daemon route returns from the same protocol.

    The routing daemon may select a different best path while the blackhole
    hides its route, so its next hop is not compared.
    """

    def split(routes):
        daemon = {_route_proto(r) for r in routes} & _DAEMON_PROTOS
        other = sorted(r for r in routes if _route_proto(r) not in _DAEMON_PROTOS)
        return daemon, other

    return split(current) == split(saved)


_BLACKHOLE_RE = re.compile(r"^blackhole (\d+\.\d+\.\d+\.\d+/\d+)", re.MULTILINE)


def _blackhole_prefixes(output: str) -> list[str]:
    return list(dict.fromkeys(_BLACKHOLE_RE.findall(output or "")))[:3]


def _blackhole_overrides_rib(output: str) -> bool:
    """A kernel blackhole is selected for a prefix the RIB also learns elsewhere."""
    entries = re.split(r"(?=^Routing entry for )", output, flags=re.MULTILINE)
    by_prefix: dict[str, list[str]] = {}
    for entry in entries:
        head = re.match(r"Routing entry for (\S+)", entry)
        if head:
            by_prefix.setdefault(head.group(1), []).append(entry)
    for blocks in by_prefix.values():
        local = any(
            re.search(r'Known via "(kernel|static)"', b)
            and re.search(r"Selected|, best\b", b)
            and re.search(r"blackhole", b)
            for b in blocks
        )
        learned = any(
            re.search(r'Known via "(bgp|ospf|isis)"', b) and "blackhole" not in b
            for b in blocks
        )
        if local and learned:
            return True
    return False


class StaticBlackHole(ProblemBase):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "custom"
    symptom_class = "unreachable"
    root_cause_name: str = "host_static_blackhole"
    CONFUSABLE_WITH = ("host_incorrect_gateway", "rib_fib_inconsistency")
    description = "A static blackhole route drops traffic to a prefix locally."
    TAGS: str = ["bgp"]
    native_router_operations = frozenset(
        {
            "add_blackhole_route",
            "blackhole_routes",
            "remote_bgp_prefixes",
            "save_config",
            "restore_config",
        }
    )
    supported_backends = ("kathara", "containerlab")

    Params = StaticBlackHoleParams

    BENCHMARK_TARGET_ROLE = "access_routers"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return access_router_victim(ctx)

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        require_role_member(
            ctx,
            cls.root_cause_name,
            inject.get("host_name"),
            "access_routers",
            reason="has no attached end host",
        )

    def __init__(self, scenario_name: str | None, **kwargs):
        self.environment_release = kwargs.get("environment_release")
        super().__init__(scenario_name, **kwargs)
        self.logger = system_logger

    def root_cause_resources(self, params: StaticBlackHoleParams):
        return [node_resource(params.host_name)]

    def _endpoint_hosts(self) -> list[str]:
        """Return declared endpoints, including Containerlab lab-spec fallback."""
        names: list[str] = []
        seen: set[str] = set()

        def _add(name: str) -> None:
            if name and name not in seen:
                seen.add(name)
                names.append(name)

        for host in list(self.net_env.hosts or []):
            _add(host)
        for host in list((self.net_env.servers or {}).get("web") or []):
            _add(host)
        for host, identity in self.net_env.machine_identities.items():
            if identity.reachability_target:
                _add(host)

        spec = None
        if hasattr(self.net_env, "get_lab_spec"):
            try:
                spec = self.net_env.get_lab_spec()
            except Exception:  # noqa: BLE001 - inventory optional
                spec = None
        if spec is not None:
            for node in spec.nodes:
                kind = getattr(node, "kind", "") or ""
                if _is_endpoint_host(node.name, kind=kind):
                    _add(node.name)
        return names

    def _dataplane_cidr(self, host: str) -> str | None:
        ip = None
        if hasattr(self.runtime, "get_data_plane_host_ip"):
            ip = self.runtime.get_data_plane_host_ip(host, with_prefix=True)
        if not ip:
            ip = self.runtime.get_host_ip(host, with_prefix=True)
        if not ip:
            return None
        return str(ipaddress.ip_network(ip, strict=False))

    def blackhole_network(self, params: StaticBlackHoleParams) -> str:
        """Return the remote prefix inject blackholes, read from the live router.

        Prefer a BGP-learned remote prefix so traffic forwarded by this router
        toward that prefix is dropped. Local attached subnets often stay
        on-link and never hit a blackhole installed for them.
        """
        learned = []
        ops = native_fault_ops(self, params.host_name, "remote_bgp_prefixes")
        if ops is not None:
            learned = ops.remote_bgp_prefixes()
        elif self.lab_backend == "kathara":
            bgp_routes = self.runtime.exec(
                params.host_name, "ip -4 route show proto bgp 2>/dev/null || true"
            )
            learned = [
                prefix
                for line in bgp_routes.splitlines()
                if (prefix := _first_route_prefix(line))
            ]
        if learned and self.environment_release in PUBLISHED_RELEASES:
            return learned[0]
        connected = set(self.runtime.get_connected_devices(params.host_name) or [])
        destinations = [
            cidr
            for host in self._endpoint_hosts()
            if host not in connected and host != params.host_name
            if (cidr := self._dataplane_cidr(host))
        ]
        for prefix in sorted(
            learned,
            key=lambda value: (-ipaddress.ip_network(value).prefixlen, value),
        ):
            if any(
                ipaddress.ip_network(prefix).overlaps(ipaddress.ip_network(cidr))
                for cidr in destinations
            ):
                return prefix
        # In a per-AS IGP, BGP can carry only service prefixes. The first
        # remote host may be in another AS whose access subnets are private.
        igp = loaded_inventory(self.net_env).get("igp")
        if (
            ops is None
            and self.lab_backend == "kathara"
            and not is_published_legacy_release(self.environment_release)
            and igp in ("ospf", "isis")
        ):
            routes = self.runtime.exec(
                params.host_name, f"ip -4 route show proto {igp}"
            )
            installed = {_first_route_prefix(line) for line in routes.splitlines()}
            for cidr in destinations:
                if cidr in installed:
                    return cidr
            raise RuntimeCapabilityError(
                f"No learned route to a remote endpoint on {params.host_name}"
            )
        if destinations:
            return destinations[0]
        if learned:
            return learned[0]
        return str(
            ipaddress.ip_network(
                resolve_victim_host_ip(self.runtime, params.host_name), strict=False
            )
        )

    def attached_hosts(self, params: StaticBlackHoleParams) -> list[str]:
        """Return the end hosts attached to the router, whose traffic it forwards."""
        connected = set(self.runtime.get_connected_devices(params.host_name) or [])
        candidates = self._endpoint_hosts() + list(
            (self.net_env.servers or {}).get("dns") or []
        )
        local = sorted(set(candidates) & connected)
        return local or sorted(h for h in connected if _is_endpoint_host(h))

    def inject_fault(self, params: StaticBlackHoleParams):
        self._blackhole_network = self.blackhole_network(params)
        host_network = ipaddress.ip_network(self._blackhole_network, strict=False)
        match self.lab_backend:
            case _ if ops := native_fault_ops(
                self, params.host_name, "add_blackhole_route"
            ):
                self._native_saved = (ops, ops.save_config())
                self._native_blackholes = sorted(ops.blackhole_routes())
                ops.add_blackhole_route(str(host_network))
            case "containerlab":
                self._srl_paths = [
                    f"/network-instance default static-routes route {host_network}",
                    "/network-instance default next-hop-groups group static-nhg-1",
                ]
                self._srl_saved = [
                    self.runtime.srl_run_script(
                        params.host_name, [f"info flat from running {path}"]
                    )
                    for path in self._srl_paths
                ]
                self.runtime.srl_add_blackhole_static(
                    params.host_name, self._blackhole_network
                )
            case "kathara":
                # A VRF router forwards end-host traffic from the VRF's table,
                # so the blackhole goes into every table that routes the prefix.
                self._original_routes = {}
                for table in self._tables_routing(params.host_name, host_network):
                    self._original_routes[table] = route_lines(
                        self.runtime.exec(
                            params.host_name,
                            f"ip -4 route show table {table} exact {host_network}",
                        )
                    )
                    self.runtime.exec(
                        params.host_name,
                        f"ip route replace blackhole {host_network} table {table}",
                    )
            case backend:
                raise RuntimeCapabilityError(
                    f"{type(self).__name__} cannot inject_fault: unsupported backend {backend!r}."
                )
        self.logger.info(
            f"Injected addition of blackhole route {host_network} on {params.host_name}."
        )

    def recover_fault(self, params: StaticBlackHoleParams) -> dict:
        network = getattr(self, "_blackhole_network", None)
        if hasattr(self, "_native_saved"):
            ops, saved = self._native_saved
            ops.restore_config(saved)
            ok = sorted(ops.blackhole_routes()) == self._native_blackholes
        elif hasattr(self, "_srl_saved"):
            commands = [
                "enter candidate",
                *[f"delete {path}" for path in self._srl_paths],
            ]
            commands += [
                line.strip().removeprefix("set ")
                for saved in self._srl_saved
                for line in saved.splitlines()
                if line.strip().startswith("set /")
            ]
            self.runtime.srl_run_script(params.host_name, [*commands, "commit now"])
            ok = all(
                self.runtime.srl_run_script(
                    params.host_name, [f"info flat from running {path}"]
                )
                == saved
                for path, saved in zip(self._srl_paths, self._srl_saved)
            )
        else:
            original = getattr(self, "_original_routes", {})
            for table, routes in original.items():
                current = self.runtime.exec(
                    params.host_name, f"ip -4 route show table {table} exact {network}"
                )
                if any(
                    line.startswith(f"blackhole {network}")
                    for line in current.splitlines()
                ):
                    self.runtime.exec(
                        params.host_name,
                        f"ip route del blackhole {network} table {table}",
                    )
                for route in routes:
                    # The routing daemon reinstalls its own route once the
                    # blackhole is gone; replaying it would pin a stale path.
                    if _route_proto(route) in _DAEMON_PROTOS:
                        continue
                    self.runtime.exec(
                        params.host_name,
                        "ip route replace "
                        + shlex.join(route.split())
                        + f" table {table}",
                    )
            ok = bool(original) and wait_until(
                lambda: all(
                    _routes_restored(
                        route_lines(
                            self.runtime.exec(
                                params.host_name,
                                f"ip -4 route show table {table} exact {network}",
                            )
                        ),
                        routes,
                    )
                    for table, routes in original.items()
                ),
                10,
            )
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=ok,
            details={"host": params.host_name, "network": network},
        )

    def _tables_routing(self, router: str, network) -> list[str]:
        output = self.runtime.exec(
            router, f"ip -j route show table all {network} 2>/dev/null"
        )
        try:
            rows = json.loads(output or "[]")
        except json.JSONDecodeError:
            rows = []
        tables = {str(row.get("table") or "main") for row in rows}
        return sorted(tables | {"main"})

    def verify_fault(self, params: StaticBlackHoleParams) -> dict:
        """Verify a blackhole route for the victim's network exists."""
        host_network = getattr(self, "_blackhole_network", None)
        if not host_network:
            host_network = str(
                ipaddress.ip_network(
                    resolve_victim_host_ip(self.runtime, params.host_name),
                    strict=False,
                )
            )
        match self.lab_backend:
            case _ if ops := native_fault_ops(
                self, params.host_name, "blackhole_routes"
            ):
                network = str(ipaddress.ip_network(host_network, strict=False))
                routes = ops.blackhole_routes()
                return build_verify_result(
                    fault_type=self.root_cause_name,
                    verified=network in routes,
                    details={
                        "host": params.host_name,
                        "network": host_network,
                        "blackhole_routes": routes,
                    },
                )
            case "containerlab":
                verified = self.runtime.srl_blackhole_static_present(
                    params.host_name, host_network
                )
                return build_verify_result(
                    fault_type=self.root_cause_name,
                    verified=verified,
                    details={"host": params.host_name, "network": host_network},
                )
            case "kathara":
                route_output = self.runtime.exec(
                    params.host_name, "ip route show table all type blackhole"
                ).strip()
                verified = (
                    f"blackhole {host_network}" in route_output
                    or f"blackhole {ipaddress.ip_network(host_network, strict=False)}"
                    in route_output
                )
                return build_verify_result(
                    fault_type=self.root_cause_name,
                    verified=verified,
                    details={
                        "host": params.host_name,
                        "network": host_network,
                        "route_output": route_output,
                    },
                )
            case backend:
                raise RuntimeCapabilityError(
                    f"{type(self).__name__} cannot verify_fault: unsupported backend {backend!r}."
                )

    def oracle_playbook(self, params: StaticBlackHoleParams) -> OraclePlaybook:
        host = params.host_name
        finding = (
            f"A locally configured static blackhole route on {host} overrides "
            "the learned route to a remote prefix and silently drops that traffic."
        )
        from nika.problems.support.router_ops import native_router_profile

        profile = native_router_profile(self.net_env, host)
        if profile in {"sonic", "routeros", "iosxr"}:
            return OraclePlaybook(
                finding=finding,
                steps=[
                    router_cli(
                        self.net_env,
                        host,
                        "Read selected discard routes and their static configuration.",
                        contains(
                            r"blackhole|Null0|discard",
                            "a locally configured discard route is installed",
                        ),
                        frr=vtysh("show ip route"),
                        sonic_command="vtysh -c 'show ip route'",
                        iosxr_command="show route ipv4 unicast",
                        routeros_command="/ip route print detail where blackhole",
                        evidence=True,
                    )
                ],
            )
        if srl_cli(self.net_env, host):
            return OraclePlaybook(
                finding=finding,
                steps=[
                    OracleStep(
                        f"List static routes on {host}.",
                        "srl_exec_cli",
                        {
                            "device_name": host,
                            "command": "info flat from running network-instance "
                            "default static-routes",
                        },
                        contains(
                            r"static-routes route \S+ next-hop-group",
                            "a static route points at a next-hop group",
                        ),
                        evidence=True,
                    ),
                    OracleStep(
                        f"Inspect the next-hop groups on {host}.",
                        "srl_exec_cli",
                        {
                            "device_name": host,
                            "command": "info flat from running network-instance "
                            "default next-hop-groups",
                        },
                        contains(
                            r"group \S+ blackhole", "a next-hop group discards traffic"
                        ),
                        evidence=True,
                    ),
                ],
            )

        def rib_lookup(outputs) -> dict:
            prefixes = _blackhole_prefixes(outputs.get("blackholes", ""))
            if not prefixes:
                # A negative control still needs an independent RIB observation.
                command = vtysh("show ip route vrf all")
            else:
                command = vtysh(*(f"show ip route vrf all {p}" for p in prefixes))
            return {"host_name": host, "command": command, "timeout": 20}

        return OraclePlaybook(
            finding=finding,
            steps=[
                shell(
                    host,
                    "ip route show table all type blackhole 2>&1 | head -20",
                    f"List blackhole routes in every routing table on {host}.",
                    contains(r"^blackhole \d", "a blackhole route is installed"),
                    evidence=True,
                    save_as="blackholes",
                ),
                OracleStep(
                    f"Look up each blackholed prefix in {host}'s routing daemon RIB.",
                    "exec_shell",
                    rib_lookup,
                    Check(
                        "a locally installed (kernel/static) blackhole is selected "
                        "over a route the RIB learns from a routing protocol",
                        _blackhole_overrides_rib,
                    ),
                    evidence=True,
                ),
            ],
        )
