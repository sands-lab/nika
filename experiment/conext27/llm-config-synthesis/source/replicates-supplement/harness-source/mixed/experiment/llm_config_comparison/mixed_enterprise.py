"""Run Enterprise Site Edges and native SONiC providers on one Ethernet lab."""

from concurrent.futures import ThreadPoolExecutor
from functools import cached_property
from io import BytesIO
import re
import tarfile
import time

import yaml

from nika.config import clab_workdir
from nika.net_env.enterprise_branch.lab import EnterpriseBranch
from nika.net_env.utils.containerlab.mgmt_subnet import mgmt_ipv4_network
from nika.net_env.utils.sonic.common import (
    IMAGE,
    KIND,
    _boot_state,
    sonic_port,
)
from nika.net_env.utils.sonic.render import (
    SONIC_PREAMBLE,
    clab_kind,
    translate_frr_design,
    write_node_files,
)
from nika.validation.batfish.kathara import (
    build_kathara_snapshot,
    startup_addresses,
    startup_static_routes,
)
from nika.workflows.validation.netlab import generate_configs

from . import sonic


def container_port(interface):
    return f"eth{int(interface.removeprefix('eth')) + 1}"


def native_port(interface):
    return "Loopback0" if interface == "lo" else sonic_port(container_port(interface))


def stage_linux_files(runtime, node, machine, startup):
    archive = BytesIO()
    files = machine.fs.walk.files() if machine.fs is not None else ()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for entry, text in [
            *((path, machine.fs.readtext(path)) for path in files),
            ("/tmp/rq1-startup", startup),
        ]:
            content = text.encode()
            file = tarfile.TarInfo(entry.lstrip("/"))
            file.size = len(content)
            file.mode = 0o600 if entry.startswith("/etc/netlab/") else 0o644
            tar.addfile(file, BytesIO(content))
    if not runtime.get_container(node).put_archive("/", archive.getvalue()):
        raise RuntimeError(f"{node}: failed to stage fixed Linux startup files")


class SonicEnterprise(EnterpriseBranch):
    """Retain the published providers, Edges, hosts and point-to-point links."""

    def __init__(self, **options):
        super().__init__(device_profile=None, **options)
        self.backend = "containerlab"
        self.device_profile = "sonic"
        self.providers = tuple(self.router_roles()["provider"])

    def startup_script(self, node):
        return self.lab.fs.readtext(f"{node}.startup")

    @cached_property
    def sonic_routers(self):
        routers = {}
        for node in self.providers:
            startup = self.startup_script(node)
            interfaces = "".join(
                f"interface {interface}\n ip address {cidr}\n!\n"
                for cidr, interface in startup_addresses(startup, include_loopback=True)
            )
            routers[node] = translate_frr_design(node, interfaces, native_port)
        return routers

    def _prepare_runtime_files(self):
        self.runtime_workdir = clab_workdir(self.name)
        self.topology_file = self.runtime_workdir / "enterprise.clab.yml"
        nodes = {
            node: {"kind": KIND}
            if node in self.providers
            else {
                "kind": "linux",
                "image": machine.get_image(),
                "cmd": "sleep infinity",
                "network-mode": "none",
            }
            for node, machine in self.lab.machines.items()
        }
        links = []
        for segment in self._topology_segments():
            if len(segment) != 2:
                raise ValueError(f"Enterprise link is not point to point: {segment}")
            endpoints = []
            for endpoint in segment:
                node, port = endpoint.split(":")
                endpoints.append(
                    f"{node}:{container_port(port)}"
                    if node in self.providers
                    else endpoint
                )
            links.append({"endpoints": endpoints})
        document = {
            "name": self.name,
            "mgmt": {
                "network": f"br-{self.name}",
                "ipv4-subnet": str(mgmt_ipv4_network(self.name, len(self.providers))),
            },
            "topology": {"kinds": {KIND: clab_kind()}, "nodes": nodes, "links": links},
        }
        self.topology_file.write_text(yaml.safe_dump(document, sort_keys=False))
        for router in self.sonic_routers.values():
            write_node_files(self.runtime_workdir / "configs", router)

    def images(self):
        return {IMAGE} | {
            machine.get_image()
            for node, machine in self.lab.machines.items()
            if node not in self.providers
        }

    def deploy_candidates(self, output, boot_probe):
        runtime = self._build_runtime()
        sonic.stage_files(self, output)
        runtime.deploy()

        def setup(node):
            path = output / f"boot-{node}.log"
            if node in self.providers:
                deadline = time.monotonic() + 300
                while (state := _boot_state(runtime, node)) == "booting":
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"{node}: SONiC boot deadline")
                    time.sleep(3)
                if state != "ready":
                    path.write_text(
                        runtime.exec(
                            node,
                            "supervisorctl status; tail -25 /var/log/syslog",
                            timeout=20,
                        )
                    )
                    raise RuntimeError(f"{node}: SONiC boot {state}")
                commands = [
                    line.replace(f"dev {port} ", f"dev {container_port(port)} ", 1)
                    for line in self.startup_script(node).splitlines()
                    if (match := re.match(r"tc qdisc replace dev (eth\d+) ", line))
                    for port in [match[1]]
                ]
                if commands:
                    runtime.exec(node, "\n".join(commands), timeout=30)
                details = runtime.exec(
                    node,
                    "vtysh -b > /tmp/frr-boot.log 2>&1; rc=$?; cat /tmp/frr-boot.log; echo rc=$rc",
                    timeout=30,
                )
                path.write_text(details)
                error = re.search(
                    r"(?im)unknown command|ambiguous command|syntax error|cannot connect|failed to apply",
                    details,
                )
                return (
                    node,
                    None if "rc=0" in details.splitlines() and not error else details,
                )

            machine = self.lab.machines[node]
            stage_linux_files(runtime, node, machine, self.startup_script(node))
            reply = runtime.exec(
                node, "bash /tmp/rq1-startup; echo RQ1_SETUP_RC=$?", timeout=120
            )
            if node in self.routers:
                ready, raw, error = boot_probe(runtime, node, "/etc/frr/frr.conf")
                path.write_text(reply + "\n" + raw)
                return node, None if ready else error or path.read_text()
            if "RQ1_SETUP_RC=0" not in reply.splitlines():
                path.write_text(reply)
                raise RuntimeError(
                    f"{node}: fixed endpoint setup failed, see {path.name}"
                )
            return node, None

        with ThreadPoolExecutor(max_workers=8) as pool:
            errors = {
                node: error
                for node, error in pool.map(setup, self.lab.machines)
                if error
            }
        return not errors, errors, len(self.routers) - len(errors)

    def set_link(self, runtime, node, interface, state):
        if node in self.providers:
            sonic.set_interface(runtime, node, container_port(interface), state)
            return
        reply = runtime.exec(
            node, f"ip link set dev {interface} {state} && echo RQ1_LINK_OK"
        )
        if "RQ1_LINK_OK" not in reply.splitlines():
            raise RuntimeError(f"{node}/{interface}: {reply}")
        if state == "up":
            self.restore_link_routes(runtime, node, interface)


def synthesis(spec, env, sketch, parameters, output):
    configs = generate_configs(spec, sketch, parameters, output)
    for node, router in env.sonic_routers.items():
        routes = startup_static_routes(env.startup_script(node))
        configs[node] = router.frr_conf + "".join(
            f"ip route {prefix} {gateway}\n" for prefix, gateway in routes
        )
    return configs


def project_static(env, contract, output, *, shutdown, routing_model):
    """Analyze the candidate's SONiC static RIB with the deployed CONFIG_DB IPs."""
    for node in env.providers:
        startup = env.startup_script(node)
        # Linux-static snapshots use routes from startup. Replace the donor's
        # provider routes with the candidate's statements for this projection.
        startup = "\n".join(
            line for line in startup.splitlines() if not line.startswith("ip route ")
        )
        routes = re.findall(
            r"(?m)^ip route (\S+) (\d+\.\d+\.\d+\.\d+)\s*$",
            env._rq1_sonic_configs[node],
        )
        startup += "".join(
            f"\nip route add {prefix} via {gateway}" for prefix, gateway in routes
        )
        env.lab.create_file_from_string(startup + "\n", f"{node}.startup")
    return build_kathara_snapshot(
        env, contract, output, shutdown=shutdown, routing_model=routing_model
    )


def update_prompt(content, env):
    for node, router in env.sonic_routers.items():
        target = content["nodes"][node]
        target.update(
            platform="sonic",
            port_mapping={design: name for name, design in router.design_names.items()},
            addresses=[
                {"interface": interface, "address": cidr}
                for interface, addresses in router.addresses.items()
                for cidr in addresses
            ],
            fixed_linux_routes=[],
        )
    content["fixed_frr_preamble"] = list(SONIC_PREAMBLE)
    content["instructions"].append(
        "The two SONiC provider routers receive interface addresses and port state from fixed CONFIG_DB. Write their routing statements in FRR syntax and retain the fixed preamble for SONiC integration."
    )
    return content
