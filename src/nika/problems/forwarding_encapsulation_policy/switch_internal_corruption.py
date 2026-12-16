"""Silent, flow-dependent corruption in a forwarding device."""

import re
from collections import defaultdict, deque
from collections.abc import Iterator

from pydantic import BaseModel, Field

from nika.problems.base import FailureDomain, ProblemBase, build_verify_result
from nika.problems.rca import node_resource
from nika.problems.rca.inventory import (
    interfaces_for_node,
    link_containing_endpoint,
    net_env_backend,
    kernel_data_interface,
    iter_link_termination_points,
    parse_endpoint,
)
from nika.problems.support.oracle import (
    OraclePlaybook,
    OracleStep,
    contains,
    shell,
    toward,
)
from nika.problems.support.benchmark_targets import (
    choice,
    device_interfaces,
    resolve_link_flap_params,
)
from nika.runtime.base import RuntimeCapabilityError
from nika.runtime.spec import NodeRole
from nika.problems.support.router_ops import unsupported_native_targets
from nika.traffic.workload import BULK_TRANSIT
from nika.problems.forwarding_encapsulation_policy.switch_internal_corruption_bpf import (
    SwitchNamespaceBitflip,
    SwitchEgressClassifier,
)


class SwitchInternalPacketCorruptionParams(BaseModel):
    """Controller-only inputs for the deterministic switch bitflip injector."""

    forwarding_device: str = Field(description="Target forwarding device.")
    intf_name: str = Field(description="Forwarding device egress interface.")
    seed: int = Field(default=42, ge=0, le=2**31 - 1)
    probe_dst_ip: str | None = Field(
        default=None, description="Destination IP of the symptom probe path."
    )
    observer_device: str | None = Field(
        default=None, description="Probe source host for the symptom path."
    )


def _spine_egress_toward_leaf(net_env, leaf_router: str, rng) -> tuple[str, str] | None:
    """Return spine egress intf toward a leaf router."""
    matches: list[tuple[str, str]] = []
    for _key, tps in iter_link_termination_points(net_env):
        endpoints = [str(ep) for ep in tps]
        if len(endpoints) != 2:
            continue
        for idx, ep in enumerate(endpoints):
            host, _intf = parse_endpoint(ep)
            if host != leaf_router:
                continue
            other_ep = endpoints[1 - idx]
            other_host, other_intf = parse_endpoint(other_ep)
            if other_host.startswith("spine_"):
                matches.append((other_host, other_intf))
    if not matches:
        return None
    return rng.choice(sorted(matches))


def _leaf_router_for_web(net_env, web_host: str) -> tuple[str, str] | None:
    """Return the leaf router and its host-facing intf for a web service."""
    needle = f"{web_host}:"
    for _key, tps in iter_link_termination_points(net_env):
        endpoints = [str(ep) for ep in tps]
        web_ep = next((ep for ep in endpoints if ep.startswith(needle)), None)
        if web_ep is None or len(endpoints) != 2:
            continue
        other = endpoints[0] if endpoints[1] == web_ep else endpoints[1]
        peer_host, peer_intf = parse_endpoint(other)
        if peer_host.startswith("leaf_"):
            return peer_host, peer_intf
    return None


def _workload_transit_egress(net_env, rng) -> tuple[str, str] | None:
    """Forwarding-device egress that the scenario's bulk business traffic crosses.

    Each eligible device gets one draw regardless of its port count.
    """
    workload = net_env.business_workload()
    if workload is None:
        return None
    forwarding = set(net_env.routers or []) | set(net_env.switches or [])
    hops = sorted(
        (node, intf)
        for node, intf in workload.targets(BULK_TRANSIT)
        if node in forwarding
    )
    if not hops:
        return None
    device = rng.choice(sorted({node for node, _ in hops}))
    return rng.choice([hop for hop in hops if hop[0] == device])


def _probe_path_corruption_target(ctx) -> dict[str, str]:
    """Pin forwarding-device corruption on the default probe path."""
    scenario, net_env, rng = ctx.scenario, ctx.net_env, ctx.rng
    routers = list(ctx.routers)
    forwarding = routers + list(ctx.switches)
    if not forwarding:
        raise ValueError(
            f"device_forwarding_packet_corruption requires a forwarding device in {scenario}"
        )
    # Draws first: the probe endpoints reuse the link-flap path resolver.
    flap = resolve_link_flap_params(
        scenario,
        net_env,
        rng,
        "kathara",
        host_pool=ctx.host_pool,
        host0=ctx.host0,
    )
    params: dict[str, str] = {"seed": str(ctx.seed)}
    if flap.get("probe_dst_ip"):
        params["probe_dst_ip"] = flap["probe_dst_ip"]
    if flap.get("observer_device"):
        params["observer_device"] = flap["observer_device"]

    if scenario == "sdn_l3_clos":
        model = getattr(net_env, "model", None)
        if model is not None and getattr(model, "client_endpoints", None):
            victim = next(
                (
                    web
                    for web in model.web_endpoints()
                    if web.ip == flap.get("probe_dst_ip")
                ),
                None,
            )
            if victim is not None:
                web_leaf = f"leaf_{victim.leaf_id}"
                port = model.port_to_peer(web_leaf, victim.name)
                params.update(
                    forwarding_device=web_leaf,
                    intf_name=port.name if port is not None else "eth0",
                )
                return params

    if scenario == "dc_clos":
        web_hosts = list(ctx.servers.get("web") or [])
        web = rng.choice(web_hosts) if web_hosts else None
        leaf_match = _leaf_router_for_web(net_env, web) if web else None
        if leaf_match is not None:
            leaf_router, _leaf_intf = leaf_match
            spine_match = _spine_egress_toward_leaf(net_env, leaf_router, rng)
            if spine_match is not None:
                spine, spine_intf = spine_match
                endpoint = next(
                    (e for e in net_env.model.web_endpoints() if e.name == web), None
                )
                observers = [
                    c
                    for c in net_env.model.client_endpoints()
                    if endpoint is not None and c.leaf_id != endpoint.leaf_id
                ]
                if observers:
                    observer = rng.choice(observers)
                    params.update(
                        observer_device=observer.name,
                        probe_dst_ip=endpoint.ip,
                        forwarding_device=spine,
                        intf_name=spine_intf,
                    )
                    return params

    if scenario == "campus_lan":
        # Replies from the web service cross the access switch port facing the PC.
        host = ctx.host0
        for _, tps in iter_link_termination_points(net_env):
            ends = [parse_endpoint(str(tp)) for tp in tps]
            if any(node == host for node, _ in ends):
                access_ports = [
                    (node, intf) for node, intf in ends if node in forwarding
                ]
                if access_ports:
                    node, intf = rng.choice(access_ports)
                    params.update(
                        forwarding_device=node, intf_name=intf, observer_device=host
                    )
                    return params

    if scenario == "enterprise_branch":
        # File downloads cross the CORP LAN port on their destination edge.
        sites = [site for site in net_env.spec.sites.values() if not site.is_hub]
        if sites:
            site = rng.choice(sites)
            corp = next(
                ((i, lan) for i, lan in enumerate(site.lans) if lan.role == "corp"),
                None,
            )
            if corp is not None:
                port, lan = corp
                if lan.host_names:
                    params.update(
                        forwarding_device=f"{site.name}_edge",
                        intf_name=f"eth{port}",
                        observer_device=rng.choice(lan.host_names),
                    )
                    return params

    transit = _workload_transit_egress(net_env, rng)
    if transit is not None:
        params.update(forwarding_device=transit[0], intf_name=transit[1])
        return params

    target = choice(rng, forwarding, forwarding[0])
    interfaces = device_interfaces(net_env).get(target) or []
    params.update(
        forwarding_device=target,
        intf_name=interfaces[-1] if interfaces else "eth0",
    )
    return params


def server_facing_port(ctx) -> tuple[str, str] | None:
    """The forwarding device and port that face a web server.

    Every flow to the server leaves through this port, whichever ECMP path it
    took before, so the fault reaches the business traffic on any host.
    """
    devices = set(ctx.routers) | set(ctx.switches)
    servers = set(ctx.servers.get("web") or [])
    if not servers:
        workload = ctx.net_env.business_workload()
        if workload is not None:
            servers = {p.node for p in workload.processes if p.app == "file_server"}
    ports: dict[str, set[str]] = defaultdict(set)
    for _key, tps in iter_link_termination_points(ctx.net_env):
        ends = [parse_endpoint(str(tp)) for tp in tps]
        if len(ends) != 2 or not servers & {node for node, _ in ends}:
            continue
        for node, intf in ends:
            if node in devices:
                ports[node].add(intf)
    if not ports:
        return None
    # Each eligible device gets one draw regardless of its port count.
    node = ctx.rng.choice(sorted(ports))
    return node, ctx.rng.choice(sorted(ports[node]))


def tcp_probe_pairs(
    net_env, device: str, intf: str
) -> Iterator[tuple[str, str, int, bool]]:
    """Select a TCP service and client with a shortest path through the egress."""
    adjacent: dict[str, set[str]] = defaultdict(set)
    peer = None
    for _, tps in iter_link_termination_points(net_env):
        nodes = {parse_endpoint(tp)[0] for tp in tps}
        for node in nodes:
            adjacent[node].update(nodes - {node})
        if len(tps) == 2 and f"{device}:{intf}" in tps:
            (peer,) = nodes - {device}

    def distances(start):
        hops = {start: 0}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            for neighbor in adjacent[node] - hops.keys():
                hops[neighbor] = hops[node] + 1
                queue.append(neighbor)
        return hops

    if peer is None:
        return
    near, far = distances(device), distances(peer)
    services = [(web, 80) for web in (net_env.servers or {}).get("web", [])]
    if not services and (workload := net_env.business_workload()):
        services = [
            (proc.node, int(proc.args[proc.args.index("--port") + 1]))
            for proc in workload.processes
            if proc.app in {"file_server", "web_service"} and "--port" in proc.args
        ]
    clients = sorted(
        node
        for node, identity in net_env.machine_identities.items()
        if identity.role == NodeRole.HOST
    )
    for web, port in services:
        span = distances(web)
        if web not in near or web not in far:
            continue
        for client in clients:
            if client not in span or client not in near:
                continue
            if near[client] + 1 + far[web] == span[client]:
                yield client, web, port, True
            if near[web] + 1 + far[client] == span[client]:
                yield client, web, port, False


def _server_ip(outputs) -> str:
    match = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", outputs.get("corrupt_server", ""))
    return match.group(1) if match else "0.0.0.0"


def _tcp_transfers(client: str, port: int, upload: bool, flows: int = 24) -> OracleStep:
    """Many short TCP transfers, each on a fresh five-tuple."""
    transfer = (
        "head -c 65536 /dev/zero | curl -s -o /dev/null -m 3 --data-binary @- "
        "http://{ip}:{port}/"
        if upload
        else "curl -s -o /dev/null -m 3 -r 0-131071 http://{ip}:{port}/large.bin"
    )

    def args(outputs):
        command = (
            f"ok=0; failed=0; for i in $(seq {flows}); do "
            f"if {transfer.format(ip=_server_ip(outputs), port=port)}; "
            "then ok=$((ok+1)); else failed=$((failed+1)); fi; done; "
            "echo ok=$ok failed=$failed"
        )
        return {"host_name": client, "command": command, "timeout": flows * 4 + 20}

    direction = "upload to" if upload else "download from"
    return OracleStep(
        f"Run {flows} short TCP transfers from {client} that {direction} the web "
        "server and record how many complete.",
        "exec_shell",
        args,
        contains(r"ok=[1-9]", "at least one transfer completes"),
    )


class DeviceForwardingPacketCorruption(ProblemBase):
    """Inject a payload bitflip after a fabric node forwards a TCP packet."""

    root_cause_resource_match = "any"
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "custom"
    symptom_class = "gray"
    root_cause_name = "device_forwarding_packet_corruption"
    description = "A forwarding device silently corrupts selected packets."
    symptom_desc = (
        "A subset of TCP flows through one fabric switch incurs end-to-end "
        "checksum drops and retransmissions while links and BGP remain healthy."
    )
    TAGS = ["forwarding_device"]
    supported_backends = ("kathara", "containerlab")
    Params = SwitchInternalPacketCorruptionParams
    # Egress classifier that carries the fault.
    INJECTOR = SwitchNamespaceBitflip

    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def runs_on_device_profile(cls, device_profile: str) -> bool:
        """Containerlab router platforms and RouterOS.

        On Containerlab the classifier sits on the host-side wire end, outside
        the router OS, so any platform works. RouterOS also forwards through
        the Kathara container interface.
        """
        from nika.net_env.isp.profiles import SUPPORTED_BACKEND_PROFILE_PAIRS

        return (
            device_profile == "routeros"
            or ("containerlab", device_profile) in SUPPORTED_BACKEND_PROFILE_PAIRS
        )

    @classmethod
    def benchmark_inject_params(cls, ctx):
        params = _probe_path_corruption_target(ctx)
        node, intf = params["forwarding_device"], params["intf_name"]
        if unsupported_native_targets(cls, ctx.net_env, [node]):
            return params
        endpoints = cls._link_nodes(ctx.net_env, node, intf)
        if not cls._can_attach(ctx.net_env, endpoints) or unsupported_native_targets(
            cls, ctx.net_env, endpoints
        ):
            port = server_facing_port(ctx)
            if port:
                return {
                    "seed": params["seed"],
                    "forwarding_device": port[0],
                    "intf_name": port[1],
                }
        return params

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        target = inject.get("forwarding_device", "")
        target_intf = inject.get("intf_name", "")
        net_env = ctx.net_env
        forwarding_devices = set(net_env.routers or []) | set(net_env.switches or [])
        if target not in forwarding_devices:
            raise ValueError(
                f"{cls.root_cause_name} requires a router or switch target"
            )
        if target_intf not in (ctx.ifaces_by_device.get(target) or []):
            raise ValueError(
                f"forwarding interface {target_intf!r} is not on {target!r}"
            )

        if not cls._can_attach(net_env, cls._link_nodes(net_env, target, target_intf)):
            raise ValueError(
                f"No attachable point-to-point link at {target}:{target_intf}"
            )

    @staticmethod
    def _link_nodes(net_env, node, intf):
        link = link_containing_endpoint(net_env, node, intf)
        return [parse_endpoint(tp)[0] for tp in link.name.split("--")]

    @staticmethod
    def _can_attach(net_env, nodes):
        from nika.runtime.kathara.vde_proxy import proxy_can_attach

        return len(nodes) == 2 and (
            net_env_backend(net_env) != "kathara" or proxy_can_attach(net_env, nodes)
        )

    def root_cause_resources(self, params: SwitchInternalPacketCorruptionParams):
        # Credit the forwarding devices on the link, never the end host it serves.
        forwarding = set(self.net_env.routers or []) | set(self.net_env.switches or [])
        nodes = self._link_nodes(
            self.net_env, params.forwarding_device, params.intf_name
        )
        return [node_resource(n) for n in nodes if n in forwarding] or [
            node_resource(params.forwarding_device)
        ]

    def _classifier(self) -> SwitchEgressClassifier:
        return self.INJECTOR(self.runtime, self.lab_backend)

    def inject_fault(self, params: SwitchInternalPacketCorruptionParams) -> None:
        if params.intf_name not in interfaces_for_node(
            self.net_env, params.forwarding_device
        ):
            raise RuntimeCapabilityError(
                f"{params.intf_name!r} is not an interface on {params.forwarding_device!r}"
            )
        identity = self.net_env.machine_identities.get(params.forwarding_device)
        if identity is None or identity.role not in {NodeRole.ROUTER, NodeRole.SWITCH}:
            raise RuntimeCapabilityError(
                f"{self.root_cause_name} requires a router or switch target"
            )
        if not self._can_attach(
            self.net_env,
            self._link_nodes(self.net_env, params.forwarding_device, params.intf_name),
        ):
            raise RuntimeCapabilityError(
                f"No attachable point-to-point link at {params.forwarding_device}:{params.intf_name}"
            )
        self._classifier().attach(
            params.forwarding_device, params.intf_name, params.seed
        )

    def verify_fault(self, params: SwitchInternalPacketCorruptionParams) -> dict:
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=self._classifier().attached(
                params.forwarding_device, params.intf_name
            ),
            details={
                "forwarding_device": params.forwarding_device,
                "intf": params.intf_name,
            },
        )

    def oracle_playbook(
        self, params: SwitchInternalPacketCorruptionParams
    ) -> OraclePlaybook:
        device, intf = params.forwarding_device, params.intf_name
        pairs = list(tcp_probe_pairs(self.net_env, device, intf))
        if not pairs:
            raise ValueError(f"No declared TCP service crosses {device}:{intf}")
        client, web, port, upload = pairs[0]
        # ECMP can send all tuples from one host pair through the same spine.
        # Vary source addresses while measuring one receiver's checksum counter.
        clients = (
            [c for c, w, p, up in pairs if (w, p, up) == (web, port, upload)]
            if upload
            else [client]
        )
        receiver = web if upload else client

        def checksum_delta(outputs):
            before = re.search(
                r"TcpInCsumErrors\s+(\d+)", outputs.get("corrupt_before", "")
            )
            if before is None:
                raise ValueError("TCP checksum baseline is missing")
            return {
                "host_name": receiver,
                "command": "nstat -asz TcpInCsumErrors | "
                f"awk -v before={before.group(1)} "
                "'/^TcpInCsumErrors / {print \"TcpInCsumErrorsDelta\", $2-before}'",
            }

        return OraclePlaybook(
            finding=(
                f"TCP payloads crossing {device}:{intf} are corrupted, so "
                "receivers drop those segments with bad checksums while "
                "links and routing stay healthy."
            ),
            steps=[
                shell(
                    web,
                    f"ip -4 -o addr show dev {kernel_data_interface(self.net_env, web)} scope global",
                    f"Look up the address of web server {web}.",
                    save_as="corrupt_server",
                ),
                shell(
                    receiver,
                    "nstat -asz TcpInCsumErrors",
                    f"Record the TCP checksum error counter on receiver {receiver}.",
                    save_as="corrupt_before",
                ),
                *(_tcp_transfers(c, port, upload) for c in clients),
                OracleStep(
                    f"Measure new TCP checksum errors on receiver {receiver}.",
                    "exec_shell",
                    checksum_delta,
                    contains(
                        r"TcpInCsumErrorsDelta\s+[1-9]",
                        "the transfers produce new TCP checksum errors",
                    ),
                    evidence=True,
                ),
                # Link corruption also damages large ICMP packets. The device
                # classifier only changes TCP payloads.
                toward(
                    client,
                    "corrupt_server",
                    "ping -n -c 200 -i 0.02 -s 1200 -W 1 {ip} | tail -2",
                    f"Check large ICMP packets between {client} and {web}.",
                    contains(
                        r"200 packets transmitted, 200 received, 0% packet loss",
                        "all large ICMP probes return intact",
                    ),
                    evidence=True,
                ),
            ],
        )

    def recover_fault(self, params: SwitchInternalPacketCorruptionParams) -> dict:
        injector = self._classifier()
        injector.detach(params.forwarding_device, params.intf_name)
        return {
            "verified": not injector.attached(
                params.forwarding_device, params.intf_name
            ),
            "details": {
                "forwarding_device": params.forwarding_device,
                "intf": params.intf_name,
            },
        }
