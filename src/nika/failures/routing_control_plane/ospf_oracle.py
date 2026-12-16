"""OSPF area and neighbor evidence collected with agent-visible tools."""

import ipaddress
import re
from dataclasses import replace

from nika.failures.support import oracle
from nika.failures.support.ospf_config import normalize_ospf_network_type
from nika.failures.support.ospf_topology import ospf_link_peer
from nika.failures.support.router_ops import native_router_profile
from nika.runtime.base import RuntimeCapabilityError
from nika.service.containerlab.srl_api import srl_instance, srl_json, srl_subif


def interface_step(net_env, host, intf):
    profile = native_router_profile(net_env, host)
    purpose = f"Read OSPF network type, timers, area, and adjacency on {host}:{intf}."
    if getattr(net_env, "backend", None) == "containerlab" and profile is None:
        return oracle.srl(
            host,
            f"info from state network-instance default protocols ospf instance * area * interface {srl_subif(intf)} | as json",
            purpose,
        )
    from nika.net_env.utils.iosxr.common import iosxr_interface
    from nika.net_env.utils.routeros.common import routeros_port

    frr_interface = intf
    if profile == "sonic":
        from nika.net_env.utils.sonic.common import sonic_port

        frr_interface = sonic_port(intf) if intf.startswith("eth") else intf
    return oracle.router_cli(
        net_env,
        host,
        purpose,
        frr=oracle.vtysh(f"show ip ospf interface {frr_interface}"),
        iosxr_command=f"show ospf interface {iosxr_interface(intf)}"
        if profile == "iosxr"
        else None,
        routeros_command=(
            "/routing/ospf/interface/print detail where "
            f'interface="{routeros_port(net_env, host, intf)}"'
        )
        if profile == "routeros"
        else None,
    )


def _isolated_srl_area(output: str, intf: str) -> str | None:
    """Return the observed area only for an isolated, enabled OSPF binding."""
    try:
        instance = srl_instance(output, "ospf")
        for area in instance["area"]:
            for binding in area["interface"]:
                if binding["interface-name"] != srl_subif(intf):
                    continue
                neighbors = binding.get("neighbor", [])
                if (
                    binding["admin-state"] == "enable"
                    and binding["oper-state"] == "point-to-point"
                    and not binding.get("passive", False)
                    and binding["neighbor-count"] == len(neighbors)
                    and all(
                        n["adjacency-state"]
                        and n["adjacency-state"].split(":")[-1].lower() != "full"
                        for n in neighbors
                    )
                ):
                    return area["area-id"] or None
    except (ValueError, KeyError, StopIteration, TypeError, AttributeError):
        return None
    return None


def observed_interface(output):
    instance = srl_instance(output, "ospf")
    interfaces = [i for a in instance.get("area", []) for i in a.get("interface", [])]
    return interfaces[0] if len(interfaces) == 1 else {}


_OSPF_IF_SUMMARY = oracle.vtysh("show ip ospf interface")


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
        "command": oracle.vtysh(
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


def area_playbook(net_env, host: str, links) -> oracle.OraclePlaybook:
    if not links:
        raise RuntimeCapabilityError(f"No router linked to {host}.")

    profile = native_router_profile(net_env, host)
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

        return oracle.OraclePlaybook(
            finding=f"{host} and {peer} use different OSPF areas.",
            steps=[
                oracle.router_cli(
                    net_env,
                    host,
                    "Read the local OSPF area configuration.",
                    oracle.Check(
                        "a local area is configured", lambda out: bool(areas(out))
                    ),
                    frr=_OSPF_IF_SUMMARY,
                    sonic_command=oracle.vtysh("show ip ospf interface"),
                    iosxr_command="show ospf interface",
                    routeros_command="/routing ospf area print detail",
                    save_as="local_area",
                ),
                oracle.router_cli(
                    net_env,
                    peer,
                    "Compare the peer's OSPF area configuration.",
                    oracle.compare(
                        "the peer and local OSPF areas differ",
                        lambda out, outputs: (
                            bool(areas(out))
                            and bool(areas(outputs.get("local_area", "")))
                            and areas(out).isdisjoint(areas(outputs["local_area"]))
                        ),
                    ),
                    frr=_OSPF_IF_SUMMARY,
                    sonic_command=oracle.vtysh("show ip ospf interface"),
                    iosxr_command="show ospf interface",
                    routeros_command="/routing ospf area print detail",
                    evidence=True,
                ),
            ],
        )
    if oracle.srl_cli(net_env, host):
        # A wildcard interface dump can exceed the MCP response limit.
        local = [
            replace(interface_step(net_env, host, intf), save_as=f"{host}:{intf}")
            for intf, _, _ in links
        ]

        def isolated_link(outputs):
            for intf, peer, remote in links:
                area = _isolated_srl_area(outputs.get(f"{host}:{intf}", ""), intf)
                if area is not None:
                    return peer, remote, area
            raise ValueError(f"No isolated OSPF router link on {host}")

        def srl_peer_args(outputs):
            peer, remote, _ = isolated_link(outputs)
            return interface_step(net_env, peer, remote).resolve_args(outputs)

        def different_area(output, outputs):
            _, remote, area = isolated_link(outputs)
            other = _isolated_srl_area(output, remote)
            return other is not None and other != area

        return oracle.OraclePlaybook(
            finding=f"{host} uses a different OSPF area than its neighbor on the same link.",
            steps=[
                *local,
                oracle.OracleStep(
                    "Compare the OSPF area on the neighbor's side of that link.",
                    "srl_exec_cli",
                    srl_peer_args,
                    oracle.compare(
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
        native_router_profile(net_env, peer) == "iosxr" for _, peer, _ in links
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

    return oracle.OraclePlaybook(
        finding=(
            f"{host} places its OSPF interfaces in a different area than its "
            "neighbors use on the same links, so the adjacencies never form."
        ),
        steps=[
            oracle.shell(
                host,
                oracle.vtysh("show ip ospf neighbor"),
                f"List {host}'s OSPF neighbors.",
            ),
            oracle.shell(
                host,
                _OSPF_IF_SUMMARY,
                f"Read the area and adjacency count of {host}'s OSPF interfaces.",
                oracle.Check(
                    "a non-passive OSPF interface toward a router has no adjacency",
                    lambda o: bool(lone_ifaces(o)),
                ),
                evidence=True,
                save_as="host_ospf",
            ),
            oracle.OracleStep(
                "Compare the OSPF area on the neighbor's side of that link.",
                "iosxr_exec" if xr_peer else "exec_shell",
                peer_args,
                oracle.compare(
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


def neighbor_playbook(net_env, host: str, links) -> oracle.OraclePlaybook:
    if not links:
        raise RuntimeCapabilityError(f"No router linked to {host}.")
    if (
        getattr(net_env, "backend", None) == "containerlab"
        and native_router_profile(net_env, host) != "sonic"
    ):
        return _srl_neighbor(host, links)
    if native_router_profile(net_env, host) is not None:
        return _native_neighbor(net_env, host, links)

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

    return oracle.OraclePlaybook(
        finding=(
            f"{host}'s OSPF configuration no longer covers one of its router "
            "links, so the neighbor on that link expects an adjacency that "
            f"{host} never forms."
        ),
        steps=[
            oracle.shell(
                host,
                oracle.vtysh("show ip ospf neighbor"),
                f"List {host}'s OSPF neighbors.",
            ),
            oracle.shell(
                host,
                f"{_OSPF_IF_SUMMARY}; ip -br -4 addr",
                f"Compare {host}'s OSPF interfaces with its addressed links.",
                oracle.Check(
                    "an up, addressed router link lacks OSPF while other interfaces run it, distinguishing an omitted binding from link loss or a stopped process",
                    lambda o: bool(uncovered(o)),
                ),
                evidence=True,
                save_as="host_ospf",
            ),
            oracle.OracleStep(
                "Check OSPF on the neighbor's side of that link.",
                "exec_shell",
                peer_args,
                oracle.Check(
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


def _native_neighbor(net_env, host, links):
    from nika.net_env.utils.iosxr.common import iosxr_interface
    from nika.net_env.utils.routeros.common import routeros_port
    from nika.net_env.utils.routeros.parse import routeros_terse_rows

    profile = native_router_profile(net_env, host)

    def port(node, intf):
        if profile == "sonic":
            from nika.net_env.utils.sonic.common import sonic_port

            return sonic_port(intf) if intf.startswith("eth") else intf
        return (
            iosxr_interface(intf)
            if profile == "iosxr"
            else routeros_port(net_env, node, intf)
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
        last = index == len(links) - 1

        def peer_enabled(output, candidate=link, last=last):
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

        peer_steps.append(
            replace(
                interface_step(net_env, peer, intf),
                expect=oracle.Check(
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
            oracle.router_cli(
                net_env,
                host,
                f"List running Ethernet ports on {host}.",
                oracle.Check("the router reports running Ethernet ports", running),
                frr="ip -br link",
                sonic_command="show interfaces status",
                routeros_command="/interface/ethernet/print terse where running=yes",
            )
        ]
        if profile == "routeros"
        else []
    )
    return oracle.OraclePlaybook(
        finding=f"{host} has an addressed router link missing from its running OSPF interfaces while the peer runs OSPF.",
        steps=steps
        + [
            oracle.router_cli(
                net_env,
                host,
                f"List the live OSPF interfaces on {host}.",
                oracle.Check(
                    "OSPF runs on at least one interface, excluding a stopped OSPF process",
                    bindings,
                ),
                frr=_OSPF_IF_SUMMARY,
                sonic_command=oracle.vtysh("show ip ospf interface"),
                iosxr_command="show ospf interface",
                routeros_command="/routing/ospf/interface/print terse",
                save_as="host_ospf",
            ),
            oracle.router_cli(
                net_env,
                host,
                f"Find an addressed router link omitted from OSPF on {host}.",
                oracle.Check(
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


def _srl_neighbor(host, links):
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

    return oracle.OraclePlaybook(
        f"{host} lacks one router-facing OSPF interface binding while its peer still runs OSPF.",
        [
            oracle.srl(
                host,
                "info from running network-instance default protocols ospf | as json",
                "Read the target's OSPF interface bindings.",
                oracle.Check(
                    "exactly one router-facing interface lacks an OSPF binding", local
                ),
                evidence=True,
            ),
            oracle.OracleStep(
                "Inspect the interface whose OSPF binding is missing.",
                "srl_exec_cli",
                interface_args,
                oracle.Check(
                    "the physical port and its addressed IPv4 subinterface remain up",
                    addressed,
                ),
                evidence=True,
            ),
            oracle.OracleStep(
                "Read OSPF on the peer's side of the missing binding.",
                "srl_exec_cli",
                peer_args,
                oracle.Check(
                    "the peer interface runs OSPF and has no Full adjacency",
                    lambda o: (
                        bool(i := observed_interface(o))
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


def interface_pair(net_env, host: str, intf: str):
    """Resolve both observations on the same OSPF link, local first."""
    peer = ospf_link_peer(net_env, host, intf)
    if peer is None:
        raise RuntimeCapabilityError(f"No OSPF peer for {host}:{intf}")
    return peer[0], interface_step(net_env, host, intf), interface_step(net_env, *peer)


def pair(first, second, read, differs, description, *, read_peer=None):
    """Compare two CLI observations, carrying the first through saved outputs."""
    previous = {}
    read_peer = read_peer or read

    def args(outputs):
        previous["value"] = read(outputs["ospf_local"])
        return second.args

    def matches(output):
        local = previous.get("value")
        if local is None:
            return False
        remote = read_peer(output)
        return remote is not None and differs(local, remote)

    return [
        replace(
            first,
            save_as="ospf_local",
            expect=oracle.Check(
                "the local OSPF setting is readable", lambda o: read(o) is not None
            ),
            evidence=False,
        ),
        replace(
            second, args=args, expect=oracle.Check(description, matches), evidence=True
        ),
    ]


def timers(output):
    if output.strip().startswith("{"):
        timers = observed_interface(output)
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


def network_type(output):
    match = re.search(r"Network Type (\S+)|\btype=(\S+)", output)
    return (
        normalize_ospf_network_type(next(g for g in match.groups() if g).rstrip(","))
        if match
        else None
    )
