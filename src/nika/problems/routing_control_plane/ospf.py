import ipaddress
import json
import re
from dataclasses import replace

from pydantic import BaseModel, Field

from nika.problems.rca import UnresolvedRootCauseError, node_resource
from nika.problems.support.benchmark_targets import (
    NoValidTargetError,
    hosts_behind_router,
)
from nika.problems.rca.inventory import (
    interface_on,
    iter_link_termination_points,
    kernel_data_interface,
    parse_endpoint,
)
from nika.problems.support.frr import FRR_CONF, frr_config_command, frr_save_config
from nika.problems.support.oracle import (
    compare,
    Check,
    OraclePlaybook,
    OracleStep,
    router_cli,
    srl,
    srl_cli,
    shell,
    vtysh,
)
from nika.problems.base import (
    FailureDomain,
    build_verify_result,
    ProblemBase,
)
from nika.problems.support.router_ops import (
    native_fault_ops,
    native_router_profile,
    profile_routes_with_frr,
)
from nika.problems.support.recovery import FileSnapshot
from nika.runtime.base import RuntimeCapabilityError
from nika.runtime.spec import NodeRole
from nika.service.containerlab.srl_api import srl_subif, srl_instance, srl_json
from nika.problems.support.ospf import (
    ospf_health,
    full_frr_neighbors,
)
from nika.problems.support.polling import wait_until
from nika.utils.logger import system_logger

_NETWORK_RE = re.compile(r"^\s*network\s+(\S+)\s+area\s+(\S+)\s*$", re.MULTILINE)


def _ospf_config_key(value):
    """Compare OSPF configuration with unordered YANG lists."""
    if isinstance(value, dict):
        return {key: _ospf_config_key(item) for key, item in value.items()}
    if isinstance(value, list):
        return sorted(
            (_ospf_config_key(item) for item in value),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
    return value


def _ospf_pair(first, second, read, differs, description, *, read_peer=None):
    """Compare two CLI observations, carrying the first through saved outputs."""
    previous = {}
    read_peer = read_peer or read

    def args(outputs):
        previous["value"] = read(outputs["ospf_local"])
        return second.args

    return [
        replace(
            first,
            save_as="ospf_local",
            expect=Check(
                "the local OSPF setting is readable", lambda o: read(o) is not None
            ),
            evidence=False,
        ),
        replace(
            second,
            args=args,
            expect=Check(
                description,
                lambda o: (
                    previous.get("value") is not None
                    and read_peer(o) is not None
                    and differs(previous["value"], read_peer(o))
                ),
            ),
            evidence=True,
        ),
    ]


def _ospf_interface_step(net_env, host, intf):
    purpose = f"Read OSPF network type, timers, area, and adjacency on {host}:{intf}."
    if (
        getattr(net_env, "backend", None) == "containerlab"
        and native_router_profile(net_env, host) is None
    ):
        return srl(
            host,
            f"info from state network-instance default protocols ospf instance * area * interface {srl_subif(intf)} | as json",
            purpose,
        )
    from nika.net_env.utils.iosxr.common import iosxr_interface
    from nika.net_env.utils.routeros.common import routeros_port

    frr_interface = intf
    if native_router_profile(net_env, host) == "sonic":
        from nika.net_env.utils.sonic.common import sonic_port

        frr_interface = sonic_port(intf) if intf.startswith("eth") else intf
    return router_cli(
        net_env,
        host,
        purpose,
        frr=vtysh(f"show ip ospf interface {frr_interface}"),
        iosxr_command=f"show ospf interface {iosxr_interface(intf)}"
        if native_router_profile(net_env, host) == "iosxr"
        else None,
        routeros_command=(
            "/routing/ospf/interface/print detail where "
            f'interface="{routeros_port(net_env, host, intf)}"'
        )
        if native_router_profile(net_env, host) == "routeros"
        else None,
    )


def _srl_ospf_interface(problem, host, intf, *, state=True):
    instance = problem.runtime.lab_api.srl_protocol_instance(host, "ospf", state=state)
    for area in instance.get("area", []):
        for interface in area.get("interface", []):
            if interface["interface-name"] == srl_subif(intf):
                path = f"/network-instance default protocols ospf instance {instance['name']} area {area['area-id']} interface {interface['interface-name']}"
                return path, interface
    raise RuntimeCapabilityError(f"No OSPF binding on {host}:{intf}")


def _srl_observed_interface(output):
    instance = srl_instance(output, "ospf")
    interfaces = [i for a in instance.get("area", []) for i in a.get("interface", [])]
    return interfaces[0] if len(interfaces) == 1 else {}


def _ospf_timers(output):
    if output.strip().startswith("{"):
        timers = _srl_observed_interface(output)
        return (
            (timers["hello-interval"], timers["dead-interval"])
            if "hello-interval" in timers and "dead-interval" in timers
            else None
        )
    match = re.search(r"Hello (\d+)s?, Dead (\d+)s?", output)
    if match:
        return int(match[1]), int(match[2])
    timers = []
    for key in ("hello-interval", "dead-interval"):
        match = re.search(rf"\b{key}=(\S+)", output)
        if not match:
            return None
        token = match[1]
        parts = re.findall(r"(\d+)([hms])", token)
        if not parts or "".join(n + u for n, u in parts) != token:
            return None
        timers.append(sum(int(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in parts))
    return tuple(timers)


def _ospf_type(output):
    match = re.search(r"Network Type (\S+)|\btype=(\S+)", output)
    return (
        normalize_ospf_network_type(next(g for g in match.groups() if g).rstrip(","))
        if match
        else None
    )


def _ospf_block(config: str) -> str:
    """The ``router ospf`` block of an FRR config (indented member lines)."""
    match = re.search(r"^router ospf\b.*?(?=^\S)", config + "\n!", re.M | re.S)
    return match.group(0) if match else ""


def ospf_networks(config: str) -> list[tuple[str, str]]:
    """``(prefix, area)`` of each ``network`` statement in the ``router ospf`` block."""
    return _NETWORK_RE.findall(_ospf_block(config))


def linked_routers(net_env, host: str) -> list[tuple[str, str, str]]:
    """``(local_intf, peer, peer_intf)`` for each point-to-point link from
    ``host`` to another router in the topology.

    Interfaces carry the kernel names the routers report, so a SONiC port is
    ``Ethernet{4(k-1)}`` rather than its container ``eth{k}``.
    """
    routers = set(getattr(net_env, "routers", None) or []) or {
        name
        for name, identity in (
            getattr(net_env, "machine_identities", None) or {}
        ).items()
        if identity.role == NodeRole.ROUTER
    }
    links = []
    for _key, tps in iter_link_termination_points(net_env):
        if len(tps) != 2:
            continue
        ends = [parse_endpoint(str(tp)) for tp in tps]
        for (node, intf), (peer, peer_intf) in (ends, ends[::-1]):
            if node == host and peer in routers and peer != host:
                links.append(
                    (
                        kernel_data_interface(net_env, node, intf),
                        peer,
                        kernel_data_interface(net_env, peer, peer_intf),
                    )
                )
    return links


_OSPF_IF_SUMMARY = vtysh("show ip ospf interface")


def _ospf_ifaces(output: str) -> dict[str, dict]:
    """Interface -> ``{area, adjacent, passive}`` from :data:`_OSPF_IF_SUMMARY`."""
    ifaces: dict[str, dict] = {}
    current = None
    for line in output.splitlines():
        if m := re.match(r"^(\S+) is (?:up|down)", line):
            current = ifaces.setdefault(
                m.group(1), {"area": None, "adjacent": None, "passive": False}
            )
        elif current is None:
            continue
        elif m := re.search(r"\bArea (?:ID[: ]+)?([0-9.]+)\b", line, re.I):
            area = m[1]
            current["area"] = str(
                ipaddress.IPv4Address(int(area) if area.isdigit() else area)
            )
        elif m := re.search(r"Adjacent neighbor count is (\d+)", line, re.I):
            current["adjacent"] = int(m.group(1))
        elif "Passive" in line:
            current["passive"] = True
    return ifaces


def _peer_ospf_args(peer: str, peer_intf: str) -> dict:
    """Read neighbors and the selected peer interface in one FRR CLI call."""
    return {
        "host_name": peer,
        "command": vtysh(
            "show ip ospf neighbor", f"show ip ospf interface {peer_intf}"
        ),
        "timeout": 15,
    }


def _area_differs(output: str) -> bool:
    """The peer interface sits in an area other than ``host_area=`` and has
    no adjacency, while the peer holds Full adjacencies elsewhere (its own
    area configuration works)."""
    host = re.search(r"\bhost_area=(\S+)", output)
    peer = _ospf_ifaces(output)
    return (
        bool(host)
        and bool(re.search(r"\sFull/", output))
        and any(
            info["area"] and info["area"] != host.group(1) and info["adjacent"] == 0
            for info in peer.values()
        )
    )


def _enabled_without_adjacency(output: str) -> bool:
    """The peer interface runs OSPF (not passive) and has no adjacency."""
    peer = _ospf_ifaces(output)
    return any(
        info["area"] and not info["passive"] and info["adjacent"] == 0
        for info in peer.values()
    )


_INTERFACE_RE = re.compile(r"^interface\s+(\S+)\s*$")
_INTERFACE_AREA_RE = re.compile(r"^\s+ip ospf area\s+(\S+)\s*$")


def _ospf_interface_areas(config: str) -> list[tuple[str, str]]:
    """Extract ``(interface, area)`` bindings from FRR config."""
    bindings = []
    interface = None
    for line in config.splitlines():
        if match := _INTERFACE_RE.fullmatch(line):
            interface = match[1]
        elif line and not line[0].isspace() and not line.startswith("!"):
            interface = None
        elif interface and (match := _INTERFACE_AREA_RE.fullmatch(line)):
            bindings.append((interface, match[1]))
    return bindings


_INTERFACE_ADDRESS_RE = re.compile(r"^\s+ip address\s+(\S+)\s*$")


def ospf_area_prefixes(config: str) -> list[tuple[str, str]]:
    """``(prefix, area)`` OSPF covers, from either binding style of an FRR config."""
    networks = ospf_networks(config)
    if networks:
        return networks
    addresses: dict[str, list[str]] = {}
    interface = None
    for line in config.splitlines():
        if match := _INTERFACE_RE.fullmatch(line):
            interface = match[1]
        elif line and not line[0].isspace() and not line.startswith("!"):
            interface = None
        elif interface and (match := _INTERFACE_ADDRESS_RE.fullmatch(line)):
            addresses.setdefault(interface, []).append(match[1])
    return [
        (str(ipaddress.ip_interface(address).network), area)
        for interface, area in _ospf_interface_areas(config)
        for address in addresses.get(interface, [])
    ]


def _ospf_area_bindings(
    config: str,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Extract one supported OSPF binding style, rejecting mixed active syntax."""
    networks = ospf_networks(config)
    interfaces = _ospf_interface_areas(config)
    if networks and interfaces:
        raise RuntimeCapabilityError(
            "OSPF configuration mixes network statements and interface area bindings"
        )
    return networks, interfaces


# ==================================================================
# Problem: OSPF Area Misconfiguration
# ==================================================================


class OSPFAreaMisconfigParams(BaseModel):
    """Parameters for injecting an OSPF area misconfiguration fault."""

    host_name: str = Field(description="Target router host name.")


class OSPFAreaMisconfig(ProblemBase):
    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"
    root_cause_name: str = "ospf_area_misconfiguration"
    CONFUSABLE_WITH = ("ospf_area_range_suppression", "ospf_stub_area_mismatch")
    description = "OSPF area is misconfigured between neighbors."
    effect_protocol = "ospf"
    supported_backends = ("kathara", "containerlab")

    TAGS: str = ["ospf"]
    native_router_operations = frozenset(
        {"ospf_interface_areas", "renumber_ospf_area", "save_config", "restore_config"}
    )

    Params = OSPFAreaMisconfigParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": ctx.router0}

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self.logger = system_logger

    def root_cause_resources(self, params: OSPFAreaMisconfigParams):
        return [node_resource(params.host_name)]

    def _inject_native(self, params: OSPFAreaMisconfigParams, ops) -> None:
        # Move the router's first area to a wrong area ID, the native form of
        # rewriting FRR ``network ... area`` statements.
        areas = ops.ospf_interface_areas()
        if not areas:
            raise RuntimeError(f"Could not find OSPF area on {params.host_name}")
        self._orig_areas = set(areas)
        self._ospf_native_config = ops.save_config()
        correct_area = areas[0]
        wrong_area = "0.0.0.66" if correct_area != "0.0.0.66" else "0.0.0.99"
        self._area_move = (correct_area, wrong_area)
        ops.renumber_ospf_area(correct_area, wrong_area)
        self.logger.info(
            f"Injected OSPF area misconfiguration on {params.host_name} from "
            f"area {correct_area} to {wrong_area}."
        )

    def oracle_playbook(self, params: OSPFAreaMisconfigParams) -> OraclePlaybook:
        host = params.host_name
        links = linked_routers(self.net_env, host)
        if not links:
            raise RuntimeCapabilityError(f"No router linked to {host}.")

        profile = native_router_profile(self.net_env, host)
        if profile in {"iosxr", "routeros"}:
            peer = links[0][1]

            def areas(output):
                values = re.findall(
                    r"(?:Area(?: ID)?[: ]+|area-id=)([0-9.]+)", output, re.I
                )
                return {
                    str(ipaddress.IPv4Address(int(value))) if value.isdigit() else value
                    for value in values
                }

            return OraclePlaybook(
                finding=f"{host} and {peer} use different OSPF areas.",
                steps=[
                    router_cli(
                        self.net_env,
                        host,
                        "Read the local OSPF area configuration.",
                        Check(
                            "a local area is configured", lambda out: bool(areas(out))
                        ),
                        frr=_OSPF_IF_SUMMARY,
                        sonic_command=vtysh("show ip ospf interface"),
                        iosxr_command="show ospf interface",
                        routeros_command="/routing ospf area print detail",
                        save_as="local_area",
                    ),
                    router_cli(
                        self.net_env,
                        peer,
                        "Compare the peer's OSPF area configuration.",
                        compare(
                            "the peer and local OSPF areas differ",
                            lambda out, outputs: (
                                bool(areas(out))
                                and bool(areas(outputs.get("local_area", "")))
                                and areas(out).isdisjoint(areas(outputs["local_area"]))
                            ),
                        ),
                        frr=_OSPF_IF_SUMMARY,
                        sonic_command=vtysh("show ip ospf interface"),
                        iosxr_command="show ospf interface",
                        routeros_command="/routing ospf area print detail",
                        evidence=True,
                    ),
                ],
            )
        if srl_cli(self.net_env, host):
            observed = {}

            def lone_binding(output):
                instance = srl_instance(output, "ospf")
                bindings = {
                    interface["interface-name"]: (area["area-id"], interface)
                    for area in instance.get("area", [])
                    for interface in area.get("interface", [])
                }
                return next(
                    (
                        (link, area)
                        for link in links
                        if (binding := bindings.get(srl_subif(link[0])))
                        and (area := binding[0])
                        and not binding[1].get("passive", False)
                        and binding[1].get("admin-state", "enable") == "enable"
                        and not any(
                            n.get("adjacency-state", "").endswith("full")
                            for n in binding[1].get("neighbor", [])
                        )
                    ),
                    None,
                )

            def peer_args(outputs):
                binding = lone_binding(outputs["host_ospf"])
                if binding is None:
                    raise ValueError(f"No isolated OSPF router link on {host}")
                (_intf, peer, peer_intf), area = binding
                observed["area"] = area
                return {
                    "device_name": peer,
                    "command": "info from state network-instance default protocols ospf "
                    f"instance * area * interface {srl_subif(peer_intf)} | as json",
                }

            def different_area(output):
                instance = srl_instance(output, "ospf")
                return any(
                    area["area-id"] != observed.get("area")
                    and not any(
                        n.get("adjacency-state", "").endswith("full")
                        for n in interface.get("neighbor", [])
                    )
                    for area in instance.get("area", [])
                    for interface in area.get("interface", [])
                )

            return OraclePlaybook(
                finding=f"{host} uses a different OSPF area than its neighbor on the same link.",
                steps=[
                    srl(
                        host,
                        "info from state network-instance default protocols ospf "
                        "instance * area * interface * | as json",
                        f"Find an OSPF router link without a Full adjacency on {host}.",
                        Check(
                            "an enabled router binding has no Full adjacency",
                            lambda o: lone_binding(o) is not None,
                        ),
                        save_as="host_ospf",
                    ),
                    OracleStep(
                        "Compare the OSPF area on the neighbor's side of that link.",
                        "srl_exec_cli",
                        peer_args,
                        Check(
                            "the link uses different areas and has no Full adjacency",
                            different_area,
                        ),
                        evidence=True,
                        attempts=6,
                        interval_sec=10,
                    ),
                ],
            )

        def lone_ifaces(output: str) -> list[str]:
            ifaces = _ospf_ifaces(output)
            return [
                intf
                for intf, _peer, _peer_intf in links
                if (info := ifaces.get(intf))
                and info["area"]
                and not info["passive"]
                and info["adjacent"] == 0
            ]

        def selected_link(outputs):
            lone = lone_ifaces(outputs.get("host_ospf", ""))
            return next((link for link in links if link[0] in lone), links[0])

        xr_peer = all(
            native_router_profile(self.net_env, peer) == "iosxr" for _, peer, _ in links
        )

        def peer_args(outputs) -> dict:
            _, peer, peer_intf = selected_link(outputs)
            if xr_peer:
                return {"router_name": peer, "command": "show ospf interface"}
            return _peer_ospf_args(peer, peer_intf)

        def area_differs(output, outputs):
            local = _ospf_ifaces(outputs.get("host_ospf", ""))
            intf, _, peer_intf = selected_link(outputs)
            area = (local.get(intf) or {}).get("area")
            if xr_peer:
                from nika.net_env.utils.iosxr.common import container_interface

                interfaces = _ospf_ifaces(output)
                peer = next(
                    (
                        info
                        for name, info in interfaces.items()
                        if container_interface(name) == peer_intf
                    ),
                    {},
                )
                return bool(
                    area
                    and peer.get("area")
                    and peer["area"] != area
                    and peer["adjacent"] == 0
                    and any(info["adjacent"] for info in interfaces.values())
                )
            return bool(area) and _area_differs(f"host_area={area}\n{output}")

        return OraclePlaybook(
            finding=(
                f"{host} places its OSPF interfaces in a different area than its "
                "neighbors use on the same links, so the adjacencies never form."
            ),
            steps=[
                shell(
                    host,
                    vtysh("show ip ospf neighbor"),
                    f"List {host}'s OSPF neighbors.",
                ),
                shell(
                    host,
                    _OSPF_IF_SUMMARY,
                    f"Read the area and adjacency count of {host}'s OSPF interfaces.",
                    Check(
                        "a non-passive OSPF interface toward a router has no adjacency",
                        lambda o: bool(lone_ifaces(o)),
                    ),
                    evidence=True,
                    save_as="host_ospf",
                ),
                OracleStep(
                    "Compare the OSPF area on the neighbor's side of that link.",
                    "iosxr_exec" if xr_peer else "exec_shell",
                    peer_args,
                    compare(
                        "the neighbor's interface is in another area and has no adjacency while other adjacencies are Full",
                        area_differs,
                    ),
                    evidence=True,
                    # The neighbor keeps the adjacency until its dead interval.
                    attempts=6,
                    interval_sec=10,
                ),
            ],
        )

    def inject_fault(self, params: OSPFAreaMisconfigParams):
        if srl_cli(self.net_env, params.host_name):
            host = params.host_name
            api = self.runtime.lab_api
            instance = api.srl_protocol_instance(host, "ospf", state=False)
            self._srl_area_before = instance
            self._srl_area_health = ospf_health(self, host)
            area = instance["area"][0]["area-id"]
            used = {item["area-id"] for item in instance["area"]}
            candidate = 66
            while str(ipaddress.IPv4Address(candidate)) in used:
                candidate += 1
            wrong = str(ipaddress.IPv4Address(candidate))
            self._area_move = area, wrong
            base = f"/network-instance default protocols ospf instance {instance['name']} area"
            flat = api.srl_exec_cli(host, f"info flat from running {base} {area}")
            self._srl_area_restore = [
                line.removeprefix("set ")
                for line in flat.splitlines()
                if line.startswith("set /")
            ]
            if not self._srl_area_restore:
                raise RuntimeCapabilityError(f"No OSPF area configuration on {host}")
            api.srl_configure(
                host,
                f"delete {base} {area}",
                *(
                    line.replace(f" area {area}", f" area {wrong}", 1)
                    for line in self._srl_area_restore
                ),
            )
            return
        ops = native_fault_ops(self, params.host_name, "renumber_ospf_area")
        if ops is not None:
            self._inject_native(params, ops)
            return
        running_cfg = self.runtime.exec(
            params.host_name, "vtysh -c 'show running-config'"
        )
        statements, interface_bindings = _ospf_area_bindings(running_cfg)
        self._area_original_bindings = (statements, interface_bindings)
        self._ospf_file = FileSnapshot.capture(self.runtime, params.host_name, FRR_CONF)
        if not statements and not interface_bindings:
            raise RuntimeError(f"Could not find OSPF area on {params.host_name}")
        correct_area = (statements or interface_bindings)[0][-1]
        wrong_area = "66" if correct_area != "66" else "99"
        self._area_move = (correct_area, wrong_area)
        # Keep the original area set in memory; a .bak file would expose it.
        self._orig_areas = {binding[-1] for binding in statements + interface_bindings}
        # Move the bindings in the running daemon (no restart), then keep the
        # startup file consistent with it.
        if statements:
            moves = [
                line
                for prefix, area in statements
                if area == correct_area
                for line in (
                    f"no network {prefix} area {area}",
                    f"network {prefix} area {wrong_area}",
                )
            ]
            self.runtime.exec(
                params.host_name, frr_config_command("router ospf", *moves)
            )
            self.runtime.exec(
                params.host_name,
                f"sed -i -E 's/(area ){correct_area}$/\\1{wrong_area}/g' {FRR_CONF}",
            )
        else:
            moves = [
                line
                for interface, area in interface_bindings
                if area == correct_area
                for line in (
                    f"interface {interface}",
                    f"no ip ospf area {area}",
                    f"ip ospf area {wrong_area}",
                )
            ]
            self.runtime.exec(params.host_name, frr_config_command(*moves))
            self.runtime.exec(
                params.host_name,
                "sed -i -E "
                f"'s/^([[:space:]]*ip ospf area ){re.escape(correct_area)}$/\\1{wrong_area}/' "
                f"{FRR_CONF}",
            )
        self.logger.info(
            f"Injected OSPF area misconfiguration on {params.host_name} from area {correct_area} to {wrong_area}."
        )

    def recover_fault(self, params: OSPFAreaMisconfigParams) -> dict:
        move = getattr(self, "_area_move", None)
        if move is None:
            return build_verify_result(
                self.root_cause_name, False, {"error": "no_recovery_snapshot"}
            )
        if srl_cli(self.net_env, params.host_name):
            host = params.host_name
            api = self.runtime.lab_api
            instance = self._srl_area_before
            base = f"/network-instance default protocols ospf instance {instance['name']} area"
            api.srl_configure(host, f"delete {base} {move[1]}", *self._srl_area_restore)

            def healthy():
                current = ospf_health(self, host)
                return all(
                    values <= current[key]
                    for key, values in self._srl_area_health.items()
                )

            restored = wait_until(healthy, 120, interval_s=3)
            return build_verify_result(
                self.root_cause_name,
                restored
                and _ospf_config_key(
                    api.srl_protocol_instance(host, "ospf", state=False)
                )
                == _ospf_config_key(instance),
                {"host": host, "routing_restored": restored},
            )
        original, wrong = move
        ops = native_fault_ops(self, params.host_name, "renumber_ospf_area")
        if ops is not None:
            ops.restore_config(self._ospf_native_config)
            restored = set(ops.ospf_interface_areas()) == self._orig_areas
        else:
            networks, interfaces = self._area_original_bindings
            if networks:
                commands = ["router ospf"]
                for prefix, area in networks:
                    if area == original:
                        commands += [
                            f"no network {prefix} area {wrong}",
                            f"network {prefix} area {area}",
                        ]
            else:
                commands = []
                for interface, area in interfaces:
                    if area == original:
                        commands += [
                            f"interface {interface}",
                            f"no ip ospf area {wrong}",
                            f"ip ospf area {area}",
                            "exit",
                        ]
            self.runtime.exec(params.host_name, frr_config_command(*commands))
            self._ospf_file.restore(self.runtime, params.host_name)
            file_restored = True
            current = self.runtime.exec(
                params.host_name, "vtysh -c 'show running-config'"
            )
            restored = file_restored and _ospf_area_bindings(current) == (
                networks,
                interfaces,
            )
        return build_verify_result(
            self.root_cause_name,
            bool(restored),
            {"host": params.host_name, "bindings_restored": bool(restored)},
        )

    def verify_fault(self, params: OSPFAreaMisconfigParams) -> dict:
        """Verify that the original OSPF area bindings moved to a different area."""
        if srl_cli(self.net_env, params.host_name):
            from copy import deepcopy

            before = getattr(self, "_srl_area_before", None)
            move = getattr(self, "_area_move", None)
            if before is None or move is None:
                return build_verify_result(
                    self.root_cause_name, False, {"error": "no_recovery_snapshot"}
                )
            expected = deepcopy(before)
            original, wrong = move
            for area in expected["area"]:
                if area["area-id"] == original:
                    area["area-id"] = wrong
            current = self.runtime.lab_api.srl_protocol_instance(
                params.host_name, "ospf", state=False
            )
            return build_verify_result(
                self.root_cause_name,
                _ospf_config_key(current) == _ospf_config_key(expected),
                {"host": params.host_name, "area_move": self._area_move},
            )
        ops = native_fault_ops(self, params.host_name, "ospf_interface_areas")
        if ops is not None:
            orig_areas = set(getattr(self, "_orig_areas", None) or ())
            running_areas = set(ops.ospf_interface_areas())
            details = {
                "host": params.host_name,
                "orig_areas": sorted(orig_areas),
                "running_areas": sorted(running_areas),
            }
            # A provider persists the change itself; verify the running daemon.
            return build_verify_result(
                fault_type=self.root_cause_name,
                verified=bool(running_areas) and running_areas != orig_areas,
                details=details,
            )
        file_config = self.runtime.exec(params.host_name, "cat /etc/frr/frr.conf")
        running_config = self.runtime.exec(
            params.host_name, "vtysh -c 'show running-config' 2>/dev/null"
        )
        file_networks, file_interfaces = _ospf_area_bindings(file_config)
        running_networks, running_interfaces = _ospf_area_bindings(running_config)
        file_areas = {binding[-1] for binding in file_networks + file_interfaces}
        orig_areas = set(getattr(self, "_orig_areas", None) or ())
        running_areas = {
            binding[-1] for binding in running_networks + running_interfaces
        }
        file_changed = (
            bool(file_areas) and bool(orig_areas) and file_areas != orig_areas
        )
        daemon_changed = bool(running_areas) and running_areas != orig_areas
        verified = file_changed and daemon_changed
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=verified,
            details={
                "host": params.host_name,
                "file_areas": list(file_areas),
                "orig_areas": list(orig_areas),
                "running_areas": list(running_areas),
            },
        )


# ==================================================================
# Problem: OSPF Neighbor Missing
# ==================================================================


# sed address range for the ``router ospf`` block: FRR indents block members, so
# the block ends at the next unindented line (``!``, ``exit``, next ``router``).
_OSPF_BLOCK_RANGE = "/^router ospf/,/^[^[:space:]]/"


class OSPFNeighborMissingParams(BaseModel):
    """Parameters for injecting an OSPF neighbor missing fault."""

    host_name: str = Field(description="Target router host name.")


class OSPFNeighborMissing(ProblemBase):
    """One OSPF interface loses its protocol binding and stops sending Hellos.

    RFC 2328 section 9.2 describes interface activation; section 10.3 expires
    the neighbor after its inactivity timer. Remove a binding covering exactly
    one Full adjacency, preserving the other bindings and node ground truth.
    https://www.rfc-editor.org/rfc/rfc2328#section-9.2
    SR Linux OSPF instance and interface configuration:
    https://documentation.nokia.com/srlinux/24-10/books/routing-protocols/ospf.html
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"
    root_cause_name: str = "ospf_neighbor_missing"
    description = "Expected OSPF neighbor adjacency is missing."
    effect_protocol = "ospf"

    TAGS: str = ["ospf"]
    supported_backends = ("kathara", "containerlab")
    native_router_operations = frozenset(
        {
            "ospf_neighbors",
            "ospf_bindings",
            "remove_ospf_binding",
            "ipv4_addresses",
            "ospf_routes",
            "save_config",
            "restore_config",
        }
    )

    Params = OSPFNeighborMissingParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": ctx.router0}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.problems.support.benchmark_targets import require_node_capability

        require_node_capability(
            ctx, cls.root_cause_name, inject.get("host_name"), "ospf"
        )

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self.logger = system_logger

    def root_cause_resources(self, params: OSPFNeighborMissingParams):
        return [node_resource(params.host_name)]

    def _route_prefixes(self, host: str) -> set[str]:
        ops = native_fault_ops(self, host, "ospf_routes")
        if ops is not None:
            return ops.ospf_routes()
        return set(
            json.loads(self.runtime.exec(host, "vtysh -c 'show ip route ospf json'"))
        )

    def _single_adjacency_binding(self, host: str) -> tuple[str, str, str]:
        """Select one network or interface binding covering exactly one Full peer."""
        config = self.runtime.exec(host, "vtysh -c 'show running-config'")
        statements, interfaces = _ospf_area_bindings(config)
        raw = self.runtime.exec(host, "vtysh -c 'show ip ospf neighbor json'")
        self._frr_neighbors = full_frr_neighbors(raw)
        try:
            neighbors = json.loads(raw).get("neighbors") or {}
        except (ValueError, AttributeError):
            neighbors = {}
        full_peers = []
        for entries in neighbors.values():
            for entry in entries if isinstance(entries, list) else [entries]:
                if not isinstance(entry, dict) or not str(
                    entry.get("nbrState", "")
                ).startswith("Full"):
                    continue
                iface_name = str(entry.get("ifaceName", ""))
                if ":" not in iface_name:
                    continue
                interface, address = iface_name.split(":", 1)
                try:
                    full_peers.append((interface, ipaddress.ip_address(address)))
                except ValueError:
                    continue
        local_ips = [address for _, address in full_peers]
        for prefix, area in statements:
            network = ipaddress.ip_network(prefix, strict=False)
            if sum(ip in network for ip in local_ips) == 1:
                return "network", prefix, area
        for interface, area in interfaces:
            if (
                sum(peer_interface == interface for peer_interface, _ in full_peers)
                == 1
            ):
                return "interface", interface, area
        raise RuntimeCapabilityError(
            f"{type(self).__name__}: no OSPF binding on {host!r} covers exactly one Full adjacency."
        )

    def oracle_playbook(self, params: OSPFNeighborMissingParams) -> OraclePlaybook:
        host = params.host_name
        links = linked_routers(self.net_env, host)
        if not links:
            raise RuntimeCapabilityError(f"No router linked to {host}.")
        if (
            getattr(self.net_env, "backend", None) == "containerlab"
            and native_router_profile(self.net_env, params.host_name) != "sonic"
        ):
            return self._srl_oracle_playbook(host, links)
        if native_router_profile(self.net_env, host) is not None:
            return self._native_oracle_playbook(host, links)

        def uncovered(output: str) -> list[str]:
            """Router-facing interfaces that are up and addressed but not in OSPF.

            Empty when ospfd lists no interface at all: then OSPF itself is
            down, which is not a missing neighbor configuration.
            """
            ospf = _ospf_ifaces(output)
            if not ospf:
                return []
            up = {
                m.group(1)
                for m in re.finditer(
                    r"^(\S+?)(?:@\S+)?\s+UP\s+\d+\.\d+\.\d+\.\d+/", output, re.M
                )
            }
            return [intf for intf, *_ in links if intf in up and intf not in ospf]

        def peer_args(outputs) -> dict:
            missing = uncovered(outputs.get("host_ospf", ""))
            _, peer, peer_intf = next(
                (link for link in links if link[0] in missing), links[0]
            )
            return _peer_ospf_args(peer, peer_intf)

        return OraclePlaybook(
            finding=(
                f"{host}'s OSPF configuration no longer covers one of its router "
                "links, so the neighbor on that link expects an adjacency that "
                f"{host} never forms."
            ),
            steps=[
                shell(
                    host,
                    vtysh("show ip ospf neighbor"),
                    f"List {host}'s OSPF neighbors.",
                ),
                shell(
                    host,
                    f"{_OSPF_IF_SUMMARY}; ip -br -4 addr",
                    f"Compare {host}'s OSPF interfaces with its addressed links.",
                    Check(
                        "an up, addressed router link lacks OSPF while other interfaces run it, distinguishing an omitted binding from link loss or a stopped process",
                        lambda o: bool(uncovered(o)),
                    ),
                    evidence=True,
                    save_as="host_ospf",
                ),
                OracleStep(
                    "Check OSPF on the neighbor's side of that link.",
                    "exec_shell",
                    peer_args,
                    Check(
                        "the peer runs non-passive OSPF without an adjacency, excluding disabled peer participation as the cause of the missing neighbor",
                        _enabled_without_adjacency,
                    ),
                    evidence=True,
                    # The neighbor keeps the adjacency until its dead interval.
                    attempts=6,
                    interval_sec=10,
                ),
            ],
        )

    def _native_oracle_playbook(self, host, links):
        from nika.net_env.utils.iosxr.common import iosxr_interface
        from nika.net_env.utils.routeros.common import routeros_port
        from nika.net_env.utils.routeros.parse import routeros_terse_rows

        profile = native_router_profile(self.net_env, host)

        def port(node, intf):
            if profile == "sonic":
                from nika.net_env.utils.sonic.common import sonic_port

                return sonic_port(intf) if intf.startswith("eth") else intf
            return (
                iosxr_interface(intf)
                if profile == "iosxr"
                else routeros_port(self.net_env, node, intf)
            )

        observed = {}

        def running(output):
            observed["running"] = {
                row["name"] for row in routeros_terse_rows(output) if "name" in row
            }
            return bool(observed["running"])

        def bindings(output):
            observed["ospf"] = output
            return bool(re.search(r"Area |area=", output))

        def uncovered(output):
            ospf = observed.get("ospf", "")
            if not re.search(r"Area |area=", ospf):
                return False
            if profile == "iosxr":
                addressed = set(
                    re.findall(
                        r"^(\S+)\s+\d+\.\d+\.\d+\.\d+\s+Up\s+Up", output, re.M | re.I
                    )
                )
            elif profile == "sonic":
                addressed = set(
                    re.findall(
                        r"^\s*(Ethernet\d+)\s+\S*\s*\d+\.\d+\.\d+\.\d+/\d+\s+up/up",
                        output,
                        re.I | re.M,
                    )
                )
            else:
                addressed = {
                    row["interface"]
                    for row in routeros_terse_rows(output)
                    if "address" in row and "interface" in row
                } & observed.get("running", set())
            missing = [
                link
                for link in links
                if port(host, link[0]) in addressed
                and not re.search(
                    rf"(?<![\w/]){re.escape(port(host, link[0]))}(?![\w/])", ospf
                )
            ]
            observed["missing"] = missing
            return bool(missing)

        active_peers = set()
        peer_steps = []
        for index, link in enumerate(links):
            _, peer, intf = link

            def peer_enabled(output, candidate=link, last=index == len(links) - 1):
                enabled = bool(re.search(r"Area |area=", output))
                if enabled:
                    active_peers.add(candidate)
                else:
                    active_peers.discard(candidate)
                return (
                    bool(active_peers.intersection(observed.get("missing", [])))
                    if last
                    else enabled
                )

            last = index == len(links) - 1
            peer_steps.append(
                replace(
                    _ospf_interface_step(self.net_env, peer, intf),
                    expect=Check(
                        "the peer still runs OSPF on an observed uncovered link"
                        if last
                        else "the peer runs OSPF on this router link",
                        peer_enabled,
                    ),
                    evidence=last,
                    attempts=6,
                    interval_sec=10,
                )
            )
        steps = (
            [
                router_cli(
                    self.net_env,
                    host,
                    f"List running Ethernet ports on {host}.",
                    Check("the router reports running Ethernet ports", running),
                    frr="ip -br link",
                    sonic_command="show interfaces status",
                    routeros_command="/interface/ethernet/print terse where running=yes",
                )
            ]
            if profile == "routeros"
            else []
        )
        return OraclePlaybook(
            finding=f"{host} has an addressed router link missing from its running OSPF interfaces while the peer runs OSPF.",
            steps=steps
            + [
                router_cli(
                    self.net_env,
                    host,
                    f"List the live OSPF interfaces on {host}.",
                    Check(
                        "OSPF runs on at least one interface, excluding a stopped OSPF process",
                        bindings,
                    ),
                    frr=_OSPF_IF_SUMMARY,
                    sonic_command=vtysh("show ip ospf interface"),
                    iosxr_command="show ospf interface",
                    routeros_command="/routing/ospf/interface/print terse",
                    save_as="host_ospf",
                ),
                router_cli(
                    self.net_env,
                    host,
                    f"Find an addressed router link omitted from OSPF on {host}.",
                    Check(
                        "an up, addressed router link lacks OSPF while OSPF runs elsewhere, distinguishing an omitted binding from link, timer, or authentication failures",
                        uncovered,
                    ),
                    frr="ip -br -4 addr",
                    sonic_command="show ip interfaces",
                    iosxr_command="show ipv4 interface brief",
                    routeros_command="/ip/address/print terse",
                    evidence=True,
                ),
            ]
            + peer_steps,
        )

    def _srl_oracle_playbook(self, host, links):
        observed = {}

        def local(output):
            instance = srl_instance(output, "ospf")
            enabled = {
                i["interface-name"]
                for a in instance.get("area", [])
                for i in a.get("interface", [])
            }
            missing = [link for link in links if srl_subif(link[0]) not in enabled]
            if len(missing) != 1 or not enabled:
                return False
            observed["link"] = missing[0]
            return True

        def peer_args(_outputs):
            _, peer, intf = observed["link"]
            return {
                "device_name": peer,
                "command": f"info from state network-instance default protocols ospf instance * area * interface {srl_subif(intf)} | as json",
            }

        def interface_args(_outputs):
            intf, _, _ = observed["link"]
            port = srl_subif(intf).split(".")[0]
            return {
                "device_name": host,
                "command": f"info from state interface {port} | as json",
            }

        def addressed(output):
            return any(
                interface.get("oper-state") == "up"
                and any(
                    sub.get("index") == 0
                    and sub.get("oper-state") == "up"
                    and bool(sub.get("ipv4", {}).get("address"))
                    for sub in interface.get("subinterface", [])
                )
                for interface in srl_json(output).get("interface", [])
            )

        return OraclePlaybook(
            f"{host} lacks one router-facing OSPF interface binding while its peer still runs OSPF.",
            [
                srl(
                    host,
                    "info from running network-instance default protocols ospf | as json",
                    "Read the target's OSPF interface bindings.",
                    Check(
                        "exactly one router-facing interface lacks an OSPF binding",
                        local,
                    ),
                    evidence=True,
                ),
                OracleStep(
                    "Inspect the interface whose OSPF binding is missing.",
                    "srl_exec_cli",
                    interface_args,
                    Check(
                        "the physical port and its addressed IPv4 subinterface remain up",
                        addressed,
                    ),
                    evidence=True,
                ),
                OracleStep(
                    "Read OSPF on the peer's side of the missing binding.",
                    "srl_exec_cli",
                    peer_args,
                    Check(
                        "the peer interface runs OSPF and has no Full adjacency",
                        lambda o: (
                            bool(i := _srl_observed_interface(o))
                            and not i.get("passive", False)
                            and not any(
                                n["adjacency-state"]
                                .split(":")[-1]
                                .lower()
                                .startswith("full")
                                for n in i.get("neighbor", [])
                            )
                        ),
                    ),
                    evidence=True,
                    attempts=12,
                    interval_sec=10,
                ),
            ],
        )

    def inject_fault(self, params: OSPFNeighborMissingParams):
        if (
            getattr(self.net_env, "backend", None) == "containerlab"
            and native_router_profile(self.net_env, params.host_name) != "sonic"
        ):
            host = params.host_name
            self._srl_health = ospf_health(self, host)
            neighbors = self.runtime.lab_api.srl_ospf_neighbors(host)
            interface = next(
                (
                    n["iface"]
                    for n in neighbors
                    if n["state"].lower().startswith("full")
                    and sum(r["iface"] == n["iface"] for r in neighbors) == 1
                ),
                None,
            )
            if interface is None:
                raise RuntimeCapabilityError(f"No single Full OSPF adjacency on {host}")
            path, binding = _srl_ospf_interface(self, host, interface, state=False)
            self._srl_binding = path, binding
            flat = self.runtime.lab_api.srl_exec_cli(
                host, "info flat from running " + path
            )
            self._srl_restore = [
                line.removeprefix("set ")
                for line in flat.splitlines()
                if line.startswith("set /")
            ]
            if not self._srl_restore:
                raise RuntimeCapabilityError(
                    f"Unreadable OSPF binding on {host}:{interface}"
                )
            self._srl_before = self.runtime.lab_api.srl_protocol_instance(
                host, "ospf", state=False
            )
            self.runtime.lab_api.srl_configure(host, f"delete {path}")
            return
        self._original_routes = self._route_prefixes(params.host_name)
        ops = native_fault_ops(self, params.host_name, "remove_ospf_binding")
        if ops is not None:
            neighbors = [
                n for n in ops.ospf_neighbors() if n.state.lower().startswith("full")
            ]
            bindings = ops.ospf_bindings()
            binding = next(
                (
                    key
                    for key, interfaces in bindings.items()
                    if sum(n.interface in interfaces for n in neighbors) == 1
                ),
                None,
            )
            if binding is None:
                raise RuntimeCapabilityError(
                    f"No OSPF binding on {params.host_name!r} covers exactly one Full adjacency."
                )
            self._saved_config = ops.save_config()
            self._native_bindings = bindings
            self._native_neighbors = {
                (n.router_id, n.address, n.interface) for n in neighbors
            }
            self._dropped_native_binding = binding
            ops.remove_ospf_binding(binding)
            return
        # Drop the one binding that brings a single adjacency into OSPF, the
        # way a deleted ``network`` line loses that neighbor and only it. The
        # startup file loses the line too, leaving no commented-out line that
        # points at the change.
        kind, binding, area = self._single_adjacency_binding(params.host_name)
        if kind == "network":
            prefix = binding
            self.runtime.exec(
                params.host_name,
                frr_config_command("router ospf", f"no network {prefix} area {area}"),
            )
            line = f"network {prefix} area {area}".replace(".", "\\.").replace(
                "/", "\\/"
            )
            self.runtime.exec(
                params.host_name,
                "sed -i -E "
                f"'{_OSPF_BLOCK_RANGE} {{/^[[:space:]]+{line}[[:space:]]*$/d}}' "
                f"{FRR_CONF}",
            )
        else:
            interface = binding
            self.runtime.exec(
                params.host_name,
                frr_config_command(f"interface {interface}", f"no ip ospf area {area}"),
            )
            interface_pattern = re.escape(interface)
            self.runtime.exec(
                params.host_name,
                "sed -i -E "
                f"'/^interface {interface_pattern}$/,/^[^[:space:]!#]/ "
                f"{{/^[[:space:]]*ip ospf area {re.escape(area)}$/d}}' "
                f"{FRR_CONF}",
            )
        self._dropped_binding = (kind, binding, area)
        self.logger.info(
            f"Injected OSPF neighbor missing on {params.host_name} "
            f"(removed {kind} binding {binding} area {area})."
        )

    def verify_fault(self, params: OSPFNeighborMissingParams) -> dict:
        """Verify one OSPF binding is gone while the other bindings remain."""
        if (
            getattr(self.net_env, "backend", None) == "containerlab"
            and native_router_profile(self.net_env, params.host_name) != "sonic"
        ):
            from copy import deepcopy

            expected = deepcopy(self._srl_before)
            _, binding = self._srl_binding
            for area in expected["area"]:
                area["interface"] = [
                    i
                    for i in area["interface"]
                    if i["interface-name"] != binding["interface-name"]
                ]
            running = self.runtime.lab_api.srl_protocol_instance(
                params.host_name, "ospf", state=False
            )
            return build_verify_result(
                fault_type=self.root_cause_name,
                verified=running == expected,
                details={
                    "host": params.host_name,
                    "removed_interface": binding["interface-name"],
                },
            )
        ops = native_fault_ops(self, params.host_name, "ospf_bindings")
        if ops is not None:
            before = getattr(self, "_native_bindings", {})
            dropped = getattr(self, "_dropped_native_binding", None)
            running = ops.ospf_bindings()
            return build_verify_result(
                fault_type=self.root_cause_name,
                verified=bool(dropped)
                and running == {k: v for k, v in before.items() if k != dropped},
                details={
                    "host": params.host_name,
                    "dropped_binding": dropped,
                    "bindings_before": len(before),
                    "bindings_after": len(running),
                },
            )
        kind, binding, area = getattr(self, "_dropped_binding", None) or (
            None,
            None,
            None,
        )
        file_config = self.runtime.exec(params.host_name, f"cat {FRR_CONF}")
        running_config = self.runtime.exec(
            params.host_name, "vtysh -c 'show running-config' 2>/dev/null"
        )
        file_networks, file_interfaces = _ospf_area_bindings(file_config)
        running_networks, running_interfaces = _ospf_area_bindings(running_config)
        if kind == "interface":
            verified = (
                (binding, area) not in running_interfaces
                and (binding, area) not in file_interfaces
                and set(file_interfaces) == set(running_interfaces)
                and bool(running_interfaces)
                and not file_networks
                and not running_networks
            )
        else:
            verified = (
                kind == "network"
                and (binding, area) not in running_networks
                and (binding, area) not in file_networks
                and set(file_networks) == set(running_networks)
                and bool(running_networks)
                and not file_interfaces
                and not running_interfaces
            )
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=verified,
            details={
                "host": params.host_name,
                "dropped_network": [binding, area] if kind == "network" else None,
                "dropped_interface_binding": (
                    [binding, area] if kind == "interface" else None
                ),
                "running_network_count": len(running_networks),
                "running_interface_binding_count": len(running_interfaces),
            },
        )

    def recover_fault(self, params: OSPFNeighborMissingParams) -> dict:
        """Restore the binding and wait for Full neighbors and OSPF-learned routes."""
        if (
            getattr(self.net_env, "backend", None) == "containerlab"
            and native_router_profile(self.net_env, params.host_name) != "sonic"
        ):
            saved = getattr(self, "_srl_binding", None)
            if not saved:
                return {"verified": False, "details": {"error": "no_saved_binding"}}
            path, binding = saved
            # Restore the exact authored subtree, including metrics and timers.
            self.runtime.lab_api.srl_configure(params.host_name, *self._srl_restore)

            def healthy():
                state = ospf_health(self, params.host_name)
                return all(
                    values <= state[key] for key, values in self._srl_health.items()
                )

            return {
                "verified": wait_until(healthy, 120, interval_s=3),
                "details": {
                    "host": params.host_name,
                    "restored_interface": binding["interface-name"],
                },
            }
        ops = native_fault_ops(self, params.host_name, "restore_config")
        if ops is not None:
            saved = getattr(self, "_saved_config", None)
            if not saved:
                return {"verified": False, "details": {"error": "no_saved_config"}}
            ops.restore_config(saved)

            def healthy():
                full = {
                    (n.router_id, n.address, n.interface)
                    for n in ops.ospf_neighbors()
                    if n.state.lower().startswith("full")
                }
                # Restoring RouterOS templates can allocate new internal IDs.
                return (
                    full == self._native_neighbors
                    and self._original_routes <= self._route_prefixes(params.host_name)
                )
        else:
            dropped = getattr(self, "_dropped_binding", None)
            if not dropped:
                return {"verified": False, "details": {"error": "no_saved_binding"}}
            kind, binding, area = dropped
            lines = (
                ("router ospf", f"network {binding} area {area}")
                if kind == "network"
                else (f"interface {binding}", f"ip ospf area {area}")
            )
            self.runtime.exec(params.host_name, frr_config_command(*lines))
            frr_save_config(self.runtime, params.host_name)

            def healthy():
                raw = self.runtime.exec(
                    params.host_name, "vtysh -c 'show ip ospf neighbor json'"
                )
                return (
                    bool(self._frr_neighbors)
                    and full_frr_neighbors(raw) == self._frr_neighbors
                    and self._original_routes <= self._route_prefixes(params.host_name)
                )

        ok = wait_until(healthy, 120, interval_s=3)
        return {
            "verified": ok,
            "details": {
                "host": params.host_name,
                "adjacencies_restored": ok,
                "original_route_count": len(self._original_routes),
                "routes_restored": ok,
            },
        }


# ==================================================================

_ROUTER_ID_LINE_RE = r"^[[:space:]]*(ospf )?router-id "


def _ospf_router_id(raw_json: str) -> str | None:
    try:
        return json.loads(raw_json).get("routerId")
    except (ValueError, AttributeError):
        return None


class OSPFDuplicateRouterIdParams(BaseModel):
    """Parameters for injecting an OSPF router ID that another router already uses."""

    host_name: str = Field(description="Target router host name.")


class OSPFDuplicateRouterId(ProblemBase):
    """The router takes the OSPF router ID of another router in its area.

    With a non-adjacent router, both originate a router-LSA under the same
    ID. They may re-flood it against each other for a few minutes. Different
    observers can retain different versions while the LSAs compete. Routes
    to the two routers' subnets can withdraw or change repeatedly while
    adjacencies stay Full. Which routes disappear depends on LSA timing. With a
    neighbor, the neighbor ignores hellos that carry its own ID and the
    adjacency never forms. Inject prefers the lowest non-adjacent router ID
    in the target's areas and otherwise takes the lowest neighbor ID, so the
    choice is reproducible. See Cisco, "Troubleshooting Duplicate Router IDs
    with OSPF":
    https://www.cisco.com/c/en/us/support/docs/ip/open-shortest-path-first-ospf/23862-duplicate-router-id-ospf.html
    SR Linux OSPF instance and interface configuration:
    https://documentation.nokia.com/srlinux/24-10/books/routing-protocols/ospf.html
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"
    root_cause_name = "ospf_duplicate_router_id"
    root_cause_resource_match = "any"
    CONFUSABLE_WITH = ("ospf_neighbor_missing",)
    description = "OSPF router ID duplicates the router ID of another router."
    effect_protocol = "ospf"
    TAGS = ["ospf"]
    supported_backends = ("kathara", "containerlab")
    Params = OSPFDuplicateRouterIdParams
    native_router_operations = frozenset(
        {
            "ospf_router_id",
            "ospf_router_lsa_ids",
            "ospf_neighbor_ids",
            "ospf_neighbors",
            "set_ospf_router_id",
            "ospf_routes",
            "connected_routes",
            "save_config",
            "restore_config",
        }
    )

    @classmethod
    def benchmark_inject_params(cls, ctx):
        from nika.problems.support.benchmark_targets import choice

        if cls._has_declared_stub(ctx.net_env, ctx.router0):
            return {"host_name": ctx.router0}
        targets = [r for r in ctx.routers if cls._has_declared_stub(ctx.net_env, r)]
        return {"host_name": choice(ctx.rng, targets, ctx.router0)}

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        from nika.problems.support.benchmark_targets import node_target_options

        return node_target_options(cls, ctx, base, node=base["host_name"])

    @staticmethod
    def _has_declared_stub(net_env, host: str) -> bool:
        from nika.net_env.native_routers import router_sketches

        plan = getattr(net_env, "plan", None)
        if plan is not None:
            return plan.igp == "ospf" and any(
                node.device_name == host
                and any(not interface.passive for interface in node.interfaces)
                for node in plan.nodes
            )
        design = getattr(net_env, "routing_design", None)
        if design is not None:
            router = design.routers.get(host)
            if router is None:
                return False
            others = {
                ipaddress.ip_interface(interface.address).network
                for name, peer in design.routers.items()
                if name != host
                for interface in peer.interfaces
            }
            return any(
                (prefix := ipaddress.ip_interface(interface.address).network)
                not in others
                and any(
                    prefix.subnet_of(ipaddress.ip_network(network))
                    for network, _ in router.ospf_networks
                )
                for interface in router.interfaces
            )
        sketches = router_sketches(net_env)
        connected = {
            router: {
                ipaddress.ip_interface(cidr).network
                for cidr in re.findall(r"ip addr add ([0-9./]+) dev", startup)
            }
            for router, (_, startup) in sketches.items()
        }
        own = connected.get(host, set())
        others = set().union(
            *(prefixes for r, prefixes in connected.items() if r != host)
        )
        networks, _ = _ospf_area_bindings(sketches.get(host, ("", ""))[0])
        return any(
            prefix.subnet_of(ipaddress.ip_network(network))
            for prefix in own - others
            for network, _ in networks
        )

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.problems.support.benchmark_targets import require_node_capability

        host = inject.get("host_name")
        require_node_capability(ctx, cls.root_cause_name, host, "ospf")
        if not cls._has_declared_stub(ctx.net_env, host):
            raise ValueError(
                f"{cls.root_cause_name} needs a router with an OSPF stub subnet"
            )
        try:
            cls._declared_twin(ctx.net_env, host)
        except RuntimeCapabilityError as exc:
            raise ValueError(str(exc)) from exc

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self.logger = system_logger

    def root_cause_resources(self, params: OSPFDuplicateRouterIdParams):
        return [
            node_resource(params.host_name),
            node_resource(self._declared_twin(self.net_env, params.host_name)),
        ]

    @staticmethod
    def _declared_twin(net_env, host):
        from nika.net_env.native_routers import router_sketches

        links = ospf_router_links(net_env)
        peers = {
            right if left == host else left
            for (left, _), (right, _) in links
            if host in {left, right}
        }
        plan = getattr(net_env, "plan", None)
        if plan is not None:
            ids = {node.device_name: node.router_id for node in plan.nodes}
            component = {host}
            pending = [host]
            graph = {}
            for (left, _), (right, _) in links:
                graph.setdefault(left, set()).add(right)
                graph.setdefault(right, set()).add(left)
            while pending:
                current = pending.pop()
                for peer in graph.get(current, set()) - component:
                    component.add(peer)
                    pending.append(peer)
            candidates = component - {host}
        else:
            sketches = router_sketches(net_env)
            ids = {}
            for name, (config, _) in sketches.items():
                match = re.search(r"(?:ospf )?router-id ([0-9.]+)", config)
                if match:
                    ids[name] = match[1]
            # Router LSAs stay within one connected component of an area.
            # Separate branches can reuse the same numeric area ID.
            bindings = _ospf_area_subnets(net_env, sketches)
            candidates = set()
            for area in {area for _, area in bindings.get(host, ())}:
                component, _ = _ospf_area_component(bindings, area, host)
                candidates.update(component)
            candidates = (candidates & ids.keys()) - {host}
        candidates = (candidates - peers) or (candidates & peers)
        if not candidates:
            raise RuntimeCapabilityError(
                f"No declared OSPF router shares an area with {host!r}"
            )
        return min(candidates, key=lambda name: ipaddress.ip_address(ids[name]))

    def oracle_playbook(self, params: OSPFDuplicateRouterIdParams) -> OraclePlaybook:
        from nika.net_env.native_routers import router_sketches

        host = params.host_name
        routers = sorted(self.net_env.routers or router_sketches(self.net_env))
        observations = {}

        def read_id(output, node):
            if (
                getattr(self.net_env, "backend", None) == "containerlab"
            ) and native_router_profile(self.net_env, node) is None:
                return srl_instance(output, "ospf").get("router-id")
            match = re.search(
                r"Router ID[: ]+(\d+\.\d+\.\d+\.\d+)|with ID (\d+\.\d+\.\d+\.\d+)|router-id=(\d+\.\d+\.\d+\.\d+)",
                output,
                re.I,
            )
            return next((g for g in match.groups() if g), None) if match else None

        steps = []
        for router in [host, *(r for r in routers if r != host)]:

            def remember(output, node=router):
                observations[node] = read_id(output, node)
                return observations[node] is not None

            steps.append(
                router_cli(
                    self.net_env,
                    router,
                    f"Read the live OSPF router ID on {router}.",
                    Check("the running OSPF process reports its router ID", remember),
                    frr=vtysh("show ip ospf"),
                    iosxr_command="show ospf",
                    routeros_command="/routing/ospf/instance/print terse where version=2 and !disabled",
                    srl_command="info from state network-instance default protocols ospf instance * router-id | as json",
                    attempts=12,
                    interval_sec=10,
                )
            )
        last = steps[-1]

        def duplicate(output):
            last.expect(output)
            own = observations.get(host)
            return bool(
                own and any(r != host and rid == own for r, rid in observations.items())
            )

        steps[-1] = replace(
            last,
            expect=Check(
                "distinct routers report the same live OSPF router ID, distinguishing an ID collision from timer or area disagreement",
                duplicate,
            ),
            evidence=True,
        )
        return OraclePlaybook(
            finding=f"{host} shares its running OSPF router ID with another router.",
            steps=steps,
        )

    def _router_id(self, host: str) -> str | None:
        ops = native_fault_ops(self, host, "ospf_router_id")
        if ops is not None:
            return ops.ospf_router_id()
        if getattr(self.net_env, "backend", None) == "containerlab":
            return self.runtime.lab_api.srl_protocol_instance(host, "ospf")["router-id"]
        return _ospf_router_id(
            self.runtime.exec(host, "vtysh -c 'show ip ospf json' 2>/dev/null")
        )

    def _set_router_id(self, host: str, router_id: str | None) -> None:
        """Apply ``router_id`` (``None``: derive it) to ospfd and frr.conf."""
        if (
            getattr(self.net_env, "backend", None) == "containerlab"
        ) and native_router_profile(self.net_env, host) is None:
            instance = self.runtime.lab_api.srl_protocol_instance(
                host, "ospf", state=False
            )
            self.runtime.lab_api.srl_configure(
                host,
                f"/network-instance default protocols ospf instance {instance['name']} router-id {router_id}",
            )
            return
        line = f"ospf router-id {router_id}" if router_id else "no ospf router-id"
        self.runtime.exec(host, frr_config_command("router ospf", line))
        # A new router ID takes effect only when the OSPF process restarts.
        self.runtime.exec(host, "vtysh -c 'clear ip ospf process' >/dev/null 2>&1")
        if router_id is None:
            edit = f"'{_OSPF_BLOCK_RANGE} {{/{_ROUTER_ID_LINE_RE}/d}}'"
        elif self._file_has_router_id:
            edit = f"'{_OSPF_BLOCK_RANGE} s/{_ROUTER_ID_LINE_RE}\\S+/ \\1router-id {router_id}/'"
        else:
            edit = f"'/^router ospf$/a\\ ospf router-id {router_id}'"
        self.runtime.exec(host, f"sed -i -E {edit} {FRR_CONF}")

    def inject_fault(self, params: OSPFDuplicateRouterIdParams):
        own = self._router_id(params.host_name)
        if not own:
            raise RuntimeCapabilityError(
                f"{type(self).__name__}: OSPF is not running on {params.host_name!r}."
            )
        self._twin_host = self._declared_twin(self.net_env, params.host_name)
        self.duplicate_router_id = self._router_id(self._twin_host)
        if not self.duplicate_router_id:
            raise RuntimeCapabilityError(
                f"OSPF router ID unavailable on {self._twin_host}"
            )
        self._healthy_router_id = own
        self._healthy_routing = {
            host: ospf_health(self, host)
            for host in (params.host_name, self._twin_host)
            if host is not None
        }
        ops = native_fault_ops(self, params.host_name, "set_ospf_router_id")
        if ops is not None:
            self._saved_config = ops.save_config()
            self._orig_router_id = own
            ops.set_ospf_router_id(self.duplicate_router_id)
            return
        if getattr(self.net_env, "backend", None) == "containerlab":
            self._orig_router_id = own
            self._set_router_id(params.host_name, self.duplicate_router_id)
            return
        config = self.runtime.exec(params.host_name, f"cat {FRR_CONF}")
        self._file_has_router_id = bool(
            re.search(r"^\s*(ospf )?router-id ", _ospf_block(config), re.M)
        )
        self._orig_router_id = own if self._file_has_router_id else None
        self._set_router_id(params.host_name, self.duplicate_router_id)
        self.logger.info(
            f"Injected OSPF router ID {self.duplicate_router_id} on "
            f"{params.host_name} (was {own})."
        )

    def verify_fault(self, params: OSPFDuplicateRouterIdParams) -> dict:
        expected = getattr(self, "duplicate_router_id", None)
        running = self._router_id(params.host_name)
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=expected is not None and running == expected,
            details={
                "host": params.host_name,
                "running_router_id": running,
                "duplicate_router_id": expected,
            },
        )

    def recover_fault(self, params: OSPFDuplicateRouterIdParams) -> dict:
        baseline = getattr(self, "_healthy_routing", None)
        if not baseline:
            return {"verified": False, "details": {"error": "no_healthy_baseline"}}
        ops = native_fault_ops(self, params.host_name, "restore_config")
        if ops is not None:
            saved = getattr(self, "_saved_config", None)
            if saved:
                ops.set_ospf_router_id(self._orig_router_id)
                ops.restore_config(saved)
        else:
            self._set_router_id(
                params.host_name, getattr(self, "_orig_router_id", None)
            )
        # The twin that originally owned this ID can keep a stale LSA until
        # its OSPF process restarts, so stub prefixes never return.
        twin = getattr(self, "_twin_host", None)
        if twin:
            twin_ops = (
                native_fault_ops(self, twin, "frr_shell")
                if profile_routes_with_frr(native_router_profile(self.net_env, twin))
                else None
            )
            command = "vtysh -c 'clear ip ospf process' >/dev/null 2>&1"
            if twin_ops is not None:
                twin_ops.frr_shell(command)
            elif (
                getattr(self.net_env, "backend", None) != "containerlab"
                and native_router_profile(self.net_env, twin) is None
            ):
                self.runtime.exec(twin, command)

        def healthy():
            if self._router_id(params.host_name) != self._healthy_router_id:
                return False
            for host, before in baseline.items():
                current = ospf_health(self, host)
                if any(not values <= current[key] for key, values in before.items()):
                    return False
            return True

        restored = wait_until(healthy, 240, interval_s=3)
        running = self._router_id(params.host_name)
        return {
            "verified": restored and running == self._healthy_router_id,
            "details": {"host": params.host_name, "running_router_id": running},
        }


# ==================================================================
# Problem: OSPF network type mismatch
# ==================================================================


_FRR_NETWORK_TYPE = {
    "BROADCAST": "broadcast",
    "POINTOPOINT": "point-to-point",
    "NBMA": "non-broadcast",
    "POINTOMULTIPOINT": "point-to-multipoint",
}


def normalize_ospf_network_type(raw: str) -> str:
    """Map a platform token to ``broadcast``, ``point-to-point``, or ``non-broadcast``."""
    token = raw.lower().replace("_", "-").replace(" ", "")
    if token in {"point-to-point", "pointtopoint", "ptp", "p2p"}:
        return "point-to-point"
    if token in {"non-broadcast", "nonbroadcast", "nbma"}:
        return "non-broadcast"
    if token == "broadcast":
        return "broadcast"
    return _FRR_NETWORK_TYPE.get(raw.upper(), raw.lower())


def mismatch_ospf_network_type(current: str) -> str:
    """The other of broadcast-style and point-to-point."""
    if normalize_ospf_network_type(current) == "point-to-point":
        return "broadcast"
    return "point-to-point"


def ospf_router_links(net_env) -> list[tuple[tuple[str, str], tuple[str, str]]]:
    """Two-endpoint router-router links ``((a, ia), (b, ib))`` from the topology."""
    routers = set(net_env.routers or [])
    plan = getattr(net_env, "plan", None)
    active = None
    if plan is not None:
        from nika.net_env.isp.igp.plan import active_igp_links
        from nika.net_env.isp.igp.ifaces import srl_e1_name

        if plan.igp != "ospf":
            return []
        router_iface = getattr(net_env, "router_iface", srl_e1_name)
        active = {
            frozenset(
                (
                    (
                        link.endpoint_a,
                        router_iface(link.iface_a)
                        if net_env.backend == "containerlab"
                        else link.iface_a,
                    ),
                    (
                        link.endpoint_b,
                        router_iface(link.iface_b)
                        if net_env.backend == "containerlab"
                        else link.iface_b,
                    ),
                )
            )
            for link in active_igp_links(plan)
        }
    links = []
    for _key, tps in iter_link_termination_points(net_env):
        ends = [
            (node, intf) for node, intf in map(parse_endpoint, tps) if node and intf
        ]
        router_ends = [(node, intf) for node, intf in ends if node in routers]
        if len(ends) != 2 or len(router_ends) != 2:
            continue
        (left, left_intf), (right, right_intf) = router_ends
        if left == right:
            continue
        if active is not None and frozenset(router_ends) not in active:
            continue
        links.append(((left, left_intf), (right, right_intf)))
    return links


def ospf_cut_edge_interfaces(net_env) -> list[tuple[str, str]]:
    """Interfaces of router links whose far router has only one router neighbor."""
    links = ospf_router_links(net_env)
    degree: dict[str, int] = {}
    for (left, _), (right, _) in links:
        degree[left] = degree.get(left, 0) + 1
        degree[right] = degree.get(right, 0) + 1
    targets = {
        endpoint
        for pair in links
        for endpoint, peer in (pair, pair[::-1])
        if degree.get(peer[0], 0) == 1 or degree.get(endpoint[0], 0) == 1
    }
    return sorted(targets)


def ospf_link_peer(net_env, host: str, intf: str) -> tuple[str, str] | None:
    """The router on the other end of ``host:intf``, if the link is router-router."""
    for (left, left_intf), (right, right_intf) in ospf_router_links(net_env):
        if (left, left_intf) == (host, intf):
            return right, right_intf
        if (right, right_intf) == (host, intf):
            return left, left_intf
    return None


def _ospf_endpoint_resources(net_env, host: str, intf: str):
    local = interface_on(net_env, host, intf)
    peer = ospf_link_peer(net_env, local.node, local.name)
    if peer is None:
        raise UnresolvedRootCauseError(f"No OSPF peer for {local.node}:{local.name}")
    return [local, interface_on(net_env, *peer)]


def ospf_stub_router(net_env, host: str, intf: str) -> str | None:
    """The degree-1 router of the cut-edge that contains ``host:intf``."""
    peer = ospf_link_peer(net_env, host, intf)
    if peer is None:
        return None
    degree: dict[str, int] = {}
    for (left, _), (right, _) in ospf_router_links(net_env):
        degree[left] = degree.get(left, 0) + 1
        degree[right] = degree.get(right, 0) + 1
    if degree.get(host, 0) == 1:
        return host
    if degree.get(peer[0], 0) == 1:
        return peer[0]
    return None


def ospf_host_cut_edges(net_env) -> list[tuple[str, str]]:
    """OSPF cut edges whose leaf router serves hosts or services."""
    return [
        (host, intf)
        for host, intf in ospf_cut_edge_interfaces(net_env)
        if hosts_behind_router(net_env, ospf_stub_router(net_env, host, intf))
    ]


class OSPFNetworkTypeMismatchParams(BaseModel):
    """Parameters for injecting an OSPF network-type disagreement."""

    host_name: str = Field(description="Target router host name.")
    intf_name: str = Field(description="OSPF interface toward the neighbor.")


class OSPFNetworkTypeMismatch(ProblemBase):
    """One OSPF interface uses a different network type than its neighbor.

    Broadcast (or NBMA) and point-to-point hellos can still bring the
    adjacency to Full when hello and dead timers match, but one router-LSA
    describes a transit network and the other a point-to-point link. SPF's
    two-way check then rejects the link, so routes across it disappear.
    See Cisco, "Troubleshoot Open Shortest Path First Route Database Issues":
    https://www.cisco.com/c/en/us/support/docs/ip/open-shortest-path-first-ospf/7112-26.html
    SR Linux 24.10 is excluded: changing interface-type drops the adjacency,
    so the required Full-but-unrouted symptom is absent. Nokia configuration:
    https://documentation.nokia.com/srlinux/24-10/books/routing-protocols/ospf.html
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"
    root_cause_name = "ospf_network_type_mismatch"
    root_cause_owner = "interface"
    root_cause_resource_match = "any"

    CONFUSABLE_WITH = ("ospf_hello_interval_mismatch",)
    description = "OSPF interface network type does not match the neighbor."
    effect_protocol = "ospf"
    TAGS = ["ospf"]
    supported_backends = None
    native_router_operations = frozenset(
        {
            "ospf_network_type",
            "set_ospf_network_type",
            "ospf_interface_neighbor_full",
            "ospf_neighbors",
            "ospf_routes",
        }
    )
    Params = OSPFNetworkTypeMismatchParams

    @classmethod
    def runs_on_device_profile(cls, device_profile: str) -> bool:
        # XRd drops the adjacency when network type disagrees, so the
        # Full-but-unrouted symptom does not appear.
        if device_profile == "iosxr":
            return False
        return super().runs_on_device_profile(device_profile)

    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        targets = ospf_cut_edge_interfaces(ctx.net_env)
        host, intf = ctx.rng.choice(targets or [(ctx.router0, "eth0")])
        return {"host_name": host, "intf_name": intf}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        host = inject.get("host_name")
        intf = inject.get("intf_name")
        if (host, intf) not in set(ospf_cut_edge_interfaces(ctx.net_env)):
            raise ValueError(
                f"{cls.root_cause_name} needs a cut-edge OSPF interface, "
                f"not {host!r} {intf!r}"
            )

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self.logger = system_logger

    def root_cause_resources(self, params: OSPFNetworkTypeMismatchParams):
        return _ospf_endpoint_resources(
            self.net_env, params.host_name, params.intf_name
        )

    def oracle_playbook(self, params: OSPFNetworkTypeMismatchParams) -> OraclePlaybook:
        host, intf = params.host_name, params.intf_name
        peer = ospf_link_peer(self.net_env, host, intf)
        if peer is None:
            raise RuntimeCapabilityError(f"No OSPF peer for {host}:{intf}")

        def read(output):
            network_type, timers = _ospf_type(output), _ospf_timers(output)
            return (network_type, timers) if network_type and timers else None

        return OraclePlaybook(
            finding=f"{host}:{intf} and its peer use different OSPF network types with matching timers.",
            steps=_ospf_pair(
                _ospf_interface_step(self.net_env, host, intf),
                _ospf_interface_step(self.net_env, *peer),
                read,
                lambda a, b: a[0] != b[0] and a[1] == b[1],
                "OSPF network types differ across the link while hello/dead timers match, distinguishing network type disagreement from timer mismatch",
            ),
        )

    def _frr_network_type(self, host: str, intf: str) -> str | None:
        raw = self.runtime.exec(
            host, "vtysh -c 'show ip ospf interface json' 2>/dev/null"
        )
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return None
        entry = (data.get("interfaces") or {}).get(intf) or {}
        token = entry.get("networkType")
        return normalize_ospf_network_type(str(token)) if token else None

    def _set_frr_network_type(self, host: str, intf: str, network_type: str) -> None:
        self.runtime.exec(
            host,
            frr_config_command(f"interface {intf}", f"ip ospf network {network_type}"),
        )
        frr_save_config(self.runtime, host)

    def inject_fault(self, params: OSPFNetworkTypeMismatchParams):
        host, intf = params.host_name, params.intf_name
        peer = ospf_link_peer(self.net_env, host, intf)
        if peer is None:
            raise RuntimeCapabilityError(f"No OSPF router peer for {host!r} {intf!r}")
        self._healthy_routing = {
            node: ospf_health(self, node) for node in (host, peer[0])
        }
        ops = native_fault_ops(self, host, "set_ospf_network_type")
        if ops is not None:
            current = normalize_ospf_network_type(ops.ospf_network_type(intf))
            injected = mismatch_ospf_network_type(current)
            self._orig_network_type = current
            self.injected_network_type = injected
            ops.set_ospf_network_type(intf, injected)
        else:
            current = self._frr_network_type(host, intf)
            if not current:
                raise RuntimeCapabilityError(
                    f"{type(self).__name__}: OSPF is not enabled on {host!r} {intf!r}."
                )
            injected = mismatch_ospf_network_type(current)
            self._orig_network_type = current
            self.injected_network_type = injected
            self._set_frr_network_type(host, intf, injected)
        self.logger.info(
            f"Set OSPF network type {injected} on {host} {intf} (was {current})."
        )

    def verify_fault(self, params: OSPFNetworkTypeMismatchParams) -> dict:
        host, intf = params.host_name, params.intf_name
        expected = getattr(self, "injected_network_type", None)
        ops = native_fault_ops(self, host, "ospf_network_type")
        running = (
            normalize_ospf_network_type(ops.ospf_network_type(intf))
            if ops is not None
            else self._frr_network_type(host, intf)
        )
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=expected is not None and running == expected,
            details={
                "host": host,
                "intf": intf,
                "running_network_type": running,
                "injected_network_type": expected,
            },
        )

    def recover_fault(self, params: OSPFNetworkTypeMismatchParams) -> dict:
        host, intf = params.host_name, params.intf_name
        orig = getattr(self, "_orig_network_type", None)
        baseline = getattr(self, "_healthy_routing", None)
        if not orig or not baseline:
            return {"verified": False, "details": {"error": "no_healthy_baseline"}}
        ops = native_fault_ops(self, host, "set_ospf_network_type")
        if ops is not None:
            ops.set_ospf_network_type(intf, orig)
        else:
            self._set_frr_network_type(host, intf, orig)

        def healthy():
            for node, before in baseline.items():
                current = ospf_health(self, node)
                if any(not values <= current[key] for key, values in before.items()):
                    return False
            return True

        restored = wait_until(healthy, 120, interval_s=3)
        running = (
            normalize_ospf_network_type(ops.ospf_network_type(intf))
            if ops is not None
            else self._frr_network_type(host, intf)
        )
        return {
            "verified": restored and running == orig,
            "details": {
                "host": host,
                "intf": intf,
                "running_network_type": running,
            },
        }


def _ospf_link_full(problem, host: str, intf: str) -> bool:
    ops = native_fault_ops(problem, host, "ospf_interface_neighbor_full")
    if ops is not None:
        return ops.ospf_interface_neighbor_full(intf)
    if getattr(problem.net_env, "backend", None) == "containerlab":
        return any(
            n["iface"] == intf and n["state"].lower().startswith("full")
            for n in problem.runtime.lab_api.srl_ospf_neighbors(host)
        )
    raw = problem.runtime.exec(host, "vtysh -c 'show ip ospf neighbor json'")
    neighbors = json.loads(raw).get("neighbors", {})
    return any(
        row.get("ifaceName", "").split(":")[0] == intf
        and row.get("nbrState", "").lower().startswith("full")
        for rows in neighbors.values()
        for row in (rows if isinstance(rows, list) else [rows])
        if isinstance(row, dict)
    )


def _ospf_learned_routes(problem, host: str) -> set[str]:
    ops = native_fault_ops(problem, host, "ospf_routes")
    if ops is not None:
        return ops.ospf_routes()
    if getattr(problem.net_env, "backend", None) == "containerlab":
        return problem.runtime.lab_api.srl_routes(host, "ospf")
    raw = problem.runtime.exec(host, "vtysh -c 'show ip route ospf json'")
    return {
        prefix
        for prefix, routes in json.loads(raw).items()
        if any(row.get("selected") for row in routes)
    }


def ospf_link_health(problem, params) -> dict:
    """Read adjacency, link state, and routes at both ends of the selected link."""
    host, intf = params.host_name, params.intf_name
    peer = ospf_link_peer(problem.net_env, host, intf)
    if peer is None:
        raise RuntimeCapabilityError(f"No OSPF router peer for {host!r} {intf!r}")
    return {
        node: {
            "full": _ospf_link_full(problem, node, interface),
            "interface_up": problem.runtime.get_interface_operstate(node, interface)
            == "up",
            "routes": sorted(_ospf_learned_routes(problem, node)),
        }
        for node, interface in ((host, intf), peer)
    }


class OSPFHelloIntervalMismatchParams(BaseModel):
    """Parameters for an OSPF interface timer disagreement."""

    host_name: str = Field(description="Target router host name.")
    intf_name: str = Field(description="OSPF interface toward the neighbor.")


class OSPFHelloIntervalMismatch(ProblemBase):
    """One interface advertises hello and dead intervals its neighbor rejects.

    RFC 2328 section 10.5 requires both HelloInterval and RouterDeadInterval
    to match before a received Hello can refresh the neighbor. Changing one
    side therefore expires the adjacency while the interface stays up.
    https://www.rfc-editor.org/rfc/rfc2328#section-10.5
    SR Linux OSPF instance and interface configuration:
    https://documentation.nokia.com/srlinux/24-10/books/routing-protocols/ospf.html
    SR Linux interface timer leaves:
    https://documentation.nokia.com/srlinux/24-10/books/data-model-reference/srl_nokia-network-instance_0.html#d4839
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    root_cause_name = "ospf_hello_interval_mismatch"
    root_cause_owner = "interface"
    root_cause_resource_match = "any"
    CONFUSABLE_WITH = ("ospf_acl_block", "ospf_network_type_mismatch")
    description = "OSPF interface hello and dead intervals differ from the neighbor."
    symptom_probe = "custom"
    symptom_class = "control_plane"
    effect_protocol = "ospf"
    TAGS = ["ospf"]
    supported_backends = ("kathara", "containerlab")
    native_router_operations = frozenset(
        {
            "ospf_interface_timers",
            "set_ospf_interface_timers",
            "ospf_interface_neighbor_full",
            "ospf_routes",
        }
    )
    Params = OSPFHelloIntervalMismatchParams
    BENCHMARK_TARGETS = "canonical"

    @staticmethod
    def _targets(net_env):
        return ospf_host_cut_edges(net_env)

    @classmethod
    def benchmark_inject_params(cls, ctx):
        targets = cls._targets(ctx.net_env)
        if not targets:
            raise NoValidTargetError(
                f"{cls.root_cause_name} needs an OSPF cut edge serving hosts"
            )
        host, intf = ctx.rng.choice(targets)
        return {"host_name": host, "intf_name": intf}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.problems.support.benchmark_targets import require_node_capability

        host, intf = inject.get("host_name"), inject.get("intf_name")
        require_node_capability(ctx, cls.root_cause_name, host, "ospf")
        if (host, intf) not in cls._targets(ctx.net_env):
            raise ValueError(
                f"{cls.root_cause_name} needs an OSPF cut edge serving hosts"
            )

    def root_cause_resources(self, params: OSPFHelloIntervalMismatchParams):
        return _ospf_endpoint_resources(
            self.net_env, params.host_name, params.intf_name
        )

    def oracle_playbook(
        self, params: OSPFHelloIntervalMismatchParams
    ) -> OraclePlaybook:
        host, intf = params.host_name, params.intf_name
        peer = ospf_link_peer(self.net_env, host, intf)
        if peer is None:
            raise RuntimeCapabilityError(f"No OSPF peer for {host}:{intf}")
        return OraclePlaybook(
            finding=f"{host}:{intf} advertises OSPF hello/dead timers that differ from its peer.",
            steps=_ospf_pair(
                _ospf_interface_step(self.net_env, host, intf),
                _ospf_interface_step(self.net_env, *peer),
                _ospf_timers,
                lambda a, b: a[0] != b[0] and a[1] != b[1],
                "both endpoints run OSPF but their hello and dead intervals disagree, distinguishing timer mismatch from a missing OSPF binding",
            ),
        )

    def _timers(self, host: str, intf: str) -> tuple[int, int]:
        ops = native_fault_ops(self, host, "ospf_interface_timers")
        if ops is not None:
            return ops.ospf_interface_timers(intf)
        if getattr(self.net_env, "backend", None) == "containerlab":
            timers = _srl_ospf_interface(self, host, intf)[1]
            return timers["hello-interval"], timers["dead-interval"]
        output = self.runtime.exec(host, f"vtysh -c 'show ip ospf interface {intf}'")
        match = re.search(
            r"Timer intervals configured, Hello (\d+)s?, Dead (\d+)s?", output
        )
        if not match:
            raise RuntimeCapabilityError(f"No OSPF timers on {host!r} {intf!r}")
        return int(match[1]), int(match[2])

    def _set_timers(self, host: str, intf: str, timers: tuple[int, int]) -> None:
        hello, dead = timers
        ops = native_fault_ops(self, host, "set_ospf_interface_timers")
        if ops is not None:
            ops.set_ospf_interface_timers(intf, hello, dead)
        elif (
            getattr(self.net_env, "backend", None) == "containerlab"
        ) and native_router_profile(self.net_env, host) is None:
            path, _ = _srl_ospf_interface(self, host, intf)
            self.runtime.lab_api.srl_configure(
                host,
                f"{path} hello-interval {hello}",
                f"{path} dead-interval {dead}",
            )
            return
        else:
            self.runtime.exec(
                host,
                frr_config_command(
                    f"interface {intf}",
                    f"ip ospf hello-interval {hello}",
                    f"ip ospf dead-interval {dead}",
                ),
            )
            frr_save_config(self.runtime, host)

    def link_health(self, params: OSPFHelloIntervalMismatchParams) -> dict:
        return ospf_link_health(self, params)

    def inject_fault(self, params: OSPFHelloIntervalMismatchParams):
        host, intf = params.host_name, params.intf_name
        if (host, intf) not in self._targets(self.net_env):
            raise RuntimeCapabilityError(
                "OSPF timer mismatch needs a cut edge serving hosts"
            )
        peer = ospf_link_peer(self.net_env, host, intf)
        original = self._timers(host, intf)
        if original != self._timers(*peer):
            raise RuntimeCapabilityError("OSPF interface timers already disagree")
        self._healthy_link = self.link_health(params)
        if not all(
            row["full"] and row["interface_up"] for row in self._healthy_link.values()
        ):
            raise RuntimeCapabilityError(
                "OSPF timer mismatch needs a healthy Full adjacency"
            )
        if not any(row["routes"] for row in self._healthy_link.values()):
            raise RuntimeCapabilityError("OSPF link has no learned routes")
        self._original_timers = original
        self.injected_timers = next(
            timers
            for timers in ((5, 20), (10, 40), (15, 60))
            if timers[0] != original[0] and timers[1] != original[1]
        )
        self._set_timers(host, intf, self.injected_timers)

    def verify_fault(self, params: OSPFHelloIntervalMismatchParams) -> dict:
        running = self._timers(params.host_name, params.intf_name)
        peer = ospf_link_peer(self.net_env, params.host_name, params.intf_name)
        neighbor = self._timers(*peer) if peer else None
        expected = getattr(self, "injected_timers", None)
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=expected is not None
            and running == expected
            and running != neighbor,
            details={
                "host": params.host_name,
                "intf": params.intf_name,
                "running_timers": running,
                "neighbor_timers": neighbor,
            },
        )

    def recover_fault(self, params: OSPFHelloIntervalMismatchParams) -> dict:
        original = getattr(self, "_original_timers", None)
        baseline = getattr(self, "_healthy_link", None)
        if original is None or not baseline:
            return {"verified": False, "details": {"error": "no_healthy_baseline"}}
        self._set_timers(params.host_name, params.intf_name, original)
        health = {}

        def healthy():
            health.update(self.link_health(params))
            return all(
                row["full"]
                and row["interface_up"]
                and set(baseline[node]["routes"]) <= set(row["routes"])
                for node, row in health.items()
            )

        restored = wait_until(healthy, 120, interval_s=3)
        running = self._timers(params.host_name, params.intf_name)
        return {
            "verified": restored and running == original,
            "details": {"running_timers": running, "link": health},
        }


# ==================================================================
# OSPF non-backbone areas
# ==================================================================


def _ospf_area_subnets(net_env, sketches):
    bindings = {}
    design = getattr(net_env, "routing_design", None)
    for host, (config, startup) in sketches.items():
        router = design.routers.get(host) if design is not None else None
        addresses = (
            [interface.address for interface in router.interfaces]
            if router is not None
            else re.findall(r"ip addr add ([0-9./]+) dev", startup)
        )
        networks = ospf_networks(config)
        interface_areas = dict(_ospf_interface_areas(config))
        if router is not None:
            networks += [
                (
                    str(ipaddress.ip_interface(interface.address).network),
                    interface_areas[interface.name],
                )
                for interface in router.interfaces
                if interface.name in interface_areas
            ]
        bindings[host] = {
            (
                str(ipaddress.IPv4Interface(address).network),
                str(ipaddress.IPv4Address(int(area) if area.isdigit() else area)),
            )
            for address in addresses
            for network, area in networks
            if ipaddress.IPv4Interface(address).ip in ipaddress.IPv4Network(network)
        }
    return bindings


def _ospf_area_component(bindings, area, host):
    component = {host}
    while True:
        prefixes = {p for r in component for p, a in bindings[r] if a == area}
        expanded = {
            r
            for r, rows in bindings.items()
            if any(a == area and p in prefixes for p, a in rows)
        }
        if expanded == component:
            return component, prefixes
        component = expanded


def ospf_area_branches(net_env) -> dict[tuple[str, str], dict]:
    """Non-backbone components with exactly one ABR and an exact prefix cover."""
    from nika.net_env.native_routers import router_sketches

    bindings = _ospf_area_subnets(net_env, router_sketches(net_env))
    areas = {area for rows in bindings.values() for _, area in rows} - {"0.0.0.0"}
    result = {}
    for area in sorted(areas):
        remaining = {
            host for host, rows in bindings.items() if any(a == area for _, a in rows)
        }
        while remaining:
            component, prefixes = _ospf_area_component(bindings, area, min(remaining))
            remaining -= component
            abrs = [
                host
                for host in component
                if any(a == "0.0.0.0" for _, a in bindings[host])
            ]
            observers = sorted(set(bindings) - component)
            if len(abrs) != 1 or not observers:
                continue
            host = abrs[0]
            result[host, area] = {
                "area": area,
                "members": sorted(component),
                "observers": observers,
                "prefixes": sorted(prefixes),
                "ranges": [
                    str(p)
                    for p in ipaddress.collapse_addresses(
                        ipaddress.IPv4Network(p) for p in prefixes
                    )
                ],
                "interfaces": {
                    r: sorted(
                        {
                            intf
                            for left, right in ospf_router_links(net_env)
                            for node, intf in (left, right)
                            if node == r
                        }
                    )
                    for r in bindings
                },
                "backbone_observer": next(
                    (
                        r
                        for r in observers
                        if all(a == "0.0.0.0" for _, a in bindings[r])
                    ),
                    None,
                ),
            }
    return result


def _ospf_area_modes(output: str, profile: str | None) -> dict[str, str]:
    """Read area types from FRR/XR OSPF configuration or RouterOS area rows."""
    from nika.net_env.utils.routeros.parse import routeros_terse_rows

    if profile == "routeros":
        return {
            row["area-id"]: row.get("type", "default").replace("default", "normal")
            for row in routeros_terse_rows(output)
            if "area-id" in row
        }
    modes = {}
    if profile == "iosxr":
        current = None
        for line in output.splitlines():
            if match := re.fullmatch(r" area (\S+)", line):
                token = match[1]
                current = str(
                    ipaddress.IPv4Address(int(token) if token.isdigit() else token)
                )
                modes[current] = "normal"
            elif current and (match := re.match(r"^  (stub|nssa)\b", line)):
                modes[current] = match[1]
        return modes
    for _, area in ospf_networks(output) + _ospf_interface_areas(output):
        modes[str(ipaddress.IPv4Address(int(area) if area.isdigit() else area))] = (
            "normal"
        )
    for area, mode in re.findall(
        r"^ area (\S+) (stub|nssa)\b", _ospf_block(output), re.M
    ):
        modes[str(ipaddress.IPv4Address(int(area) if area.isdigit() else area))] = mode
    return modes


class OspfStubAreaMismatchParams(BaseModel):
    host_name: str = Field(description="Target router host name.")
    intf_name: str = Field(description="OSPF interface in area 1 toward the neighbor.")


class OspfStubAreaMismatch(ProblemBase):
    """One router declares area 1 stub while its peer keeps a normal area.

    Standards: RFC 2328 sections 10.5 and A.2 require Hello E-bit agreement:
    https://www.rfc-editor.org/rfc/rfc2328#section-10.5
    https://www.rfc-editor.org/rfc/rfc2328#appendix-A.2
    RFC 1583 section 4.5 describes area-wide ExternalRoutingCapability:
    https://freesoft.org/CIE/RFC/1583/24.htm
    Vendor troubleshooting document: Cisco Community, "OSPF routers do not
    form neighbor relationship due to a mismatch in hello parameters", lists
    the stub-area flag among the parameters that prevent adjacency formation:
    https://community.cisco.com/t5/networking-knowledge-base/ospf-routers-do-not-form-neighbor-relationship-due-to-a-mismatch/ta-p/3131411
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    root_cause_name = "ospf_stub_area_mismatch"
    CONFUSABLE_WITH = ("ospf_area_misconfiguration",)
    description = "OSPF neighbors disagree on whether their area is stub."
    symptom_probe = "custom"
    symptom_class = "control_plane"
    effect_protocol = "ospf"
    TAGS = ["ospf"]
    COMPATIBLE_COLUMNS = frozenset({"campus_lan"})
    supported_backends = ("kathara",)
    native_router_operations = frozenset(
        {
            "ospf_interface_area_type",
            "set_ospf_interface_area_type",
            "ospf_interface_neighbor_full",
            "ospf_routes",
        }
    )
    Params = OspfStubAreaMismatchParams
    BENCHMARK_TARGETS = "canonical"

    @staticmethod
    def _targets(net_env):
        branches = [
            set(branch["members"])
            for (_, area), branch in ospf_area_branches(net_env).items()
            if area == "0.0.0.1"
        ]
        return [
            (host, intf)
            for host, intf in ospf_host_cut_edges(net_env)
            if any(
                {host, ospf_link_peer(net_env, host, intf)[0]} <= members
                for members in branches
            )
        ]

    @classmethod
    def benchmark_inject_params(cls, ctx):
        targets = cls._targets(ctx.net_env)
        if not targets:
            raise NoValidTargetError("No area-1 OSPF cut edge serving hosts")
        native = [
            target
            for target in targets
            if native_router_profile(ctx.net_env, target[0]) is not None
        ]
        host, intf = ctx.rng.choice(native or targets)
        return {"host_name": host, "intf_name": intf}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.problems.support.benchmark_targets import require_node_capability

        host, intf = inject.get("host_name"), inject.get("intf_name")
        require_node_capability(ctx, cls.root_cause_name, host, "ospf")
        if (host, intf) not in cls._targets(ctx.net_env):
            raise ValueError(
                "OSPF stub mismatch needs an area-1 cut edge serving hosts"
            )

    def root_cause_resources(self, params: OspfStubAreaMismatchParams):
        return [node_resource(params.host_name)]

    def _area_type(self, host, intf):
        ops = native_fault_ops(self, host, "ospf_interface_area_type")
        if ops is not None:
            return ops.ospf_interface_area_type(intf)
        raw = self.runtime.exec(host, vtysh(f"show ip ospf interface {intf}"))
        match = re.search(r"\bArea (\d+\.\d+\.\d+\.\d+)(?: \[(Stub|NSSA)\])?", raw)
        if not match:
            raise RuntimeCapabilityError(f"No OSPF area on {host}:{intf}")
        return match[1], (match[2] or "normal").lower()

    def _set_area_type(self, host, intf, mode):
        ops = native_fault_ops(self, host, "set_ospf_interface_area_type")
        if ops is not None:
            ops.set_ospf_interface_area_type(intf, mode)
        else:
            self.runtime.exec(
                host,
                frr_config_command(
                    "router ospf", "area 1 stub" if mode == "stub" else "no area 1 stub"
                ),
            )
            frr_save_config(self.runtime, host)

    def link_health(self, params: OspfStubAreaMismatchParams) -> dict:
        return ospf_link_health(self, params)

    def inject_fault(self, params: OspfStubAreaMismatchParams):
        host, intf = params.host_name, params.intf_name
        if (host, intf) not in self._targets(self.net_env):
            raise RuntimeCapabilityError(
                "OSPF stub mismatch needs an area-1 cut edge serving hosts"
            )
        peer = ospf_link_peer(self.net_env, host, intf)
        if self._area_type(host, intf) != ("0.0.0.1", "normal") or self._area_type(
            *peer
        ) != ("0.0.0.1", "normal"):
            raise RuntimeCapabilityError(
                "OSPF stub mismatch needs matching normal area 1"
            )
        baseline = self.link_health(params)
        if not all(
            row["full"] and row["interface_up"] and row["routes"]
            for row in baseline.values()
        ):
            raise RuntimeCapabilityError(
                "OSPF stub mismatch needs Full neighbors and learned routes"
            )
        self._healthy_link = baseline
        self._set_area_type(host, intf, "stub")

    def verify_fault(self, params: OspfStubAreaMismatchParams) -> dict:
        host, intf = params.host_name, params.intf_name
        local = self._area_type(host, intf)
        peer = ospf_link_peer(self.net_env, host, intf)
        remote = self._area_type(*peer) if peer else None
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=local == ("0.0.0.1", "stub") and remote == ("0.0.0.1", "normal"),
            details={
                "host": host,
                "intf": intf,
                "local_area": local,
                "peer_area": remote,
            },
        )

    def recover_fault(self, params: OspfStubAreaMismatchParams) -> dict:
        baseline = getattr(self, "_healthy_link", None)
        if not baseline:
            return {"verified": False, "details": {"error": "no_healthy_baseline"}}
        self._set_area_type(params.host_name, params.intf_name, "normal")
        health = {}

        def healthy():
            health.update(self.link_health(params))
            return all(
                row["full"]
                and row["interface_up"]
                and set(baseline[node]["routes"]) <= set(row["routes"])
                for node, row in health.items()
            )

        restored = wait_until(healthy, 120, interval_s=3)
        return {
            "verified": restored
            and self._area_type(params.host_name, params.intf_name)
            == ("0.0.0.1", "normal"),
            "details": {"link": health},
        }

    def oracle_playbook(self, params: OspfStubAreaMismatchParams) -> OraclePlaybook:
        host, intf = params.host_name, params.intf_name
        peer = ospf_link_peer(self.net_env, host, intf)
        if peer is None:
            raise RuntimeCapabilityError(f"No OSPF peer for {host}:{intf}")

        def area_step(node):
            return router_cli(
                self.net_env,
                node,
                f"Read the configured OSPF area types on {node}.",
                frr=vtysh("show running-config"),
                iosxr_command="show running-config router ospf",
                routeros_command="/routing/ospf/area/print terse",
            )

        def read_interface(output):
            area = re.search(r"\bArea (\S+)|\barea=(\S+)", output)
            timers, network = _ospf_timers(output), _ospf_type(output)
            if not area or not timers or not network:
                return None
            token = next(g for g in area.groups() if g).rstrip(",")
            if re.fullmatch(r"\d+|\d+(?:\.\d+){3}", token):
                token = str(
                    ipaddress.IPv4Address(int(token) if token.isdigit() else token)
                )
            return token, timers, network

        return OraclePlaybook(
            finding=f"{host} declares area 1 stub while {peer[0]} keeps it normal, rejecting Hellos with a different E-bit.",
            steps=_ospf_pair(
                _ospf_interface_step(self.net_env, host, intf),
                _ospf_interface_step(self.net_env, *peer),
                read_interface,
                lambda a, b: a == b,
                "both interfaces run OSPF with matching area, hello/dead timers, and network type",
            )
            + _ospf_pair(
                area_step(host),
                area_step(peer[0]),
                lambda o: _ospf_area_modes(
                    o, native_router_profile(self.net_env, host)
                ).get("0.0.0.1"),
                lambda a, b: a == "stub" and b == "normal",
                "area 1 is stub locally and normal on the peer, distinguishing the E-bit disagreement from an area ID or timer mismatch",
                read_peer=lambda o: _ospf_area_modes(
                    o, native_router_profile(self.net_env, peer[0])
                ).get("0.0.0.1"),
            ),
        )


class OspfAreaRangeSuppressionParams(BaseModel):
    host_name: str = Field(description="Target area border router.")
    area: str = Field(description="Non-backbone OSPF area ID.")


class OspfAreaRangeSuppression(ProblemBase):
    """An ABR suppresses the exact subnets of a non-backbone area component.

    RFC 2328 section 12.4.3 and Appendix C.2 define DoNotAdvertise area
    ranges: the ABR originates no Type-3 LSAs for their component networks.
    https://www.rfc-editor.org/rfc/rfc2328#section-12.4.3
    FRR: https://docs.frrouting.org/en/latest/ospfd.html#ospf-area
    IOS XR: https://www.cisco.com/c/en/us/td/docs/routers/asr9000/software/routing/command/reference/b-routing-cr-asr9000/ospf-commands.html
    RouterOS: https://help.mikrotik.com/docs/spaces/ROS/pages/331612216/routing+ospf
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    root_cause_name = "ospf_area_range_suppression"
    CONFUSABLE_WITH = ("ospf_area_misconfiguration",)
    description = "An OSPF area border router has suppressing area address ranges."
    symptom_desc = "Hosts in one distribution branch cannot reach other areas."
    symptom_probe = "custom"
    symptom_class = "control_plane"
    effect_protocol = "ospf"
    TAGS = ["ospf"]
    COMPATIBLE_COLUMNS = frozenset({"campus_lan"})
    supported_backends = ("kathara",)
    BENCHMARK_TARGETS = "canonical"
    Params = OspfAreaRangeSuppressionParams
    native_router_operations = frozenset(
        {
            "ospf_area_ranges",
            "set_ospf_area_ranges",
            "ospf_summary_lsa_ids",
            "ospf_routes",
            "connected_routes",
            "ospf_interface_neighbor_full",
        }
    )

    @classmethod
    def benchmark_inject_params(cls, ctx):
        targets = sorted(ospf_area_branches(ctx.net_env))
        if not targets:
            raise NoValidTargetError(
                "OSPF range suppression needs a non-backbone branch with a single ABR"
            )
        host, area = ctx.rng.choice(targets)
        return {"host_name": host, "area": area}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        area = str(inject.get("area", ""))
        area = str(ipaddress.IPv4Address(int(area) if area.isdigit() else area))
        if (inject.get("host_name"), area) not in ospf_area_branches(ctx.net_env):
            raise ValueError(
                "OSPF range suppression needs a non-backbone branch with a single ABR"
            )

    def root_cause_resources(self, params):
        return [node_resource(params.host_name)]

    def oracle_playbook(self, params: OspfAreaRangeSuppressionParams) -> OraclePlaybook:
        from nika.net_env.utils.routeros.parse import routeros_terse_rows

        host = params.host_name
        branch = self.branch(params)
        area = branch["area"]
        profile = native_router_profile(self.net_env, host)
        area_names = set()

        def names(output):
            area_names.update(
                row["name"]
                for row in routeros_terse_rows(output)
                if row.get("area-id") == area and "name" in row
            )
            return bool(area_names)

        def suppresses(output):
            ranges = []
            if profile == "routeros":
                ranges = [
                    row["prefix"]
                    for row in routeros_terse_rows(output)
                    if row.get("area") in area_names
                    and row.get("advertise") == "no"
                    and row.get("disabled", "no") != "yes"
                    and "prefix" in row
                ]
            elif profile == "iosxr":
                current = None
                for line in output.splitlines():
                    if match := re.match(r"^ area (\S+)", line):
                        current = str(
                            ipaddress.IPv4Address(
                                int(match[1]) if match[1].isdigit() else match[1]
                            )
                        )
                    elif current == area and (
                        match := re.match(r"^  range (\S+)(.*)", line)
                    ):
                        options = match[2].split()
                        if "not-advertise" in options:
                            ranges.append(
                                match[1]
                                if "/" in match[1]
                                else f"{match[1]}/{options[0]}"
                            )
            else:
                ranges = [
                    prefix
                    for token, prefix, options in re.findall(
                        r"^ area (\S+) range (\S+)([^\n]*)", _ospf_block(output), re.M
                    )
                    if str(
                        ipaddress.IPv4Address(int(token) if token.isdigit() else token)
                    )
                    == area
                    and "not-advertise" in options.split()
                ]
            return bool(ranges) and all(
                any(
                    ipaddress.IPv4Network(prefix).subnet_of(ipaddress.IPv4Network(r))
                    for r in ranges
                )
                for prefix in branch["prefixes"]
            )

        steps = []
        if profile == "routeros":
            steps.append(
                router_cli(
                    self.net_env,
                    host,
                    f"Read the live name for OSPF area {area}.",
                    Check("the configured area ID maps to an area name", names),
                    frr=vtysh("show running-config"),
                    routeros_command="/routing/ospf/area/print terse",
                )
            )
        steps.extend(
            [
                router_cli(
                    self.net_env,
                    host,
                    f"Inspect the advertisement policy for OSPF area {area} on {host}.",
                    Check(
                        "active not-advertise ranges cover this branch in the selected area, distinguishing summary suppression from adjacency loss or route filtering",
                        suppresses,
                    ),
                    frr=vtysh("show running-config"),
                    iosxr_command="show running-config router ospf",
                    routeros_command="/routing/ospf/area/range/print terse",
                    evidence=True,
                ),
                router_cli(
                    self.net_env,
                    host,
                    f"Inspect OSPF adjacencies on the ABR {host}.",
                    frr=vtysh("show ip ospf neighbor"),
                    iosxr_command="show ospf neighbor",
                    routeros_command="/routing/ospf/neighbor/print terse",
                ),
                router_cli(
                    self.net_env,
                    branch["backbone_observer"],
                    "Inspect summary LSAs outside the suppressed area.",
                    frr=vtysh("show ip ospf database summary"),
                    iosxr_command="show ospf database summary",
                    routeros_command="/routing/ospf/lsa/print terse",
                ),
            ]
        )
        return OraclePlaybook(
            f"{host} suppresses the branch prefixes with OSPF area {area} address ranges.",
            steps,
        )

    def branch(self, params):
        area = params.area
        area = str(ipaddress.IPv4Address(int(area) if area.isdigit() else area))
        branch = ospf_area_branches(self.net_env).get((params.host_name, area))
        if not branch or not branch["backbone_observer"]:
            raise RuntimeCapabilityError(
                "No independently advertised OSPF branch for this ABR and area"
            )
        return branch

    def _ranges(self, host, area):
        ops = native_fault_ops(self, host, "ospf_area_ranges")
        if ops is not None:
            return ops.ospf_area_ranges(area)
        config = self.runtime.exec(host, "vtysh -c 'show running-config'")
        return {
            prefix: "not-advertise" in options.split()
            for a, prefix, options in re.findall(
                r"^ area (\S+) range (\S+)([^\n]*)", _ospf_block(config), re.M
            )
            if str(ipaddress.IPv4Address(int(a) if a.isdigit() else a)) == area
        }

    def _set_ranges(self, host, area, ranges, suppress):
        ops = native_fault_ops(self, host, "set_ospf_area_ranges")
        if ops is not None:
            ops.set_ospf_area_ranges(area, ranges, suppress)
        else:
            lines = [
                f"area {area} range {prefix} not-advertise"
                if suppress
                else f"no area {area} range {prefix}"
                for prefix in ranges
            ]
            self.runtime.exec(host, frr_config_command("router ospf", *lines))
            frr_save_config(self.runtime, host)

    def inject_fault(self, params):
        from nika.validation.symptom.ospf_range_probes import area_range_baseline

        branch = self.branch(params)
        if self._ranges(params.host_name, branch["area"]):
            raise RuntimeCapabilityError(
                "Target OSPF area already has configured ranges"
            )
        # Normal injection also rejects a target with no healthy inter-area routes.
        baseline = getattr(self, "_audit_ospf_range", None)
        if not baseline or baseline["host"] != params.host_name:
            ok, details = area_range_baseline(self, params)
            if not ok:
                raise RuntimeCapabilityError(
                    f"OSPF branch has no healthy suppression baseline: {details}"
                )
        self.suppressed_ranges = branch["ranges"]
        self._set_ranges(params.host_name, branch["area"], self.suppressed_ranges, True)

    def verify_fault(self, params):
        branch = self.branch(params)
        running = self._ranges(params.host_name, branch["area"])
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=all(running.get(p) is True for p in branch["ranges"]),
            details={
                "host": params.host_name,
                "area": branch["area"],
                "ranges": running,
            },
        )

    def recover_fault(self, params):
        from nika.validation.symptom.ospf_range_probes import area_range_restored

        branch = self.branch(params)
        self._set_ranges(
            params.host_name,
            branch["area"],
            getattr(self, "suppressed_ranges", []),
            False,
        )
        ok, details = area_range_restored(self, params)
        running = self._ranges(params.host_name, branch["area"])
        removed = not any(p in running for p in branch["ranges"])
        return {"verified": ok and removed, "details": details}
