from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from nika.net_env.contract import ValidationContract
from nika.net_env.routing.igp.ifaces import plan_iface_name
from nika.net_env.routing.igp.models import EdgeAttachment, RoutingPlan
from nika.validation.base import ValidationSnapshot
from nika.validation.batfish.isis import _native_interface, project_frr_isis
from nika.validation.batfish.rpki import RPKI_MODEL, project_router_rpki

SNAPSHOT_DIRNAME = "batfish-snapshot"
SNAPSHOT_METADATA_FILENAME = "batfish-snapshot-metadata.json"


def prepare_snapshot(root: str | Path) -> Path:
    """Replace this export's generated snapshot, including obsolete devices."""
    snapshot_root = Path(root) / SNAPSHOT_DIRNAME
    if snapshot_root.exists():
        shutil.rmtree(snapshot_root)
    snapshot_root.mkdir(parents=True)
    return snapshot_root


def build_plan_snapshot(
    *,
    root: str | Path,
    contract: ValidationContract,
    plan: RoutingPlan,
    traffic: EdgeAttachment,
    deployment_configs: dict[str, str],
    rpki_env=None,
    expected_ospf_router_ids: dict[str, str] | None = None,
) -> ValidationSnapshot:
    """Build a Batfish snapshot from deployed FRR, projecting RPKI with the supplied lab assertions."""
    snapshot_root = prepare_snapshot(root)
    configs_dir = snapshot_root / "configs"
    hosts_dir = snapshot_root / "hosts"
    batfish_dir = snapshot_root / "batfish"
    for directory in (configs_dir, hosts_dir, batfish_dir):
        directory.mkdir(parents=True, exist_ok=True)

    expected_devices = {node.device_name for node in plan.nodes}
    if set(deployment_configs) != expected_devices:
        raise ValueError(
            "deployment config devices do not match the routing plan: "
            f"missing={sorted(expected_devices - set(deployment_configs))}, "
            f"unknown={sorted(set(deployment_configs) - expected_devices)}"
        )

    # Batfish parses IS-IS in IOS XR syntax. Translate the actual FRR bytes
    # so a changed ASN or withdrawn origin survives the projection.
    projected = plan.igp == "isis"

    def interface(name: str) -> str:
        return _native_interface(name) if projected else name

    for device in sorted(deployment_configs):
        content = project_router_rpki(rpki_env, device, deployment_configs[device])
        snapshot_content = (
            rendered_router_config(
                device, project_frr_isis(device, content, allow_ebgp=True), "iosxr"
            )
            if projected
            else _cumulus_frr_snapshot(device, "frr version 10.5\n" + content)
        )
        (configs_dir / f"{device}.cfg").write_text(snapshot_content, encoding="utf-8")

    for host in sorted(traffic.hosts, key=lambda item: item.host_name):
        payload = {
            "hostname": host.host_name,
            "hostInterfaces": {
                host.host_iface: {
                    "name": host.host_iface,
                    "prefix": f"{host.address}/{host.prefixlen}",
                    "gateway": host.gateway,
                }
            },
        }
        _write_json(hosts_dir / f"{host.host_name}.json", payload)

    edges: list[dict[str, Any]] = []
    for link in sorted(plan.links, key=lambda item: item.link_id):
        edges.append(
            _edge(
                link.endpoint_a,
                interface(link.iface_a),
                link.endpoint_b,
                interface(link.iface_b),
            )
        )
    for edge in sorted(traffic.edge_links, key=lambda item: item.router_device):
        edges.append(
            _edge(
                edge.router_device,
                interface(edge.router_iface),
                edge.host_name,
                "eth0",
            )
        )
    _write_json(batfish_dir / "layer1_topology.json", {"edges": edges})

    snapshot_id = contract.contract_id
    metadata = {
        "contract_id": contract.contract_id,
        "topology": plan.topology_name,
        "router_count": len(plan.nodes),
        "host_count": len(traffic.hosts),
        "layer1_edge_count": len(edges),
        "snapshot_config_format": "CUMULUS_CONCATENATED",
    }
    if expected_ospf_router_ids:
        metadata["expected_ospf_router_ids"] = expected_ospf_router_ids
    if projected:
        metadata["snapshot_config_format"] = "CISCO_IOS_XR"
        metadata["scope"] = (
            "Deployed FRR IPv4 level-2 IS-IS and BGP projected to IOS XR"
        )
        metadata["interface_aliases"] = {
            node.device_name: {interface(i.name): i.name for i in node.interfaces}
            for node in plan.nodes
        }
    if getattr(rpki_env, "rpki", False):
        metadata["rpki_model"] = RPKI_MODEL
    _write_json(Path(root) / SNAPSHOT_METADATA_FILENAME, metadata)
    return ValidationSnapshot(
        snapshot_id=snapshot_id,
        path=snapshot_root,
        metadata=metadata,
    )


@contextmanager
def analysis_input(snapshot: ValidationSnapshot) -> Iterator[Path]:
    """Keep raw deployment evidence intact when importing FRR into Batfish."""
    if snapshot.metadata.get("snapshot_config_format") == "CUMULUS_CONCATENATED":
        pattern, normalize = "configs/*.cfg", normalize_frr_for_batfish
    elif snapshot.metadata.get("routing_model") == "sonic" and snapshot.metadata.get(
        "unmodeled_protocols"
    ) == ["isis"]:
        pattern, normalize = "sonic_configs/*/frr.conf", _ospf_bgp_view
    else:
        yield snapshot.path
        return
    with TemporaryDirectory(prefix="nika-batfish-") as tmp:
        root = shutil.copytree(snapshot.path, Path(tmp) / "snapshot")
        for path in root.glob(pattern):
            content = path.read_text(encoding="utf-8")
            path.write_text(normalize(content), encoding="utf-8")
        yield root


def _ospf_bgp_view(config: str) -> str:
    """Model OSPF and BGP only when a second, independent IS-IS process runs."""
    if not re.search(r"^router ospf$", config, re.M):
        raise ValueError("A mixed SONiC snapshot requires OSPF on every router")
    # Only the rendered parallel Level-2 process is outside this model. Keep
    # all other statements subject to Batfish's normal parse checks.
    config = re.sub(
        r"^router isis default\n net [0-9a-fA-F]{2}(?:\.[0-9a-fA-F]{4}){4}\.00\n is-type level-2-only\n metric-style wide\n",
        "",
        config,
        flags=re.M,
    )
    config = re.sub(
        r"^ (?:ip(?:v6)? router isis default|isis passive|isis network point-to-point)\n",
        "",
        config,
        flags=re.M,
    )
    for line in config.splitlines():
        if not line.lstrip().startswith(("!", "#")) and re.search(
            r"\bisis\b", line, re.I
        ):
            raise ValueError(f"Unsupported IS-IS dependency in OSPF model: {line!r}")
    return config


def normalize_frr_for_batfish(config: str) -> str:
    """Rewrite equivalent FRR statements into the forms Batfish parses."""
    # Batfish resolves BGP next hops recursively. Only translate FRR's
    # opt-in when the policy explicitly targets a local discard route.
    from nika.net_env.routing.bgp.frr import RTBH_NEXT_HOP_RESOLUTION

    if RTBH_NEXT_HOP_RESOLUTION in config or "set ip next-hop " in config:
        targets = set(re.findall(r"^ +set ip next-hop ([0-9.]+)$", config, re.M))
        discards = set(re.findall(r"^ip route ([0-9.]+)/32 Null0$", config, re.M))
        command = f"\n{RTBH_NEXT_HOP_RESOLUTION}\n"
        marker = "\n! nika: recursive-ebgp-discard\n"
        if targets & discards and command not in config and marker not in config:
            raise ValueError("A discard next hop requires recursive eBGP resolution")
        if (command in config or marker in config) and (
            not targets or not targets <= discards
        ):
            raise ValueError("Recursive eBGP next hops require explicit discard routes")
        config = config.replace(command, marker)
    # FRR numbers saved community-list entries, but the pinned Batfish FRR
    # grammar accepts only unnumbered entries and evaluates them in file
    # order. Drop the numbers only where file order is the evaluation order.
    last_seq: dict[str, int] = {}

    def unnumbered(match: re.Match) -> str:
        kind, name, seq = match[1], match[2], int(match[3])
        if seq <= last_seq.get(name, -1):
            raise ValueError(f"Community-list {name} entries are not in sequence order")
        last_seq[name] = seq
        return f"bgp community-list {kind} {name} "

    config = re.sub(
        r"^bgp community-list (standard|expanded) (\S+) seq ([0-9]+) ",
        unnumbered,
        config,
        flags=re.M,
    )
    # FRR accepts ``address-family ipv4`` as ``address-family ipv4 unicast``.
    config = re.sub(
        r"^( +)address-family ipv4$",
        r"\1address-family ipv4 unicast",
        config,
        flags=re.M,
    )
    # FRR accepts global maximum-paths as IPv4-unicast shorthand; Batfish
    # parses its explicit address-family form. Keep the numeric limit.
    config = re.sub(
        r"^ maximum-paths ([0-9]+)$",
        r" address-family ipv4 unicast\n  maximum-paths \1\n exit-address-family",
        config,
        flags=re.MULTILINE,
    )
    # FRR documents interface-level passive and router-level
    # passive-interface as equivalent. The pinned Batfish parser supports
    # only the latter. Normalize concrete commands, never the design plan.
    # https://docs.frrouting.org/en/stable-10.2/ospfd.html
    passive, interface = {}, None
    for line in config.splitlines():
        if match := re.fullmatch(r"interface (\S+)", line):
            interface = match[1]
        elif line.strip().startswith(("ip ospf passive", "no ip ospf passive")):
            if line.strip() not in {"ip ospf passive", "no ip ospf passive"}:
                raise ValueError("Address-specific OSPF passive syntax is not covered")
            if interface is None:
                raise ValueError("OSPF passive command outside an interface")
            passive[interface] = line.strip() == "ip ospf passive"
        elif line and not line[0].isspace() and not line.startswith(("!", "#")):
            interface = None
    if passive:
        if len(re.findall(r"^router ospf$", config, re.M)) != 1 or re.search(
            r"^\s+(?:no )?passive-interface\b", config, re.M
        ):
            raise ValueError(
                "Interface passive normalization requires one OSPF process without mixed passive syntax"
            )
        config = re.sub(r"^ (?:no )?ip ospf passive\n", "", config, flags=re.M)
        config += (
            "\nrouter ospf\n"
            + "".join(
                f" passive-interface {iface}\n"
                for iface, enabled in passive.items()
                if enabled
            )
            + "!\n"
        )
    return config


def _edge(node1: str, interface1: str, node2: str, interface2: str) -> dict[str, Any]:
    return {
        "interface1": {"hostname": node1, "interfaceName": interface1},
        "interface2": {"hostname": node2, "interfaceName": interface2},
    }


def _cumulus_frr_snapshot(device: str, frr_conf: str) -> str:
    """Wrap exact FRR bytes in Batfish's standard concatenated input format."""
    return (
        f"{device}\n"
        "# This file describes the network interfaces\n"
        "auto lo\n"
        "iface lo inet loopback\n"
        "# ports.conf --\n"
        f"{frr_conf}"
    )


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def rendered_router_config(name: str, config: str, device: str, shutdown=()) -> str:
    """Return a netlab-rendered FRR or IOS XR router for Batfish's own parser.

    ``shutdown`` names the rendered interfaces disabled in the analyzed state.
    """
    if device == "iosxr":
        from nika.validation.batfish.vendor_bgp import iosxr_batfish_config

        return iosxr_batfish_config(config, shutdown)
    if device != "frr":
        raise ValueError(f"Batfish has no parser for rendered device {device}")
    for interface in shutdown:
        # netlab emits one interface stanza per module; FRR merges them.
        blocks = list(
            re.finditer(
                rf"^interface {re.escape(interface)}\n(?:[ !][^\n]*\n)*", config, re.M
            )
        )
        if not blocks:
            raise ValueError(f"Unknown FRR shutdown interface {interface}")
        for index, block in reversed(list(enumerate(blocks))):
            header, _, body = block[0].partition("\n")
            body = body.replace(" no shutdown\n", "")
            if index == 0:
                body = " shutdown\n" + body
            config = (
                config[: block.start()] + f"{header}\n{body}" + config[block.end() :]
            )
    return _cumulus_frr_snapshot(
        name,
        "frr version 10.5\nfrr defaults traditional\n"
        + normalize_frr_for_batfish(config),
    )


def build_plan_render_snapshot(env, contract, root, *, configs, device, shutdown=()):
    """Snapshot a planned design rendered by netlab for a parser Batfish supports.

    Routers come from the rendering; hosts, attachments and physical links come
    from the routing plan, the same inputs netlab compiled.
    """
    from collections import defaultdict

    from nika.platforms.iosxr.common import iosxr_interface

    plan, traffic = env.plan, env.traffic
    if set(configs) != {node.device_name for node in plan.nodes}:
        raise ValueError("The design rendering must cover every planned router")

    def rendered(name: str) -> str:
        return iosxr_interface(name) if device == "iosxr" else name

    snapshot_root = prepare_snapshot(root)
    for directory in ("configs", "hosts", "batfish"):
        (snapshot_root / directory).mkdir(parents=True, exist_ok=True)
    disabled = defaultdict(list)
    for node, interface in shutdown:
        if node not in configs:
            raise ValueError("Rendered incidents may disable router interfaces only")
        disabled[node].append(rendered(plan_iface_name(interface)))
    for node, config in sorted(configs.items()):
        (snapshot_root / "configs" / f"{node}.cfg").write_text(
            rendered_router_config(node, config, device, disabled[node])
        )
    for host in sorted(traffic.hosts, key=lambda item: item.host_name):
        _write_json(
            snapshot_root / "hosts" / f"{host.host_name}.json",
            {
                "hostname": host.host_name,
                "hostInterfaces": {
                    host.host_iface: {
                        "name": host.host_iface,
                        "prefix": f"{host.address}/{host.prefixlen}",
                        "gateway": host.gateway,
                    }
                },
            },
        )
    edges = [
        _edge(
            link.endpoint_a,
            rendered(link.iface_a),
            link.endpoint_b,
            rendered(link.iface_b),
        )
        for link in sorted(plan.links, key=lambda item: item.link_id)
    ]
    edges += [
        _edge(
            edge.router_device,
            rendered(plan_iface_name(edge.router_iface)),
            edge.host_name,
            "eth0",
        )
        for edge in sorted(traffic.edge_links, key=lambda item: item.router_device)
    ]
    _write_json(snapshot_root / "batfish" / "layer1_topology.json", {"edges": edges})
    metadata = {
        "routing_model": f"{env.device_profile}-isp",
        "native_config_analysis": False,
        "design_rendering": device,
        "scope": "The ISP routing design rendered by netlab as "
        + ("IOS XR" if device == "iosxr" else "FRR")
        + "; native configuration syntax is checked only by native execution",
    }
    if device == "iosxr":
        metadata["interface_aliases"] = {
            node.device_name: {rendered(i.name): i.name for i in node.interfaces}
            for node in plan.nodes
        }
    return ValidationSnapshot(
        snapshot_id=contract.contract_id, path=snapshot_root, metadata=metadata
    )


def build_lab_render_snapshot(env, contract, root, *, configs, shutdown=()):
    """Snapshot a small BGP design rendered by netlab as FRR.

    Routers come from the rendering under their ``ethN`` names. Kathara labs
    add their Linux hosts from the concrete startup commands.
    """
    from collections import defaultdict

    from nika.validation.batfish.kathara import (
        startup_addresses,
        startup_static_routes,
    )

    snapshot_root = prepare_snapshot(root)
    for directory in ("configs", "batfish"):
        (snapshot_root / directory).mkdir(parents=True, exist_ok=True)
    disabled = defaultdict(list)
    for node, interface in shutdown:
        disabled[node].append(plan_iface_name(interface))
    for node, config in sorted(configs.items()):
        (snapshot_root / "configs" / f"{node}.cfg").write_text(
            rendered_router_config(node, config, "frr", disabled[node])
        )
    edges = []
    if env.backend == "kathara":
        for node in sorted(set(env.lab.machines) - set(configs)):
            path = f"{node}.startup"
            startup = env.lab.fs.readtext(path) if env.lab.fs.exists(path) else ""
            addresses = startup_addresses(startup)
            if not addresses:
                continue
            lines = [f"hostname {node}"]
            for address, interface in addresses:
                lines += [f"interface {interface}", f" ip address {address}"]
                if interface in disabled[node]:
                    lines.append(" shutdown")
                lines.append("!")
            lines += [f"ip route {p} {g}" for p, g in startup_static_routes(startup)]
            (snapshot_root / "configs" / f"{node}.cfg").write_text(
                _cumulus_frr_snapshot(
                    node,
                    "frr version 10.5\nfrr defaults traditional\n"
                    + "\n".join(lines)
                    + "\n",
                )
            )
        nodes = {p.stem for p in (snapshot_root / "configs").glob("*.cfg")}
        for link in env.lab.links.values():
            endpoints = [
                (n, f"eth{i}")
                for n in link.machines
                if n in nodes
                for i, interface in env.lab.machines[n].interfaces.items()
                if interface.link.name == link.name
            ]
            if len(endpoints) == 2:
                edges.append(_edge(*endpoints[0], *endpoints[1]))
    else:
        for link in env.get_lab_spec().links:
            a, b = (endpoint.split(":") for endpoint in link.endpoints)
            if a[0] in configs and b[0] in configs:
                edges.append(
                    _edge(a[0], plan_iface_name(a[1]), b[0], plan_iface_name(b[1]))
                )
    _write_json(snapshot_root / "batfish" / "layer1_topology.json", {"edges": edges})
    return ValidationSnapshot(
        snapshot_id=contract.contract_id,
        path=snapshot_root,
        metadata={
            "native_config_analysis": False,
            "design_rendering": "frr",
            "scope": "The BGP design rendered by netlab as FRR; native "
            "configuration syntax is checked only by native execution",
        },
    )
