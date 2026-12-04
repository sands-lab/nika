"""Bind the SR Linux comparison to the registered Containerlab ISP environment."""

import re
from ipaddress import IPv4Interface

import yaml

from nika.net_env.isp.containerlab.lab import LINUX_IMAGE, SRL_IMAGE
from nika.net_env.isp.igp.ifaces import srl_e1_name, srl_ethernet_name
from nika.net_env.synthesis.srl_updates import srl_config_document


def link_inventory(env):
    if not hasattr(env, "plan"):
        return {
            endpoints[0]: [endpoint.split(":", 1) for endpoint in endpoints]
            for endpoints in env.get_topology()
        }
    return {
        link["endpoints"][0]: [endpoint.split(":", 1) for endpoint in link["endpoints"]]
        for link in env._build_clab_document(lab_name="rq1-prompt")["topology"]["links"]
    }


def topology(env):
    if not hasattr(env, "plan"):
        return clos_topology(env)
    bgp = (
        {node.device_name: node for node in env.bgp_plan.nodes} if env.bgp_plan else {}
    )
    nodes = {}
    for node in env.plan.nodes:
        addresses = [
            {"address": str(IPv4Interface(node.loopback)), "interface": "system0.0"}
        ]
        addresses.extend(
            {
                "address": f"{interface.address}/{interface.prefixlen}",
                "interface": f"{srl_ethernet_name(interface.name)}.0",
                **({"ip_mtu": interface.mtu} if interface.mtu is not None else {}),
            }
            for interface in node.interfaces
        )
        if node.device_name in bgp:
            addresses.extend(
                {
                    "address": f"{prefix.ping_address}/{prefix.prefix.rsplit('/', 1)[1]}",
                    "interface": f"lo0.{index}",
                }
                for index, prefix in enumerate(
                    bgp[node.device_name].originated, start=1
                )
            )
        nodes[node.device_name] = {
            "platform": "nokia_srlinux",
            "output_file": f"{node.device_name}.conf",
            "install_path": "gNMI update / (YAML serialized JSON-IETF)",
            "port_mapping": {
                srl_e1_name(i.name): srl_ethernet_name(i.name) for i in node.interfaces
            },
            "addresses": addresses,
        }
    nodes.update({host.host_name: {"platform": "linux"} for host in env.traffic.hosts})
    return nodes, link_inventory(env)


def clos_topology(env):
    nodes = {
        router: {
            "platform": "nokia_srlinux",
            "output_file": f"{router}.conf",
            "install_path": "gNMI update / (YAML serialized JSON-IETF)",
            "addresses": [],
            "rack_access_ports": [
                env._interface(port.name)
                for port in env.model.ports[router]
                if port.role == "host"
            ],
            "port_mapping": {
                port.name: env._interface(port.name) for port in env.model.ports[router]
            },
        }
        for router in env.routers
    }
    for link in env.netlab_render_input()["links"]:
        for interface in link["interfaces"]:
            name = interface["ifname"]
            nodes[interface["node"]]["addresses"].append(
                {"address": interface["ipv4"], "interface": f"{name}.0"}
            )
    nodes.update({host.name: {"platform": "linux"} for host in env.model.endpoints})
    return nodes, link_inventory(env)


def install_srl(env, configs):
    docs = {}
    errors = {}
    for node, config in configs.items():
        try:
            docs[node] = srl_config_document(config)
        except (yaml.YAMLError, ValueError) as exc:
            errors[node] = str(exc)
    if not errors:
        env._completed_routing_documents = docs
    return errors


def startup_srl(env, output):
    failure = None
    try:
        env.deploy()
    except RuntimeError as exc:
        failure = exc
    logfile = env.runtime_workdir / "setup.log"
    if not logfile.is_file():
        if failure is not None:
            raise failure
        raise RuntimeError("Missing SR Linux gNMI setup receipt")
    raw = logfile.read_text(errors="replace")
    (output / "containerlab-setup.log").write_text(raw)
    logs = dict(
        re.findall(
            r"^Configuring (\S+)\.\.\.\n(.*?)(?=^Configuring |\Z)", raw, re.M | re.S
        )
    )
    ok = set()
    errors = {}
    for node in (item.device_name for item in env.plan.nodes):
        details = logs.get(node, "")
        if f"Configured {node} success" in details:
            ok.add(node)
        else:
            errors[node] = (
                details.rstrip() or "No configuration commit in the setup receipt."
            )
        (output / f"boot-{node}.log").write_text(details)
    if failure is not None and not errors:
        raise failure
    return not errors, errors, len(ok)


def set_srl_interface(runtime, node, interface, status):
    if not re.fullmatch(r"e1-[1-9]\d*", interface):
        raise ValueError(f"Invalid Containerlab SR Linux link endpoint: {interface}")
    port = f"ethernet-1/{interface.removeprefix('e1-')}"
    state = {"up": "enable", "down": "disable"}[status]
    answer = runtime.srl_run_script(
        node,
        ["enter candidate", f"/interface {port} admin-state {state}", "commit now"],
    )
    if re.search(r"(?im)^.*(?:error:|failed|timeout).*", answer):
        raise RuntimeError(f"SR Linux link operation {node}/{port}: {answer}")


def image_references():
    return (SRL_IMAGE, LINUX_IMAGE)
