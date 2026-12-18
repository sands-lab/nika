"""Attach and configure telemetry on a Containerlab topology.

The collector joins the existing lab management network so gNMI scrapes work.
sFlow cannot use that network, so when ``netflow`` is on, each SR Linux node
gets one extra ethernet in an ip-vrf toward the collector. Those links are not
scenario topology. SONiC routers export over the management network; their
flow probes run in a helper node that shares the router's network namespace.

Linux nodes that ``prometheus.exports_node_metrics`` selects run node_exporter.
A node on the Containerlab management network exports over its ``eth0``; a
node without one (``network-mode: none``) gets a link to the collector whose
interface sits in a management VRF, as on Kathara. PingMesh uses the same link.
"""

from __future__ import annotations

import ipaddress
import json
import posixpath
import re
import shlex
import shutil
from collections.abc import Collection
from pathlib import Path
from typing import Any

import yaml

from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.runtime.spec import NodeRole
from nika.telemetry import (
    CONFIG_DIR,
    DEVICE_EXEC_WORKERS,
    NETFLOW,
    PROMETHEUS,
    PINGMESH,
    SYSLOG,
    TELEMETRY_SUBNET,
)
from nika.telemetry import management, netflow, prometheus, sonic, srl, syslog, pingmesh
from nika.telemetry.management import SCRIPT, TELEMETRY_COLLECTOR, address_plan
from nika.utils.parallel import bounded_parallel_map

_E1 = re.compile(r"^e1-(\d+)$")
SRL_EXPORTER = f"{CONFIG_DIR}/srl_exporter.py"
SRL_EXPORTER_PORT = 9100
_SRL_KINDS = frozenset({"nokia_srlinux", "srl_nokia", "srl"})
# Containerlab connects every node that has a management network on eth0.
CLAB_MGMT_IFACE = "eth0"
IPFIX_DIR = f"{netflow.FLOW_DIR}/ipfix"


def used_e1_ports(name: str, links: list[dict[str, Any]]) -> set[int]:
    used: set[int] = set()
    prefix = f"{name}:"
    for link in links:
        for endpoint in link.get("endpoints") or []:
            if not isinstance(endpoint, str) or not endpoint.startswith(prefix):
                continue
            match = _E1.match(endpoint.split(":", 1)[1])
            if match:
                used.add(int(match.group(1)))
    return used


def next_e1_port(name: str, links: list[dict[str, Any]]) -> int:
    used = used_e1_ports(name, links)
    return max(used, default=0) + 1


def _next_mgmt_ip(
    network: ipaddress.IPv4Network | ipaddress.IPv6Network, used: set[str]
) -> str:
    gateway = str(network[1])
    for host in network.hosts():
        ip = str(host)
        if ip == gateway or ip in used:
            continue
        return ip
    raise ValueError(f"Telemetry collector has no free address in {network}")


def _linux_kind(topology: dict[str, Any], cfg: dict[str, Any] | None) -> bool:
    """Whether a node is ``kind: linux``, set on the node or in topology defaults."""
    defaults = topology.get("defaults") or {}
    return str((cfg or {}).get("kind") or defaults.get("kind") or "linux") == "linux"


def _srl_node_names(nodes: dict[str, Any]) -> list[str]:
    names = []
    for name, cfg in nodes.items():
        if name == TELEMETRY_COLLECTOR:
            continue
        kind = str((cfg or {}).get("kind") or "")
        if kind in _SRL_KINDS or kind.endswith("srlinux"):
            names.append(name)
    return sorted(names)


def inject_collector(
    doc: dict[str, Any],
    kinds: tuple[str, ...],
    *,
    gnmic: str | None,
    node_metrics: Collection[str] | None = None,
) -> dict[str, Any]:
    """Add the collector (and sFlow links when ``netflow`` is requested) to ``doc``.

    ``node_metrics`` names the nodes Prometheus may scrape; ``None`` means all.
    """
    topology = doc.setdefault("topology", {})
    nodes = topology.setdefault("nodes", {})
    links = topology.setdefault("links", [])
    mgmt = doc.setdefault("mgmt", {})
    mgmt_subnet = ipaddress.ip_network(str(mgmt.get("ipv4-subnet") or "172.100.0.0/24"))
    used_v4 = {
        str(cfg.get("mgmt-ipv4"))
        for cfg in nodes.values()
        if isinstance(cfg, dict) and cfg.get("mgmt-ipv4")
    }
    collector_mgmt_ip = _next_mgmt_ip(mgmt_subnet, used_v4)
    node_cfg: dict[str, Any] = {
        "kind": "linux",
        "image": nika_image("telemetry-collector"),
        "mgmt-ipv4": collector_mgmt_ip,
        "memory": "1G",
    }
    if mgmt.get("ipv6-subnet"):
        mgmt_v6 = ipaddress.ip_network(str(mgmt["ipv6-subnet"]))
        used_v6 = {
            str(cfg.get("mgmt-ipv6"))
            for cfg in nodes.values()
            if isinstance(cfg, dict) and cfg.get("mgmt-ipv6")
        }
        node_cfg["mgmt-ipv6"] = _next_mgmt_ip(mgmt_v6, used_v6)
    if PINGMESH in kinds:
        from nika.telemetry.pingmesh_targets import BUDGET_DIR

        node_cfg.setdefault("binds", []).append(
            f"{pingmesh.host_budget_directory()}:{BUDGET_DIR}:rw"
        )
    if gnmic:
        node_cfg.setdefault("binds", []).append(
            f"{Path(gnmic).resolve()}:/usr/local/bin/gnmic:ro"
        )
    nodes[TELEMETRY_COLLECTOR] = node_cfg

    def applies(name: str) -> list[str]:
        return [
            kind
            for kind in kinds
            if kind != PROMETHEUS or node_metrics is None or name in node_metrics
        ]

    srl_names = _srl_node_names(nodes)
    isolated_hosts = sorted(
        name
        for name, cfg in nodes.items()
        if _linux_kind(topology, cfg)
        and cfg.get("network-mode") == "none"
        and name != TELEMETRY_COLLECTOR
        and {PINGMESH, PROMETHEUS} & set(applies(name))
    )
    devices: dict[str, Any] = {}
    collector_ifaces: list[str] = []
    flow_collector = ""
    flow_prefixlen = 0
    flow_addresses: dict[str, str] = {}
    flow_names = srl_names if NETFLOW in kinds else []
    if flow_names or isolated_hosts:
        flow_collector, flow_prefixlen, flow_addresses = address_plan(
            TELEMETRY_SUBNET, [*flow_names, *isolated_hosts]
        )
        eth_index = 1
        for name in flow_names:
            e1 = next_e1_port(name, links)
            collector_iface = f"eth{eth_index}"
            links.append(
                {
                    "endpoints": [
                        f"{name}:{srl.clab_e1(e1)}",
                        f"{TELEMETRY_COLLECTOR}:{collector_iface}",
                    ]
                }
            )
            collector_ifaces.append(collector_iface)
            devices[name] = {
                "kind": "nokia_srlinux",
                "mgmt_ip": str(nodes[name].get("mgmt-ipv4") or ""),
                "srl_e1": e1,
                "data_e1": sorted(used_e1_ports(name, links) - {e1}),
                "collector_iface": collector_iface,
            }
            eth_index += 1
        for name in isolated_hosts:
            used = [
                int(match[1])
                for link in links
                for endpoint in link.get("endpoints", [])
                if (match := re.fullmatch(rf"{re.escape(name)}:eth(\d+)", endpoint))
            ]
            iface = f"eth{max(used, default=-1) + 1}"
            collector_iface = f"eth{eth_index}"
            links.append(
                {
                    "endpoints": [
                        f"{name}:{iface}",
                        f"{TELEMETRY_COLLECTOR}:{collector_iface}",
                    ]
                }
            )
            collector_ifaces.append(collector_iface)
            devices[name] = {
                "kind": "linux",
                "mgmt_ip": flow_addresses[name],
                "mgmt_iface": iface,
                "srl_e1": None,
                "data_e1": [],
                "collector_iface": collector_iface,
                "kinds": applies(name),
            }
            eth_index += 1
    for name in sorted(nodes):
        cfg = nodes[name] or {}
        if name == TELEMETRY_COLLECTOR or not sonic.is_sonic_kind(
            str(cfg.get("kind") or "")
        ):
            continue
        probe = ""
        if NETFLOW in kinds:
            probe = sonic.flow_probe_name(name)
            nodes[probe] = sonic.flow_probe_node(name)
        devices[name] = {
            "kind": sonic.KIND,
            "mgmt_ip": str(cfg.get("mgmt-ipv4") or ""),
            "srl_e1": None,
            "data_e1": [],
            "collector_iface": "",
            "flow_probe": probe,
            "data_ports": sonic.data_ports(name, links),
            # Flow records name SONiC ports; topology peers use container interfaces.
            "interface_aliases": sonic.port_aliases(name, links),
        }
    for name in srl_names:
        devices.setdefault(
            name,
            {
                "kind": "nokia_srlinux",
                "mgmt_ip": str(nodes[name].get("mgmt-ipv4") or ""),
                "srl_e1": None,
                "data_e1": sorted(used_e1_ports(name, links)),
                "collector_iface": "",
            },
        )
    probes = {device.get("flow_probe") for device in devices.values()}
    for name, cfg in nodes.items():
        if name == TELEMETRY_COLLECTOR or name in devices or name in probes:
            continue
        devices[name] = {
            "kind": "linux"
            if _linux_kind(topology, cfg)
            else str((cfg or {}).get("kind") or ""),
            "mgmt_ip": str((cfg or {}).get("mgmt-ipv4") or ""),
            "srl_e1": None,
            "data_e1": [],
            "collector_iface": "",
            "kinds": applies(name),
        }
        if devices[name]["kind"] == "linux" and devices[name]["mgmt_ip"]:
            devices[name]["mgmt_net_iface"] = CLAB_MGMT_IFACE
    return {
        "backend": "containerlab",
        "collector": TELEMETRY_COLLECTOR,
        "switch": "",
        "subnet": TELEMETRY_SUBNET,
        "mgmt_subnet": str(mgmt_subnet),
        "collector_mgmt_ip": collector_mgmt_ip,
        "collector_flow_ip": flow_collector,
        "flow_prefixlen": flow_prefixlen,
        "flow_addresses": flow_addresses,
        "collector_ifaces": collector_ifaces,
        "devices": devices,
        "addresses": {},
        "kinds": {kind: {"versions": {}} for kind in kinds},
    }


def attach(net_env: Any, kinds: tuple[str, ...]) -> dict[str, Any]:
    """Write the collector into the rendered clab topology before deploy."""
    from nika.utils.dependencies import require_gnmic

    require_gnmic()
    path = Path(net_env.topology_file)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"Invalid Containerlab topology at {path}")
    peers = netflow.topology_peers(net_env)
    probe_plan = pingmesh.topology_plan(net_env)
    node_metrics = {
        name
        for name in (doc.get("topology") or {}).get("nodes") or {}
        if prometheus.exports_node_metrics(net_env.machine_identities.get(name))
    }
    plan = inject_collector(
        doc, kinds, gnmic=shutil.which("gnmic"), node_metrics=node_metrics
    )
    plan["link_peers"] = peers
    plan["probe_plan"] = probe_plan
    path.write_text(
        yaml.safe_dump(doc, sort_keys=False, default_flow_style=False),
        encoding="utf-8",
    )
    net_env.declare_machine(
        TELEMETRY_COLLECTOR,
        role=NodeRole.INFRASTRUCTURE,
        capabilities=("linux", *kinds),
    )
    for device in plan["devices"].values():
        if device.get("flow_probe"):
            net_env.declare_machine(
                device["flow_probe"],
                role=NodeRole.INFRASTRUCTURE,
                capabilities=("linux", NETFLOW),
            )
    return plan


def configure(runtime: Any, plan: dict[str, Any]) -> dict[str, Any]:
    """Enable exporters on the SR Linux, SONiC, and Linux nodes that support them."""
    kinds = sorted(plan["kinds"])
    pairs = [
        (name, kind)
        for name, device in sorted(plan["devices"].items())
        for kind in kinds
        if kind in device.get("kinds", kinds)
    ]
    found = bounded_parallel_map(
        lambda pair: _probe(runtime, plan["devices"][pair[0]], pair[0], pair[1]),
        pairs,
        max_workers=DEVICE_EXEC_WORKERS,
    )
    versions: dict[str, dict[str, str]] = {kind: {} for kind in kinds}
    for (name, kind), version in zip(pairs, found, strict=True):
        if version:
            versions[kind][name] = version
    probe_plan = plan.get("probe_plan", {})
    probe_endpoints = {}
    if PINGMESH in kinds:
        _supply_missing_probers(runtime, plan, versions[PINGMESH])
        for name in list(versions[PINGMESH]):
            endpoint = probe_plan.get("endpoints", {}).get(name)
            address = (
                pingmesh.endpoint_address(runtime, name, endpoint["interfaces"])
                if endpoint
                else None
            )
            if address:
                probe_endpoints[name] = {
                    **endpoint,
                    "address": address,
                    "management": plan["devices"][name]["mgmt_ip"],
                }
            else:
                del versions[PINGMESH][name]
    node_versions = {
        name: version
        for name, version in versions.get(PROMETHEUS, {}).items()
        if plan["devices"][name].get("kind") == "linux"
    }
    _start_linux(runtime, plan, probe_endpoints, node_versions)
    flow_addresses = dict(plan.get("flow_addresses") or {})
    addresses = {
        name: flow_addresses.get(name)
        or str(plan["devices"][name].get("mgmt_ip") or "")
        for names in versions.values()
        for name in names
    }
    collector_flow = str(plan.get("collector_flow_ip") or "")
    collector_mgmt = str(plan.get("collector_mgmt_ip") or "")
    prefixlen = int(plan.get("flow_prefixlen") or 16)

    def is_sonic(name: str) -> bool:
        return sonic.is_sonic_kind(str(plan["devices"][name].get("kind") or ""))

    sonic_versions = {
        kind: {name: v for name, v in versions[kind].items() if is_sonic(name)}
        for kind in kinds
    }
    if NETFLOW in versions:
        for name in versions[NETFLOW]:
            device = plan["devices"][name]
            e1 = device.get("srl_e1")
            if not e1:
                continue
            source = addresses[name]
            srl.enable_sflow(
                mgmt_ip=str(device["mgmt_ip"]),
                collector=collector_flow,
                source=source,
                telemetry_e1=int(e1),
                data_e1=[int(item) for item in device.get("data_e1") or []],
                prefix=f"{source}/{prefixlen}",
            )
    if SYSLOG in versions:
        for name in versions[SYSLOG]:
            device = plan["devices"][name]
            mgmt_ip = str(device.get("mgmt_ip") or "")
            if collector_mgmt and mgmt_ip and not is_sonic(name):
                srl.enable_syslog(mgmt_ip=mgmt_ip, collector=collector_mgmt)
    _start_sonic(runtime, plan, sonic_versions, addresses)

    files: dict[str, str] = {}
    lines: list[str] = []
    if plan.get("collector_ifaces"):
        lines += _collector_network_lines(
            plan["collector_ifaces"], collector_flow, prefixlen
        )
    hidden = ",".join(
        srl.yang_ethernet(int(plan["devices"][name]["srl_e1"]))
        for name, device in plan["devices"].items()
        if device.get("srl_e1")
    )
    if NETFLOW in kinds:
        files.update(
            netflow.collector_files(
                {name: addresses[name] for name in versions.get(NETFLOW, {})}
            )
        )
        if any(device.get("srl_e1") for device in plan["devices"].values()):
            lines += _sflow_collector_lines(collector_flow)
        if sonic_versions[NETFLOW]:
            lines += _ipfix_collector_lines()
    if PROMETHEUS in kinds:
        mgmt_targets = {
            name: str(plan["devices"][name]["mgmt_ip"])
            for name in versions.get(PROMETHEUS, {})
            if not is_sonic(name) and name not in node_versions
        }
        sonic_targets = {
            name: str(plan["devices"][name]["mgmt_ip"])
            for name in sonic_versions[PROMETHEUS]
        }
        node_targets = {name: addresses[name] for name in node_versions}
        files.update(
            _prometheus_config(bool(mgmt_targets), sonic_targets, node_targets)
        )
        lines += prometheus.collector_lines()
        if mgmt_targets:
            files[SRL_EXPORTER] = srl.exporter_script()
            lines.append(
                "(while true; do "
                f"SRL_GNMI_USER={shlex.quote(srl.SRL_GNMI_USER)} "
                f"SRL_GNMI_PASSWORD={shlex.quote(srl.SRL_GNMI_PASSWORD)} "
                f"python3 {SRL_EXPORTER} 127.0.0.1 {SRL_EXPORTER_PORT} "
                f"{shlex.quote(json.dumps(mgmt_targets, separators=(',', ':')))} "
                f"{shlex.quote(hidden)}; sleep 1; done) &"
            )
    if SYSLOG in kinds:
        syslog_targets = {
            name: str(plan["devices"][name]["mgmt_ip"])
            for name in versions.get(SYSLOG, {})
        }
        files.update(
            syslog.collector_files(syslog_targets, versions=versions.get(SYSLOG))
        )
        lines += syslog.collector_lines(syslog_targets, versions=versions.get(SYSLOG))
    if NETFLOW in kinds:
        netflow.add_metrics(
            files,
            lines,
            netflow.snapshot_inventory(runtime, plan, versions[NETFLOW], addresses),
        )
    if PINGMESH in kinds:
        files.update(
            pingmesh.collector_files(
                probe_endpoints,
                probe_plan.get("isolation_partitions", []),
                probe_plan.get("endpoints", {}),
            )
        )
        config = json.loads(
            files.get(
                prometheus.PROMETHEUS_CONFIG,
                '{"global":{"scrape_interval":"15s"},"scrape_configs":[]}',
            )
        )
        config["scrape_configs"].extend([pingmesh.scrape_job(), pingmesh.status_job()])
        files[prometheus.PROMETHEUS_CONFIG] = json.dumps(config)
        lines += pingmesh.collector_lines()
    if PROMETHEUS not in kinds and (NETFLOW in kinds or PINGMESH in kinds):
        lines += prometheus.collector_lines()
    _run(runtime, plan["collector"], files, lines)
    return {
        **plan,
        "addresses": addresses,
        "kinds": {kind: {"versions": versions[kind]} for kind in kinds},
    }


def _supply_missing_probers(runtime: Any, plan: dict, versions: dict[str, str]) -> None:
    """Use the collector's tools on Linux stubs with an older base image."""
    archives = {}
    for name in plan.get("probe_plan", {}).get("endpoints", {}):
        if name in versions or plan["devices"].get(name, {}).get("kind") != "linux":
            continue
        host = runtime.get_container(name)
        if host.attrs["Config"]["Image"] != nika_image("base"):
            continue
        # The collector derives from the same base. Transfer each tool once
        # from the collector and preserve its executable mode on the stubs.
        for path in (
            "/usr/bin/prometheus-blackbox-exporter",
            "/usr/local/lib/tcp_responder.py",
        ):
            if (
                runtime.exec(name, f"test -f {path} && echo present").strip()
                == "present"
            ):
                continue
            if path not in archives:
                collector = runtime.get_container(plan["collector"])
                chunks, _ = collector.get_archive(path)
                archives[path] = b"".join(chunks)
            host.put_archive(posixpath.dirname(path), archives[path])
        if version := pingmesh.probe(runtime, name):
            versions[name] = version


def _start_linux(
    runtime: Any,
    plan: dict[str, Any],
    probe_endpoints: dict[str, dict[str, Any]],
    node_versions: dict[str, str],
) -> None:
    """Start PingMesh and node_exporter on Linux nodes, in one script per node."""
    jobs: list[tuple[str, dict[str, str], list[str]]] = []
    for name in sorted({*probe_endpoints, *node_versions}):
        device = dict(plan["devices"][name])
        address = str(device["mgmt_ip"])
        files: dict[str, str] = {}
        lines: list[str] = []
        if device.get("mgmt_iface"):
            lines += management.setup_lines(
                mgmt_iface=device["mgmt_iface"],
                address=address,
                prefixlen=plan["flow_prefixlen"],
                collector=plan["collector_flow_ip"],
            )
        if name in probe_endpoints:
            device["probe_address"] = probe_endpoints[name]["address"]
            files.update(pingmesh.device_files(device, address, ""))
            lines += pingmesh.device_lines(device, address)
        if name in node_versions:
            version = node_versions[name]
            files.update(prometheus.device_files(device, address, "", version=version))
            lines += prometheus.device_lines(device, address, version=version)
        jobs.append((name, files, lines))
    bounded_parallel_map(
        lambda job: _run(runtime, *job), jobs, max_workers=DEVICE_EXEC_WORKERS
    )


def _start_sonic(
    runtime: Any,
    plan: dict[str, Any],
    versions: dict[str, dict[str, str]],
    addresses: dict[str, str],
) -> None:
    """Start each SONiC router's exporters, and its flow probes."""
    collector = str(plan.get("collector_mgmt_ip") or "")
    jobs: list[tuple[str, dict[str, str], list[str]]] = []
    for name in sorted({name for names in versions.values() for name in names}):
        device = plan["devices"][name]
        files: dict[str, str] = {}
        lines: list[str] = []
        if name in versions.get(SYSLOG, {}):
            files.update(sonic.syslog_files(collector))
            lines += sonic.syslog_lines(collector)
        if name in versions.get(PROMETHEUS, {}):
            files[sonic.EXPORTER] = sonic.exporter_script()
            lines += sonic.exporter_lines(addresses[name])
        if lines:
            jobs.append((name, files, lines))
        if name in versions.get(NETFLOW, {}):
            probe = {"data_ifaces": list(device.get("data_ports") or [])}
            jobs.append(
                (
                    str(device["flow_probe"]),
                    netflow.device_files(probe, addresses[name], collector),
                    netflow.device_lines(probe, addresses[name]),
                )
            )
    bounded_parallel_map(
        lambda job: _run(runtime, *job), jobs, max_workers=DEVICE_EXEC_WORKERS
    )


def running(runtime: Any, plan: dict[str, Any]) -> bool:
    """Collector services are up and every SR Linux and SONiC exporter runs."""
    kinds = plan["kinds"]
    if NETFLOW in kinds:
        targets = {name: plan["addresses"][name] for name in kinds[NETFLOW]["versions"]}
        if not _netflow_running(runtime, plan, targets):
            return False
    if PROMETHEUS in kinds:
        targets = {
            name: plan["addresses"][name] for name in kinds[PROMETHEUS]["versions"]
        }
        if not prometheus.running(runtime, plan["collector"], targets):
            return False
    if PINGMESH in kinds and not pingmesh.running(
        runtime, plan["collector"], kinds[PINGMESH]["versions"]
    ):
        return False
    if SYSLOG in kinds:
        versions = kinds[SYSLOG]["versions"]
        sonic_names = sorted(
            name for name, version in versions.items() if sonic.is_sonic(version)
        )
        targets = {
            name: plan["addresses"][name]
            for name in versions
            if name not in sonic_names
        }
        if not syslog.running(runtime, plan["collector"], targets):
            return False
        if not all(
            bounded_parallel_map(
                lambda name: sonic.syslog_enabled(runtime, name),
                sonic_names,
                max_workers=DEVICE_EXEC_WORKERS,
            )
        ):
            return False
    return True


def _probe(runtime: Any, device: dict[str, Any], name: str, kind: str) -> str | None:
    if kind == PINGMESH:
        return pingmesh.probe(runtime, name)
    if sonic.is_sonic_kind(str(device.get("kind") or "")):
        if kind == NETFLOW:
            probe = str(device.get("flow_probe") or "")
            return netflow.probe(runtime, probe) if probe else None
        return sonic.probe(runtime, name)
    if device.get("kind") == "linux":
        reachable = device.get("mgmt_iface") or device.get("mgmt_net_iface")
        if kind != PROMETHEUS or not reachable:
            return None
        return prometheus.probe(runtime, name)
    if device.get("kind") != "nokia_srlinux":
        return None
    if kind == NETFLOW:
        return netflow.probe(runtime, name)
    if kind == SYSLOG:
        return srl.probe(runtime, name)
    return prometheus.probe(runtime, name)


def _collector_network_lines(
    ifaces: list[str], address: str, prefixlen: int
) -> list[str]:
    lines = [
        "ip link add br-sflow type bridge stp_state 0 2>/dev/null || true",
    ]
    for iface in ifaces:
        lines.append(
            f"ip link set {iface} master br-sflow 2>/dev/null || true; "
            f"ip link set {iface} up"
        )
    if address:
        lines.append(f"ip addr replace {address}/{prefixlen} dev br-sflow")
        lines.append("ip link set br-sflow up")
    return lines


def _sflow_collector_lines(address: str) -> list[str]:
    bind = f"-b {address} " if address else ""
    return [
        f"mkdir -p {netflow.FLOW_DIR}",
        f"sfcapd -D -w {netflow.FLOW_DIR} -t {netflow.FLOW_ROTATE_SEC} "
        f"{bind}-p {srl.SFLOW_PORT} -P /run/sfcapd.pid",
    ]


def _ipfix_collector_lines() -> list[str]:
    # sfcapd and nfcapd name their files alike; nfdump -R reads subdirectories.
    return [
        f"mkdir -p {IPFIX_DIR}",
        f"nfcapd -D -w {IPFIX_DIR} -t {netflow.FLOW_ROTATE_SEC} "
        f"-p {netflow.IPFIX_PORT} -P /run/nfcapd.pid",
    ]


def _prometheus_config(
    srl_job: bool, sonic_targets: dict[str, str], node_targets: dict[str, str]
) -> dict[str, str]:
    jobs: list[dict[str, Any]] = []
    if srl_job:
        jobs.append(
            {
                "job_name": "srl",
                "scrape_timeout": "14s",
                "static_configs": [{"targets": [f"127.0.0.1:{SRL_EXPORTER_PORT}"]}],
            }
        )
    if sonic_targets:
        jobs.append(
            {
                "job_name": "sonic",
                "static_configs": [
                    {
                        "targets": [f"{ip}:{sonic.EXPORTER_PORT}"],
                        "labels": {"node": name},
                    }
                    for name, ip in sorted(sonic_targets.items())
                ],
            }
        )
    if node_targets:
        jobs.append(prometheus.node_job(node_targets))
    config = {"global": {"scrape_interval": "15s"}, "scrape_configs": jobs}
    return {prometheus.PROMETHEUS_CONFIG: json.dumps(config, indent=1) + "\n"}


def _netflow_running(
    runtime: Any, plan: dict[str, Any], targets: dict[str, str]
) -> bool:
    from nika.net_env.verify import process_running

    collector = plan["collector"]
    if not netflow.metrics_running(runtime, collector):
        return False
    probes = {
        name: str(plan["devices"][name]["flow_probe"])
        for name in targets
        if plan["devices"][name].get("flow_probe")
    }
    if any(
        device.get("srl_e1") for device in plan["devices"].values()
    ) and not process_running(runtime, collector, "sfcapd"):
        return False
    if probes and not process_running(runtime, collector, "nfcapd"):
        return False

    def exporting(name: str) -> bool:
        if name in probes:
            return process_running(runtime, probes[name], "pmacctd")
        return srl.sflow_enabled(runtime, name)

    return all(
        bounded_parallel_map(
            exporting, sorted(targets), max_workers=DEVICE_EXEC_WORKERS
        )
    )


def _run(runtime: Any, name: str, files: dict[str, str], lines: list[str]) -> None:
    dirs = sorted({CONFIG_DIR, *(posixpath.dirname(path) for path in files if path)})
    runtime.exec(name, f"mkdir -p {' '.join(dirs)}")
    for path, content in files.items():
        runtime.write_file(name, path, content)
    runtime.write_file(name, SCRIPT, "\n".join(["#!/bin/sh", *lines, "wait", ""]))
    runtime.exec(name, f"nohup sh {SCRIPT} >{management.LOG} 2>&1 &")
