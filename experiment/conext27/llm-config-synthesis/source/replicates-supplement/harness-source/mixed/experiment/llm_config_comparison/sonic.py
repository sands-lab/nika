"""Use the pinned NIKA SONiC renderer with per-router FRR candidates."""

import re
from concurrent.futures import ThreadPoolExecutor

from .srl import link_inventory


def topology(env):
    from nika.net_env.utils.sonic.common import container_iface

    nodes = {
        name: {
            "platform": "sonic",
            "output_file": f"{name}.conf",
            "install_path": "/etc/frr/frr.conf",
            "port_mapping": {container_iface(port): port for port in router.ports},
            "design_interface_mapping": {
                design: port for port, design in router.design_names.items()
            },
            "addresses": [
                {"address": address, "interface": interface}
                for interface, addresses in router.addresses.items()
                for address in addresses
            ],
            "port_mtu": dict(router.ports),
        }
        for name, router in env.sonic_routers.items()
    }
    links = link_inventory(env)
    for endpoints in links.values():
        for name, _ in endpoints:
            nodes.setdefault(name, {"platform": "linux"})
    return nodes, links


def candidate_configs(env):
    return {name: r.frr_conf for name, r in env.sonic_routers.items()}


def stage_files(env, output):
    fixtures = output / "fixed-config-db"
    fixtures.mkdir(exist_ok=True)
    for name, content in env._rq1_sonic_configs.items():
        directory = env.runtime_workdir / "configs" / name
        (directory / "frr.conf").write_text(content)
        (fixtures / f"{name}.json").write_bytes(
            (directory / "config_db.json").read_bytes()
        )


def startup(env, output):
    from nika.net_env.utils.sonic.common import BOOT_SERVICES

    failure = None
    try:
        env.deploy()
    except RuntimeError as exc:
        failure = exc
    runtime = env._build_runtime()
    routers = env.sonic_routers

    def inspect(name):
        services = (*BOOT_SERVICES, *routers[name].daemons)
        try:
            details = runtime.exec(
                name,
                "supervisorctl status "
                + " ".join(services)
                + "; cat /tmp/frr-boot.log",
                timeout=20,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            details = str(exc)
        (output / f"boot-{name}.log").write_text(details)
        running = set(re.findall(r"(?m)^(\S+)\s+RUNNING\b", details))
        rejected = re.search(
            r"(?im)unknown command|ambiguous command|failed to apply|"
            r"configuration failed|invalid input|syntax error|can't find daemon|"
            r"no such file or directory",
            details,
        )
        if rejected or not set(services) <= running:
            return name, details.strip() or "SONiC startup produced no service receipt."
        if failure is not None:
            prefix = f"{name}: "
            if match := re.search(rf"(?m)^{re.escape(prefix)}.*$", str(failure)):
                return name, match[0]
        return name, None

    with ThreadPoolExecutor(max_workers=8) as executor:
        errors = {
            name: error for name, error in executor.map(inspect, routers) if error
        }
    if failure is not None and not errors:
        raise failure
    if failure is not None:
        (output / "containerlab-setup.log").write_text(str(failure))
    return not errors, errors, len(routers) - len(errors)


def set_interface(runtime, node, interface, state):
    from nika.net_env.utils.sonic.common import sonic_port

    port = sonic_port(interface)
    action = {"up": "startup", "down": "shutdown"}[state]
    reply = runtime.exec(
        node, f"config interface {action} {port} && echo RQ1_LINK_OK", timeout=30
    )
    if "RQ1_LINK_OK" not in reply.splitlines():
        raise RuntimeError(f"SONiC link operation {node}/{port}: {reply}")


def bind_runtime_contract(contract, interfaces):
    def bind(intent):
        adjacency = intent.adjacency
        if adjacency is None or adjacency.protocol != "isis":
            return intent
        ports = {}
        for side in ("local", "remote"):
            key = f"{side}_interface"
            if (port := getattr(adjacency, key)) is not None:
                node = getattr(adjacency, f"{side}_node")
                ports[key] = interfaces[node].get(port, port)
        return intent.model_copy(
            update={"adjacency": adjacency.model_copy(update=ports)}
        )

    return contract.model_copy(update={"intents": tuple(map(bind, contract.intents))})


def image_references():
    from nika.net_env.isp.containerlab.lab import LINUX_IMAGE
    from nika.net_env.utils.sonic.common import IMAGE

    return IMAGE, LINUX_IMAGE
