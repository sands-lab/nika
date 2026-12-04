"""Run Enterprise Site Edges and native SONiC providers on one Ethernet lab."""

import json
import re
import subprocess
import tarfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property
from io import BytesIO
from ipaddress import IPv4Address, IPv4Interface

import yaml
from nika.config import clab_workdir
from nika.net_env.campus_lan.lab import CampusLan
from nika.net_env.contract import ValidationReport, ValidationResult
from nika.net_env.enterprise_branch.lab import EnterpriseBranch
from nika.net_env.isp.containerlab.lab import SRL_IMAGE, SRL_PASSWORD, SRL_TYPE
from nika.net_env.isp.igp.ifaces import srl_e1_name, srl_ethernet_name, srl_subinterface
from nika.net_env.isp.kathara.verify import verify_isp_contract
from nika.net_env.srl_validation import verify_srl_contract
from nika.net_env.synthesis.srl_updates import srl_config_document
from nika.net_env.utils.containerlab.mgmt_subnet import (
    mgmt_ipv4_addresses,
    mgmt_ipv4_network,
)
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
from nika.net_env.verify_collection import VerifyCommand, collect_verify_commands
from nika.runtime.containerlab.wires import wire_end_name
from nika.validation.batfish.kathara import (
    build_kathara_snapshot,
    startup_addresses,
    startup_static_routes,
)
from nika.validation.batfish.sonic import design_frr
from nika.workflows.validation.netlab import generate_configs

from . import sonic, srl

INTERFACES = "srl_nokia-interfaces:interface"
NETWORK_INSTANCE = "srl_nokia-network-instance:network-instance"
STATIC = "srl_nokia-static-routes:static-routes"
NEXT_HOPS = "srl_nokia-next-hop-groups:next-hop-groups"
OSPF = "srl_nokia-ospf:ospf"
CAMPUS_LINK_MTU = 1500
OSPF_STATE = (
    'sr_cli "info from state network-instance default protocols ospf | as json"'
)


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
            file.mode = (
                0o600
                if entry.startswith(("/etc/netlab/", "/etc/ssl/private/"))
                else 0o644
            )
            tar.addfile(file, BytesIO(content))
    if not runtime.get_container(node).put_archive("/", archive.getvalue()):
        raise RuntimeError(f"{node}: failed to stage fixed Linux startup files")


class MixedLab:
    """Bind selected router roles to the vendor while retaining other machines."""

    def __init__(self, platform, **options):
        super().__init__(device_profile=None, **options)
        self.backend = "containerlab"
        self.device_profile = platform
        self.providers = tuple(self.router_roles()[self.native_role])
        self.uses_sonic = platform == "sonic"
        self.physical_port = container_port if self.uses_sonic else srl_e1_name

    def startup_script(self, node):
        return self.lab.fs.readtext(f"{node}.startup")

    def addresses(self, node):
        return startup_addresses(self.startup_script(node), include_loopback=True)

    @cached_property
    def sonic_routers(self):
        routers = {}
        for node in self.providers:
            interfaces = "".join(
                f"interface {interface}\n ip address {cidr}\n!\n"
                for cidr, interface in self.addresses(node)
            )
            mtu = (
                {
                    port: CAMPUS_LINK_MTU
                    for _, port in self.addresses(node)
                    if port.startswith("eth")
                }
                if self.native_role == "core"
                else {}
            )
            routers[node] = translate_frr_design(node, interfaces, native_port, mtu=mtu)
        return routers

    def install(self, configs, paths):
        errors = {}
        self._completed_routing_documents = {}
        self._rq1_sonic_configs = {}
        for node, path in paths.items():
            if node not in self.providers:
                self.lab.machines[node].create_file_from_string(configs[node], path)
            elif self.uses_sonic:
                self._rq1_sonic_configs[node] = configs[node]
            else:
                try:
                    self._completed_routing_documents[node] = srl_config_document(
                        configs[node]
                    )
                except (yaml.YAMLError, ValueError) as exc:
                    errors[node] = str(exc)
        return errors

    def observer(self, runtime, *, contract, plan=None):
        if self.uses_sonic or self.native_role == "provider":
            # Enterprise live probes originate from Site Edges and their hosts.
            return verify_isp_contract(runtime, contract=contract, plan=plan)
        groups = defaultdict(list)
        for intent in contract.intents:
            adj, route = intent.adjacency, intent.route_next_hops
            if adj and adj.local_node in self.providers:
                groups["ospf"].append(intent)
            elif route and route.node in self.providers:
                groups["fib"].append(intent)
            else:
                groups["frr"].append(intent)
        rows = {}
        for group, intents in groups.items():
            subset = contract.model_copy(update={"intents": tuple(intents)})
            if group == "ospf":
                observed = self.observe_srl_ospf(runtime, intents)
            else:
                verify = verify_srl_contract if group == "fib" else verify_isp_contract
                observed = verify(runtime, contract=subset, plan=plan).results
            rows.update(
                (row.intent, row.model_copy(update={"verifier": "mixed-srl-runtime"}))
                for row in observed
            )
        return ValidationReport.from_results(
            contract, "mixed-srl-runtime", [rows[i.id] for i in contract.intents]
        )

    def observe_srl_ospf(self, runtime, intents):
        collected = collect_verify_commands(
            runtime,
            [
                VerifyCommand(intent.adjacency.local_node, OSPF_STATE, 30)
                for intent in intents
            ],
        )
        for intent in intents:
            adj = intent.adjacency
            (interface,) = [
                row
                for row in self.routing_design.routers[adj.local_node].interfaces
                if str(IPv4Interface(row.address).ip) == adj.local_address
            ]
            port = srl_subinterface(interface.name)
            area = self.routing_design.routers[adj.local_node].ospf_area(interface)
            observation = collected.results[adj.local_node, OSPF_STATE]
            evidence = {
                "output": observation.output,
                "command": OSPF_STATE,
                "local_node": adj.local_node,
                "port": port,
                "area": area,
                "peer_address": adj.remote_address,
                "peer_router_id": adj.remote_router_id,
            }
            try:
                if observation.error:
                    raise ValueError(observation.error)
                up = srl_ospf_neighbor(
                    json.loads(observation.output),
                    area,
                    port,
                    adj.remote_address,
                    adj.remote_router_id,
                )
                passed = up == (intent.expected == "established")
                result, reason = (
                    ("passed", None)
                    if passed
                    else (
                        "failed",
                        "Expected Full OSPF neighbor was absent on its bound area and port.",
                    )
                )
            except (ValueError, KeyError, TypeError) as exc:
                result, reason = "error", str(exc)
            yield ValidationResult(
                intent=intent.id,
                status=result,
                reason=reason,
                evidence=evidence,
                verifier="mixed-srl-runtime",
                duration_ms=observation.duration_ms,
            )

    def _prepare_runtime_files(self):
        self.runtime_workdir = clab_workdir(self.name)
        self.topology_file = self.runtime_workdir / "enterprise.clab.yml"
        self.management = dict(
            zip(
                self.providers,
                mgmt_ipv4_addresses(self.name, len(self.providers)),
                strict=True,
            )
        )
        nodes = {
            node: (
                {"kind": KIND}
                if self.uses_sonic
                else {
                    "kind": "nokia_srlinux",
                    "type": SRL_TYPE,
                    "mgmt-ipv4": self.management[node],
                }
            )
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
        self.lans = {}
        for segment in self._topology_segments():
            endpoints = []
            for endpoint in segment:
                node, port = endpoint.split(":")
                endpoints.append(
                    f"{node}:{self.physical_port(port)}"
                    if node in self.providers
                    else endpoint
                )
            if len(endpoints) == 2:
                links.append({"endpoints": endpoints})
                continue
            switch = f"ethernet_segment_{len(self.lans)}"
            self.lans[switch] = tuple(f"eth{i}" for i in range(len(endpoints)))
            nodes[switch] = {
                "kind": "linux",
                "image": "nika/base:0.3.0",
                "cmd": "sleep infinity",
                "network-mode": "none",
            }
            links.extend(
                {"endpoints": [endpoint, f"{switch}:{port}"]}
                for endpoint, port in zip(endpoints, self.lans[switch], strict=True)
            )
        document = {
            "name": self.name,
            "mgmt": {
                "network": f"br-{self.name}",
                "ipv4-subnet": str(mgmt_ipv4_network(self.name, len(self.providers))),
            },
            "topology": {
                "kinds": {KIND: clab_kind()}
                if self.uses_sonic
                else {"nokia_srlinux": {"image": SRL_IMAGE}},
                "nodes": nodes,
                "links": links,
            },
        }
        self.topology_file.write_text(yaml.safe_dump(document, sort_keys=False))
        if self.uses_sonic:
            for router in self.sonic_routers.values():
                write_node_files(self.runtime_workdir / "configs", router)

    def images(self):
        return {IMAGE if self.uses_sonic else SRL_IMAGE} | {
            machine.get_image()
            for node, machine in self.lab.machines.items()
            if node not in self.providers
        }

    def deploy_candidates(self, output, boot_probe):
        runtime = self._build_runtime()
        if self.uses_sonic:
            sonic.stage_files(self, output)
        runtime.deploy()
        for switch, interfaces in self.lans.items():
            commands = ["set -e", "ip link add br0 type bridge", "ip link set br0 up"]
            commands.extend(f"ip link set {port} master br0" for port in interfaces)
            commands.append("echo RQ1_SEGMENT_READY")
            reply = runtime.exec(switch, "\n".join(commands), timeout=30)
            if "RQ1_SEGMENT_READY" not in reply.splitlines():
                raise RuntimeError(f"Shared Ethernet segment {switch}: {reply}")

        def setup(node):
            path = output / f"boot-{node}.log"
            if node in self.providers:
                if not self.uses_sonic:
                    return node, self.setup_srl(runtime, node, path)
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
                if self.native_role == "core":
                    running = runtime.exec(
                        node,
                        "supervisorctl start ospfd; supervisorctl status ospfd",
                        timeout=60,
                    )
                    if not re.search(r"(?m)^ospfd\s+RUNNING", running):
                        raise RuntimeError(
                            f"{node}: SONiC OSPF daemon startup failed: {running}"
                        )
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
            startup = self.startup_script(node)
            if self.native_role == "core":
                commands = [
                    f"ip link set dev eth{i} mtu {CAMPUS_LINK_MTU} || exit 1"
                    for i in sorted(machine.interfaces)
                ]
                startup = "\n".join([*commands, startup])
            if self.native_role == "core" and node in self.hosts:
                startup = startup.replace(
                    "dhclient -d eth0", "dhclient -d eth0 >/tmp/rq1-dhclient.log 2>&1 &"
                )
            stage_linux_files(runtime, node, machine, startup)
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
            if self.uses_sonic:
                sonic.set_interface(runtime, node, self.physical_port(interface), state)
            else:
                srl.set_srl_interface(
                    runtime, node, self.physical_port(interface), state
                )
            return
        reply = runtime.exec(
            node, f"ip link set dev {interface} {state} && echo RQ1_LINK_OK"
        )
        if "RQ1_LINK_OK" not in reply.splitlines():
            raise RuntimeError(f"{node}/{interface}: {reply}")
        if state == "up" and self.native_role == "provider":
            self.restore_link_routes(runtime, node, interface)

    def setup_srl(self, runtime, node, log):
        config = self.runtime_workdir / f"{node}.yaml"
        config.write_text(
            yaml.safe_dump(self._completed_routing_documents[node], sort_keys=False)
        )
        command = [
            "gnmic",
            "-a",
            f"{self.management[node]}:57400",
            "--timeout",
            "30s",
            "-u",
            "admin",
            "-p",
            SRL_PASSWORD,
            "-e",
            "json_ietf",
            "--skip-verify",
            "set",
            "--update-path",
            "/",
            "--update-file",
            str(config),
        ]
        deadline = time.monotonic() + 300
        while True:
            result = subprocess.run(command, capture_output=True, text=True, timeout=40)
            details = result.stdout + result.stderr
            log.write_text(details)
            if result.returncode == 0:
                self.shape_srl(runtime, node)
                return None
            if re.search(r"InvalidArgument|NotFound", details):
                return details
            if time.monotonic() >= deadline:
                return f"SR Linux gNMI deadline\n{details}"
            time.sleep(5)

    def shape_srl(self, runtime, node):
        for line in self.startup_script(node).splitlines():
            match = re.fullmatch(
                r"tc qdisc replace dev (eth\d+) root netem delay (\d+ms) \|\| true",
                line,
            )
            if not match:
                continue
            port, delay = match.groups()
            original = f"{node}:{port}"
            (segment,) = [
                segment for segment in self._topology_segments() if original in segment
            ]
            (peer,) = [p for p in segment if p != original]
            end = wire_end_name(self.name, peer)
            subprocess.run(
                [
                    "sudo",
                    "-n",
                    "tc",
                    "qdisc",
                    "replace",
                    "dev",
                    end,
                    "root",
                    "netem",
                    "delay",
                    delay,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
            )


class MixedEnterprise(MixedLab, EnterpriseBranch):
    native_role = "provider"


class MixedCampus(MixedLab, CampusLan):
    native_role = "core"

    def __init__(self, platform, **options):
        super().__init__(platform, rendered=False, **options)


def srl_ospf_neighbor(data, area, port, peer, router_id):
    (instance,) = data["network-instance"]
    protocol = instance.get("protocols", {}).get("ospf", {})
    return any(
        row.get("adjacency-state", "").split(":")[-1] == "full"
        and row.get("address") == peer
        and row.get("router-id") == router_id
        for process in protocol.get("instance", [])
        for bound in process.get("area", [])
        if bound["area-id"] == area
        for interface in bound.get("interface", [])
        if interface["interface-name"] == port
        for row in interface.get("neighbor", [])
    )


def srl_interface(port):
    return "system0" if port == "lo" else srl_ethernet_name(port)


def srl_document(env, node, sketch, parameters):
    ports = [
        {
            "name": srl_interface(port),
            "admin-state": "enable",
            "subinterface": [
                {
                    "index": 0,
                    "ipv4": {"admin-state": "enable", "address": [{"ip-prefix": cidr}]},
                }
            ],
        }
        for cidr, port in env.addresses(node)
    ]
    instance = {
        "name": "default",
        "admin-state": "enable",
        "interface": [{"name": port["name"] + ".0"} for port in ports],
    }
    routes = startup_static_routes(env.startup_script(node))
    if routes:
        groups = {ip: f"toward-{ip}" for _, ip in routes}
        instance[NEXT_HOPS] = {
            "group": [
                {
                    "name": name,
                    "admin-state": "enable",
                    "nexthop": [{"index": 1, "ip-address": ip}],
                }
                for ip, name in sorted(groups.items())
            ]
        }
        instance[STATIC] = {
            "route": [
                {
                    "prefix": prefix,
                    "admin-state": "enable",
                    "next-hop-group": groups[ip],
                }
                for prefix, ip in routes
            ]
        }
    if env.native_role == "core":
        router = sketch.routing_design.routers[node]
        for port in ports:
            port["subinterface"][0]["ip-mtu"] = CAMPUS_LINK_MTU
        areas = defaultdict(list)
        costs = {(c.node, c.interface): c.cost for c in parameters.ospf_costs}
        for interface in router.interfaces:
            area = router.ospf_area(interface)
            if area is not None:
                areas[str(IPv4Address(area))].append(
                    {
                        "interface-name": srl_subinterface(interface.name),
                        "interface-type": "point-to-point",
                        "metric": costs.get((node, interface.name), 1),
                    }
                )
        instance["protocols"] = {
            OSPF: {
                "instance": [
                    {
                        "name": "default",
                        "admin-state": "enable",
                        "version": "ospf-v2",
                        "router-id": router.router_id,
                        "area": [
                            {"area-id": area, "interface": rows}
                            for area, rows in sorted(areas.items())
                        ],
                    }
                ]
            }
        }
    return {INTERFACES: ports, NETWORK_INSTANCE: [instance]}


def synthesis(spec, env, sketch, parameters, output):
    configs = generate_configs(spec, sketch, parameters, output)
    for node in env.providers:
        if not env.uses_sonic:
            configs[node] = yaml.safe_dump(
                srl_document(env, node, sketch, parameters), sort_keys=False
            )
        elif env.native_role == "core":
            configs[node] = translate_frr_design(
                node, configs[node], native_port
            ).frr_conf
        else:
            routes = startup_static_routes(env.startup_script(node))
            configs[node] = env.sonic_routers[node].frr_conf + "".join(
                f"ip route {prefix} {gateway}\n" for prefix, gateway in routes
            )
    return configs


def project_static(env, contract, output, *, shutdown, routing_model):
    """Analyze the candidate's SONiC static RIB with the deployed CONFIG_DB IPs."""
    if env.native_role == "core":
        for node, router in env.sonic_routers.items():
            env.lab.machines[node].create_file_from_string(
                design_frr(router, env._rq1_sonic_configs[node]), "etc/frr/frr.conf"
            )
        return build_kathara_snapshot(
            env, contract, output, shutdown=shutdown, routing_model=routing_model
        )
    for node in env.providers:
        startup = env.startup_script(node)
        # Linux-static snapshots use routes from startup. Replace the donor's
        # provider routes with the candidate's statements for this projection.
        startup = "\n".join(
            line for line in startup.splitlines() if not line.startswith("ip route ")
        )
        routes = re.findall(
            r"(?m)^ip route (\S+) (\d+\.\d+\.\d+\.\d+|[Nn]ull0)[ \t]*$",
            env._rq1_sonic_configs[node],
        )
        startup += "".join(
            f"\nip route add {prefix} via {gateway}"
            for prefix, gateway in routes
            if gateway.lower() != "null0"
        )
        env.lab.create_file_from_string(startup + "\n", f"{node}.startup")
    snapshot = build_kathara_snapshot(
        env, contract, output, shutdown=shutdown, routing_model=routing_model
    )
    for node in env.providers:
        path = snapshot.path / "configs" / f"{node}.cfg"
        discard = re.findall(
            r"(?im)^ip route (\S+) null0[ \t]*$", env._rq1_sonic_configs[node]
        )
        if discard:
            with path.open("a") as config:
                config.write(
                    "".join(f"\nip route {prefix} Null0\n" for prefix in discard)
                )
    return snapshot


def update_prompt(content, env):
    if not env.uses_sonic:
        for node in env.providers:
            content["nodes"][node].update(
                platform="nokia_srlinux",
                port_mapping={
                    port: srl_interface(port) for _, port in env.addresses(node)
                },
                addresses=[
                    {
                        "interface": srl_interface(port) + ".0",
                        "address": cidr,
                        **(
                            {"ip_mtu": CAMPUS_LINK_MTU}
                            if env.native_role == "core"
                            else {}
                        ),
                    }
                    for cidr, port in env.addresses(node)
                ],
                fixed_linux_routes=[],
                install_path="gNMI update / (YAML serialized JSON-IETF)",
            )
        content["instructions"].append(
            "Write one YAML JSON-IETF gNMI update document per SR Linux router. Use the SR Linux 24.10 YANG module names and preserve platform management. The other routers use FRR."
        )
        return content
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
            port_mtu=router.ports,
        )
    content["fixed_frr_preamble"] = list(SONIC_PREAMBLE)
    content["instructions"].append(
        "The SONiC routers receive interface addresses and port state from fixed CONFIG_DB. Write their routing statements in FRR syntax and retain the fixed preamble for SONiC integration."
    )
    return content
