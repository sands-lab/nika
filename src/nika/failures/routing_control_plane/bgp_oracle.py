"""Device observations for BGP oracle playbooks."""

import ipaddress
import re

from nika.failures.rca.inventory import linked_routers
from nika.failures.support import oracle
from nika.failures.support.benchmark_targets import loaded_inventory
from nika.failures.support.kubernetes.base import control_node_from_net_env
from nika.failures.support.router_ops import native_router_profile
from nika.runtime.base import RuntimeCapabilityError


def bgp_peers(net_env, host: str) -> list[str]:
    """Routers holding a BGP session with ``host``: the BGP inventory when the
    scenario has one, else the directly linked routers."""
    bgp = loaded_inventory(net_env).get("bgp")
    sessions = bgp.get("sessions") if isinstance(bgp, dict) else None
    if sessions:
        return sorted(
            {
                str(s["remote_device"])
                for s in sessions
                if s.get("local_device") == host and s.get("remote_device")
            }
        )
    return [peer for _intf, peer, _peer_intf in linked_routers(net_env, host)]


# A ``show bgp summary`` row whose session is not Established.
_BGP_ROW_DOWN = (
    r"^\S+\s+4\s+\d+(?:\s+\d+){5}\s+\S+\s+"
    r"(?:Active|Idle|Connect|OpenSent|OpenConfirm)\b"
)

# A ``show bgp summary`` row of an Established session (prefix count as state).
# Established rows show a prefix count, or ``(Policy)`` when eBGP has no
# policy and exchanges no routes (FRR's default ``ebgp-requires-policy``).
_BGP_ROW_UP = r"^\S+\s+4\s+\d+(?:\s+\d+){5}\s+\S+\s+(?:\d+|\(Policy\))\s"


def _peer_expects_other_asn(output: str) -> bool:
    """A peer's down session toward the host expects an AS other than the
    host's local AS (``host_local_as``/``host_addrs`` lines name the host),
    while another of the peer's sessions is Established, so the peer's own
    AS is accepted elsewhere."""
    if not re.search(_BGP_ROW_UP, output, re.M):
        return False
    local = re.search(r"^host_local_as=(\d+)$", output, re.M)
    addrs = re.search(r"^host_addrs=(\S*)$", output, re.M)
    if not local or not addrs:
        return False
    host_addrs = set(addrs.group(1).split(","))
    for block in re.split(r"(?m)^(?=BGP neighbor )", output):
        m = re.match(
            r"BGP neighbor (?:is |on \S+: )([^,\s]+),?\s+remote AS (\d+)", block, re.I
        )
        if (
            m
            and m.group(1) in host_addrs
            and m.group(2) != local.group(1)
            and "BGP state = Established" not in block
        ):
            return True
    return False


def _speaker_refuses_host(output: str) -> bool:
    """A MetalLB speaker refused the host with "Bad Peer AS": its session to
    one of the host's addresses expects an AS other than the host's local AS
    (``host_local_as`` line), and no speaker session to the host is up."""
    local = re.search(r"^host_local_as=(\d+)$", output, re.M)
    if not local:
        return False
    refused = False
    for block in re.split(r"(?m)^(?=BGP neighbor )", output):
        m = re.match(r"BGP neighbor is ([^,\s]+), remote AS (\d+)", block)
        if not m:
            continue
        if "BGP state = Established" in block:
            return False
        if m.group(2) != local.group(1) and "Bad Peer AS" in block:
            refused = True
    return refused


def _srl_asn_mismatch(output: str, asn: str, addresses: set[str]) -> bool:
    rows = _srl_bgp_rows(output)
    return any(
        addr in addresses and peer_as != asn and state != "established"
        for addr, peer_as, state in rows
    ) and any(
        addr not in addresses and state == "established" for addr, _, state in rows
    )


def _srl_bgp_rows(output: str) -> list[tuple[str, str, str]]:
    """``(peer, peer_as, state)`` rows of an SR Linux BGP neighbor table."""
    return re.findall(
        r"^\|\s*\S+\s*\|\s*(\S+)\s*\|[^|]*\|[^|]*\|\s*(\d+)\s*\|\s*(\w+)\s*\|",
        output,
        re.M,
    )


def external_interfaces(config: str) -> set[str]:
    """FRR unnumbered neighbors whose group accepts any external AS."""
    groups = set(re.findall(r"^ *neighbor (\S+) remote-as external$", config, re.M))
    ports = set(re.findall(r"^ *neighbor (\S+) interface\b", config, re.M))
    return {
        port
        for port, group in re.findall(
            r"^ *neighbor (\S+) (?:interface )?peer-group (\S+)$", config, re.M
        )
        if port in ports and group in groups
    }


def upstream_asn(config: str, summary: str) -> int | None:
    """The single AS of every live unnumbered external peer, if there is one."""
    if "bgp listen range" in config:
        return None
    ports = external_interfaces(config)
    peers = {
        row[0]: int(row[2])
        for line in re.findall(_BGP_ROW_UP, summary, re.M)
        if (row := line.split())
    }
    if ports and ports == peers.keys() and len(set(peers.values())) == 1:
        return next(iter(peers.values()))
    return None


def _independent_refusals(
    local_as: str, addresses: list[str], first: str, second: str
) -> bool:
    """Single-homed peers must independently reject distinct addresses of the host."""

    def refusal(text):
        header = re.match(
            r"BGP neighbor is ([^,]+), remote AS (\d+), local AS \d+", text.strip()
        )
        if (
            header
            and header[1] in addresses
            and header[2] != local_as
            and text.count("BGP neighbor is ") == 1
            and re.search(
                r"BGP state = (?:Idle|Active|Connect|OpenSent|OpenConfirm)\b", text
            )
            and re.search(r"Last reset .*Notification sent .*Bad Peer AS", text, re.I)
        ):
            return header.groups()
        return None

    a, b = refusal(first), refusal(second)
    return bool(a and b and a[0] != b[0] and a[1] == b[1])


def asn_playbook(net_env, host: str) -> oracle.OraclePlaybook:
    from dataclasses import replace as replace_step

    peers = bgp_peers(net_env, host)
    if not peers:
        raise RuntimeCapabilityError(f"No BGP peer of {host} in the topology.")
    peer = peers[0]
    if oracle.srl_cli(net_env, host):
        return _srl_playbook(host, peer)
    if native_router_profile(net_env, host) == "routeros":
        return _routeros_playbook(net_env, host, peer)
    control = control_node_from_net_env(net_env)
    if control and getattr(net_env, "kubernetes_nodes", None):
        attached = getattr(getattr(net_env, "topology", None), "leaf_nodes", None)
        if attached and host not in attached:
            return _fabric_playbook(net_env, host)
        return _metallb_playbook(host, control)

    corroboration = []
    if len(peers) >= 2 and all(
        native_router_profile(net_env, p) == "sonic" and bgp_peers(net_env, p) == [host]
        for p in peers[:2]
    ):
        corroboration.append(
            oracle.router_cli(
                net_env,
                peers[1],
                f"Read the independent rejection of {host} on {peers[1]}.",
                frr=oracle.vtysh("show bgp neighbors"),
                save_as="second_peer",
            )
        )

    def peer_expects(output, outputs):
        local = re.search(r"local AS number (\d+)", outputs.get("host_bgp", ""))
        addrs = re.findall(
            r"\b(?:\d{1,3}\.){3}\d{1,3}\b", outputs.get("host_addrs", "")
        )
        if not local or not addrs:
            return False
        summary = outputs.get("peer_summary", "")
        if native_router_profile(net_env, peer) == "routeros":
            from nika.net_env.utils.routeros.parse import routeros_terse_rows

            up = {
                row.get("remote.address", "").split("@")[0]
                for row in routeros_terse_rows(summary)
            }
            return bool(up - set(addrs)) and any(
                row.get("remote.address") in addrs
                and row.get("remote.as", local[1]) != local[1]
                and row.get("remote.address") not in up
                for row in routeros_terse_rows(output)
            )
        if oracle.srl_cli(net_env, peer):
            return _srl_asn_mismatch(output, local[1], set(addrs))
        if corroboration and _independent_refusals(
            local[1], addrs, output, outputs.get("second_peer", "")
        ):
            return True
        return _peer_expects_other_asn(
            f"host_local_as={local[1]}\nhost_addrs={','.join(addrs)}\n{summary}\n{output}"
        )

    peer_step = oracle.router_cli(
        net_env,
        peer,
        f"Compare the AS that peer {peer} expects for {host} with {host}'s local AS.",
        oracle.compare(
            f"{peer} expects a different AS for {host} and has another live session"
            + (
                " or two single-homed peers reject the same AS mismatch"
                if corroboration
                else ""
            ),
            peer_expects,
        ),
        frr=oracle.vtysh("show bgp neighbors"),
        iosxr_command="show bgp neighbors",
        routeros_command="/routing bgp connection print terse",
        srl_command="show network-instance default protocols bgp neighbor",
        evidence=True,
    )
    if peer_step.tool in {"exec_shell", "sonic_exec_cli"}:
        original = peer_step

        def peer_args(outputs):
            addresses = set(
                re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", outputs["host_addrs"])
            )
            observed = set(
                re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", outputs["peer_summary"])
            )
            neighbors = sorted(addresses & observed)
            if not neighbors:
                raise ValueError(
                    "The peer summary has no session to the host's live addresses"
                )
            command = oracle.vtysh(
                *(
                    f"show bgp neighbors {ipaddress.IPv4Address(addr)}"
                    for addr in neighbors
                )
            )
            return {**original.resolve_args(outputs), "command": command}

        peer_step = replace_step(peer_step, args=peer_args)

    def host_neighbor_args(outputs):
        for line in outputs.get("host_bgp", "").splitlines():
            first = line.split(maxsplit=1)
            if first and (match := re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", first[0])):
                address = ipaddress.IPv4Address(match[0])
                return {
                    "host_name": host,
                    "command": oracle.vtysh(f"show bgp neighbors {address}"),
                }
        raise ValueError(f"No observed BGP session for {host}")

    host_neighbors = oracle.router_cli(
        net_env,
        host,
        f"Read BGP reset reasons on {host}.",
        frr=oracle.vtysh("show bgp neighbors"),
        iosxr_command="show bgp neighbors",
    )
    if host_neighbors.tool == "exec_shell":
        host_neighbors = replace_step(host_neighbors, args=host_neighbor_args)

    return oracle.OraclePlaybook(
        finding=(
            f"{host} runs BGP under the wrong local AS, which its peers do not "
            "expect, so its BGP sessions cannot establish."
        ),
        steps=[
            oracle.router_cli(
                net_env,
                host,
                f"Read {host}'s local AS and the state of its BGP sessions.",
                oracle.all_of(
                    oracle.contains(r"local AS number \d+", "bgpd answers"),
                    oracle.contains(_BGP_ROW_DOWN, "its BGP sessions are down"),
                    oracle.lacks(_BGP_ROW_UP, "none of its sessions is Established"),
                ),
                frr=oracle.vtysh("show bgp summary"),
                iosxr_command="show bgp summary",
                evidence=True,
                save_as="host_bgp",
            ),
            host_neighbors,
            oracle.router_cli(
                net_env,
                host,
                f"Read {host}'s interface addresses.",
                frr="ip -o addr show",
                iosxr_command="show ipv4 interface brief",
                sonic_command="show ip interfaces",
                save_as="host_addrs",
            ),
            oracle.router_cli(
                net_env,
                peer,
                "Read established sessions on the peer.",
                frr=oracle.vtysh("show bgp summary"),
                iosxr_command="show bgp summary",
                routeros_command="/routing bgp session print terse where established=yes",
                srl_command="show network-instance default protocols bgp neighbor",
                save_as="peer_summary",
            ),
            *corroboration,
            peer_step,
        ],
    )


def _fabric_playbook(net_env, host: str) -> oracle.OraclePlaybook:
    """A fabric-only leaf has unnumbered sessions and no MetalLB speakers."""
    links = linked_routers(net_env, host)
    view = oracle.vtysh("show bgp summary", "show running-config")

    def facing(outputs):
        observed = outputs["host_bgp"]
        ports = external_interfaces(observed)
        for port, peer, remote in links:
            if port in ports and re.search(
                rf"^{re.escape(port)}\s+4\s+", observed, re.M
            ):
                return peer, remote
        raise ValueError(f"No live external BGP interface on {host}")

    def peer_args(outputs):
        peer, _ = facing(outputs)
        return {
            "host_name": peer,
            "command": view
            + "; "
            + oracle.vtysh("show bgp neighbors")
            + " | grep -E '^BGP neighbor|BGP state|Last reset'",
        }

    def collision(output, outputs) -> bool:
        _, remote = facing(outputs)
        local = re.search(r"local AS number (\d+)", outputs["host_bgp"])
        down = {row.split()[0] for row in re.findall(_BGP_ROW_DOWN, output, re.M)}
        return bool(
            local
            and re.search(rf"local AS number {local[1]}\b", output)
            and remote in external_interfaces(output) & down
            and re.search(_BGP_ROW_UP, output, re.M)
            and any(
                re.match(rf"BGP neighbor (?:on|is) {re.escape(remote)}(?=[:, ])", block)
                and re.search(r"Last reset .*Bad Peer AS", block)
                for block in re.split(r"(?m)^(?=BGP neighbor )", output)
            )
        )

    return oracle.OraclePlaybook(
        finding=f"{host} uses the same AS as its external BGP peers, which reject its OPEN.",
        steps=[
            oracle.shell(
                host,
                view,
                f"Read the AS and external sessions on {host}.",
                oracle.all_of(
                    oracle.contains(r"local AS number \d+"),
                    oracle.contains(_BGP_ROW_DOWN),
                    oracle.lacks(_BGP_ROW_UP, "none of its sessions is Established"),
                ),
                evidence=True,
                save_as="host_bgp",
            ),
            oracle.OracleStep(
                f"Check the facing external session and reset reason on a peer of {host}.",
                "exec_shell",
                peer_args,
                oracle.compare(
                    "the peer has the same AS and reports Bad Peer AS on the facing interface while other sessions are up",
                    collision,
                ),
                evidence=True,
                attempts=6,
                interval_sec=10,
            ),
        ],
    )


def _routeros_playbook(net_env, host: str, peer: str) -> oracle.OraclePlaybook:
    from nika.net_env.utils.routeros.parse import routeros_terse_rows

    seen: dict = {}
    native_peer = native_router_profile(net_env, peer) == "routeros"

    def peer_view(outputs):
        match = re.search(r"\bas=(\d+)", outputs["host_as"])
        if not match:
            raise ValueError("No autonomous system number in the router output.")
        seen["asn"] = int(match[1])
        seen["addrs"] = set(re.findall(r"\baddress=([\d.]+)/", outputs["host_addrs"]))
        if native_peer:
            return {
                "router_name": peer,
                "command": '/routing/bgp/connection/print terse; :put "ESTABLISHED"; '
                "/routing/bgp/session/print terse where established=yes",
            }
        return {
            "host_name": peer,
            "command": oracle.vtysh("show bgp summary", "show bgp neighbors"),
        }

    def expects_other(output):
        if not native_peer:
            return _peer_expects_other_asn(
                f"host_local_as={seen['asn']}\nhost_addrs={','.join(sorted(seen['addrs']))}\n{output}"
            )
        connections, marker, established = output.partition("ESTABLISHED")
        rows = routeros_terse_rows(connections)
        up = {
            row["remote.address"]
            for row in routeros_terse_rows(established)
            if "remote.address" in row
        }
        return (
            bool(marker)
            and bool(up - seen["addrs"])
            and any(
                row.get("remote.address") in seen["addrs"]
                and row["remote.address"] not in up
                and row.get("remote.as", "").isdigit()
                and int(row["remote.as"]) != seen["asn"]
                for row in rows
            )
        )

    return oracle.OraclePlaybook(
        finding=f"{host}'s local BGP AS differs from the AS its peers expect.",
        steps=[
            oracle.routeros(
                host,
                "/routing/bgp/instance/print terse",
                f"Read {host}'s local BGP AS.",
                oracle.contains(r"\bas=\d+", "the configured local AS"),
                save_as="host_as",
            ),
            oracle.routeros(
                host,
                "/ip/address/print terse",
                f"Read {host}'s interface addresses.",
                oracle.contains(r"\baddress=[\d.]+/", "the router's addresses"),
                save_as="host_addrs",
            ),
            oracle.routeros(
                host,
                "/routing/bgp/session/print count-only where established=yes",
                f"Check that {host}'s BGP sessions are down.",
                oracle.Check(
                    "no Established session", lambda output: output.strip() == "0"
                ),
                evidence=True,
            ),
            oracle.OracleStep(
                f"Compare {peer}'s expected peer AS with {host}'s local AS.",
                "routeros_exec" if native_peer else "exec_shell",
                peer_view,
                oracle.Check(
                    "the down session expects another AS while an independent session is up",
                    expects_other,
                ),
                evidence=True,
            ),
        ],
    )


def _metallb_playbook(host: str, control: str) -> oracle.OraclePlaybook:
    """Kubernetes fabric: the MetalLB speakers pin the router's AS, while
    its fabric peers accept any external AS and come back up."""

    def speaker_view(outputs) -> dict:
        text = outputs.get("host_bgp", "")
        addrs = " ".join(re.findall(r"inet ([^/\s]+)", text))
        peers_jsonpath = "{.items[*].spec.peerAddress}"
        command = (
            "for a in $(kubectl get bgppeers.metallb.io -A "
            f"-o jsonpath='{peers_jsonpath}'); do "
            f'case " {addrs} " in *" $a "*) '
            "for p in $(kubectl -n metallb-system get pods "
            "-l component=speaker -o name); do "
            "kubectl -n metallb-system exec ${p#pod/} -c frr -- "
            'vtysh -c "show bgp neighbors $a" 2>/dev/null '
            "| grep -E '^BGP neighbor|BGP state|Last reset'; done;; esac; done"
        )
        return {"host_name": control, "command": command, "timeout": 90}

    return oracle.OraclePlaybook(
        finding=(
            f"{host} runs BGP under the wrong local AS; the MetalLB speakers "
            "that peer with it expect its configured AS and refuse the session, "
            "so the service routes they announce no longer reach it."
        ),
        steps=[
            oracle.shell(
                host,
                oracle.vtysh("show bgp summary")
                + "; "
                + oracle.vtysh("show running-config")
                + " | grep -E 'listen range'"
                + "; ip -o addr show",
                f"Read {host}'s local AS, its BGP sessions, and the dynamic "
                "peers it listens for.",
                oracle.all_of(
                    oracle.contains(r"local AS number \d+", "bgpd answers"),
                    oracle.contains(
                        r"bgp listen range", "it listens for dynamic peers"
                    ),
                    oracle.lacks(
                        r"^\*" + _BGP_ROW_UP[1:], "no dynamic peer session is up"
                    ),
                ),
                evidence=True,
                save_as="host_bgp",
            ),
            oracle.OracleStep(
                f"Ask the MetalLB speakers why their sessions to {host} are down.",
                "exec_shell",
                speaker_view,
                oracle.compare(
                    f"a MetalLB speaker expects a different AS for {host} and refuses it with Bad Peer AS",
                    lambda output, outputs: (
                        bool(
                            local := re.search(
                                r"local AS number (\d+)",
                                outputs.get("host_bgp", ""),
                            )
                        )
                        and _speaker_refuses_host(f"host_local_as={local[1]}\n{output}")
                    ),
                ),
                evidence=True,
                # Speakers must retry TCP before rejecting the new AS.
                attempts=6,
                interval_sec=30,
            ),
        ],
    )


def _srl_playbook(host: str, peer: str) -> oracle.OraclePlaybook:
    """SR Linux: compare the host's AS with the peer-AS its peer expects."""
    neighbors = "show network-instance default protocols bgp neighbor"
    seen: dict = {}

    def peer_view(outputs) -> dict:
        # The peer check compares against the AS and addresses read on
        # the host.
        text = outputs.get("host_as", "")
        m = re.search(r"autonomous-system (\d+)", text)
        seen["asn"] = m.group(1) if m else ""
        seen["addrs"] = set(
            re.findall(r"ipv4 address ([\d.]+)/", outputs.get("host_addrs", ""))
        )
        return {"device_name": peer, "command": neighbors}

    def expects_other(output: str) -> bool:
        return bool(seen.get("asn")) and _srl_asn_mismatch(
            output, seen["asn"], seen["addrs"]
        )

    def host_all_down(output: str) -> bool:
        rows = _srl_bgp_rows(output)
        return bool(rows) and all(state != "established" for *_, state in rows)

    return oracle.OraclePlaybook(
        finding=(
            f"{host} runs BGP under the wrong local AS, which its peers do not "
            "expect, so its BGP sessions cannot establish."
        ),
        steps=[
            oracle.OracleStep(
                f"List {host}'s BGP sessions.",
                "srl_exec_cli",
                {"device_name": host, "command": neighbors},
                oracle.Check(f"{host} has sessions and none is up", host_all_down),
                evidence=True,
            ),
            oracle.OracleStep(
                f"Read {host}'s configured BGP AS.",
                "srl_exec_cli",
                {
                    "device_name": host,
                    "command": "info flat network-instance default protocols "
                    "bgp autonomous-system",
                },
                oracle.contains(r"autonomous-system \d+", f"{host}'s local AS"),
                save_as="host_as",
            ),
            oracle.OracleStep(
                f"Read {host}'s interface addresses.",
                "srl_exec_cli",
                {
                    "device_name": host,
                    "command": "info flat interface * subinterface * ipv4 address *",
                },
                oracle.contains(r"ipv4 address [\d.]+/", f"{host}'s IPv4 addresses"),
                save_as="host_addrs",
            ),
            oracle.OracleStep(
                f"Compare the AS that peer {peer} expects for {host}.",
                "srl_exec_cli",
                peer_view,
                oracle.Check(
                    f"{peer}'s down session to {host} expects an AS other than "
                    f"{host}'s, while {peer}'s other sessions are up",
                    expects_other,
                ),
                evidence=True,
            ),
        ],
    )


def withdrawal_playbook(net_env, params, *, enterprise: bool) -> oracle.OraclePlaybook:
    host = params.host_name
    profile = native_router_profile(net_env, host)
    if profile == "routeros":
        from nika.net_env.utils.routeros.parse import routeros_terse_rows

        def withdrawn(output, outputs):
            names = {
                row["output.network"]
                for row in routeros_terse_rows(outputs.get("export_config", ""))
                if row.get("output.network")
            }
            return bool(names) and not any(
                row.get("list") in names
                and (params.prefix is None or row.get("address") == params.prefix)
                for row in routeros_terse_rows(output)
            )

        return oracle.OraclePlaybook(
            finding=f"{host} has withdrawn its local BGP origination while sessions remain up.",
            steps=[
                oracle.routeros(
                    host,
                    "/routing bgp session print terse where established=yes",
                    "Read established BGP sessions.",
                    oracle.contains(
                        r"remote.address=", "a BGP session remains Established"
                    ),
                    evidence=True,
                ),
                oracle.routeros(
                    host,
                    "/routing bgp connection print terse",
                    "Read the configured BGP origin lists.",
                    save_as="export_config",
                ),
                oracle.routeros(
                    host,
                    "/ip firewall address-list print terse",
                    "Compare exported origin lists with their prefix entries.",
                    oracle.compare(
                        "the connected prefix is absent from the configured origin list",
                        withdrawn,
                    ),
                    evidence=True,
                ),
            ],
        )
    if oracle.srl_cli(net_env, host):
        return oracle.OraclePlaybook(
            finding=f"{host}'s BGP export policy rejects the local prefix.",
            steps=[
                oracle.srl(
                    host,
                    "info flat from running routing-policy",
                    "Read the BGP export prefix policy.",
                    oracle.all_of(
                        oracle.contains(
                            r"prefix-set .*prefix ",
                            "the export policy identifies a prefix",
                        ),
                        oracle.contains(
                            r"policy-result reject",
                            "the prefix policy rejects export",
                        ),
                    ),
                    evidence=True,
                ),
                oracle.srl(
                    host,
                    "info flat from running network-instance default protocols bgp",
                    "Read BGP export policy bindings.",
                    oracle.contains(r"export-policy", "BGP binds the export policy"),
                    evidence=True,
                ),
            ],
        )
    if profile == "iosxr":
        return oracle.OraclePlaybook(
            finding=f"{host} no longer originates its connected networks into BGP.",
            steps=[
                oracle.iosxr(
                    host,
                    "show bgp summary",
                    "Read established BGP sessions.",
                    oracle.contains(_BGP_ROW_UP, "a BGP session remains Established"),
                    evidence=True,
                ),
                oracle.iosxr(
                    host,
                    "show running-config router bgp",
                    "Read the local BGP origination configuration.",
                    oracle.all_of(
                        oracle.contains(r"router bgp \d+", "BGP is configured"),
                        oracle.lacks(
                            r"^\s+network "
                            + (re.escape(params.prefix) if params.prefix else ""),
                            "the local prefix is not originated",
                        ),
                    ),
                    evidence=True,
                ),
            ],
        )
    sessions_up = oracle.shell(
        host,
        oracle.vtysh("show bgp summary"),
        f"Check that {host}'s BGP sessions are up.",
        oracle.contains(_BGP_ROW_UP, "at least one BGP session is Established"),
        evidence=True,
    )
    if enterprise:
        return _enterprise_playbook(host, sessions_up)
    bgp_block = oracle.vtysh("show running-config")
    if not params.prefix:
        return oracle.OraclePlaybook(
            finding=f"{host} no longer originates its networks into BGP.",
            steps=[
                oracle.shell(
                    host,
                    oracle.vtysh("show bgp ipv4 unicast"),
                    f"List the BGP routes on {host}.",
                    oracle.all_of(
                        oracle.contains(
                            r"BGP table version", "the BGP table is listed"
                        ),
                        oracle.lacks(
                            r"^\s*\*>\s*\S+\s+0\.0\.0\.0[\s(]",
                            f"{host} originates no route into BGP",
                        ),
                    ),
                    evidence=True,
                ),
                oracle.router_cli(
                    net_env,
                    host,
                    f"List {host}'s connected networks that BGP should carry.",
                    frr="ip -br addr show",
                    sonic_command="show ip interfaces",
                ),
                sessions_up,
                oracle.shell(
                    host,
                    bgp_block,
                    f"Inspect {host}'s BGP origination config.",
                    oracle.all_of(
                        oracle.contains(r"^router bgp \d+", "the BGP config is listed"),
                        oracle.lacks(
                            r"^\s+network ", "no BGP network statement remains"
                        ),
                    ),
                    evidence=True,
                ),
            ],
        )
    prefix = str(ipaddress.ip_network(params.prefix, strict=False))
    steps = []
    if params.symptom_host:
        steps.append(
            oracle.shell(
                params.symptom_host,
                oracle.vtysh(f"show bgp ipv4 unicast {prefix}"),
                f"Check whether {params.symptom_host} learns {prefix}.",
                oracle.contains(
                    r"Network not in table", f"{params.symptom_host} lacks {prefix}"
                ),
            )
        )
    steps += [
        oracle.shell(
            host,
            oracle.vtysh(f"show ip route {prefix}"),
            f"Confirm {prefix} exists on its originator {host}.",
            oracle.contains(
                r'Known via "(connected|static|kernel|local)"',
                f"{host} has a local route for {prefix}",
            ),
            evidence=True,
        ),
        oracle.shell(
            host,
            oracle.vtysh(f"show bgp ipv4 unicast {prefix}"),
            f"Check whether {host} carries {prefix} in BGP.",
            oracle.contains(
                r"Network not in table", f"{prefix} is not in {host}'s BGP"
            ),
            evidence=True,
        ),
        sessions_up,
        oracle.shell(
            host,
            bgp_block,
            f"Inspect {host}'s BGP origination config.",
            oracle.all_of(
                oracle.contains(r"^router bgp \d+", "the BGP config is listed"),
                oracle.lacks(
                    rf"^\s+network {re.escape(prefix)}\b",
                    f"no BGP network statement for {prefix}",
                ),
            ),
            evidence=True,
        ),
    ]
    return oracle.OraclePlaybook(
        finding=(
            f"{host} no longer originates {prefix} into BGP, so its peers lose "
            "the route although the network and the sessions are up."
        ),
        steps=steps,
    )


def _enterprise_playbook(host: str, sessions_up) -> oracle.OraclePlaybook:
    """Branch edges advertise their VRF LANs by redistributing connected."""
    return oracle.OraclePlaybook(
        finding=(
            f"{host}'s BGP VRF instances no longer redistribute its connected "
            "LANs, so the rest of the overlay loses the routes to its site."
        ),
        steps=[
            oracle.shell(
                host,
                oracle.vtysh("show ip route vrf all connected")
                + " | grep -E '^IPv4|^C'",
                f"List the site LANs attached to {host}'s VRFs.",
                oracle.contains(
                    r"^IPv4 unicast VRF vrf_\S+:\nC>\*",
                    f"{host} has connected LANs in its VRFs",
                ),
                evidence=True,
            ),
            oracle.shell(
                host,
                oracle.vtysh("show bgp vrf all ipv4 unicast")
                + " | grep -E '^Instance|^BGP table|32768|Displayed'",
                f"Check which routes {host} originates into BGP.",
                oracle.all_of(
                    oracle.contains(
                        r"^BGP table version", "the VRF BGP tables are listed"
                    ),
                    oracle.lacks(r"\b32768\b", f"{host} originates no route into BGP"),
                ),
                evidence=True,
            ),
            sessions_up,
            oracle.shell(
                host,
                oracle.vtysh("show running-config"),
                f"Inspect how {host}'s BGP instances originate the site LANs.",
                oracle.Check(
                    "no BGP VRF redistributes connected or has a network statement",
                    lambda output: (
                        bool(re.search(r"^router bgp \d+ vrf ", output, re.M))
                        and not any(
                            re.search(
                                r"^ +(redistribute connected|network )", block, re.M
                            )
                            for block in re.findall(
                                r"^router bgp [^\n]+\n(?: +[^\n]*\n)*", output, re.M
                            )
                        )
                    ),
                ),
                evidence=True,
            ),
        ],
    )


def oracle_bgp_peers(net_env, host: str) -> list[str]:
    """Include logical BGP peers when sessions run over overlay interfaces."""
    declared = getattr(net_env, "bgp_import_peers", lambda: ())()
    local = [peer for peer in declared if peer.node == host]
    remote = {
        peer.node
        for peer in declared
        if peer.node != host
        and any(
            peer.local_asn == target.remote_asn and peer.remote_asn == target.local_asn
            for target in local
        )
    }
    peers = sorted(remote) if remote else bgp_peers(net_env, host)
    identities = getattr(net_env, "machine_identities", {})
    return [
        peer
        for peer in peers
        if not (
            (identity := identities.get(peer)) is not None
            and "static_routing" in identity.capabilities
            and "bgp" not in identity.capabilities
        )
    ]


def oracle_bgp_config(output: str) -> bool:
    """Require a recognizable neighbor before checking absent settings."""
    return bool(
        re.search(r"^\s*neighbor \S+ (?:remote-as|interface)", output, re.M)
        or re.search(r"^ neighbor \S+\n\s+remote-as ", output, re.M)
        or re.search(r"^peer=\S+ md5=(?:true|false)\s*$", output, re.M)
        or re.search(
            r"^set / network-instance default protocols bgp neighbor \S+ peer-group ",
            output,
            re.M,
        )
    )
