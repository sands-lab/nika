from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from random import Random
from typing import TYPE_CHECKING, Any, ClassVar, Literal

import nika.service.lab  # noqa: F401 - register LabRuntime lab_api and semantic ops
from nika.net_env.contract import ValidationContract
from nika.net_env.probe_intent import ProbeIntent
from nika.platforms.spec import Backend
from nika.runtime.base import LabRuntime
from nika.runtime.factory import runtime_for_net_env
from nika.runtime.spec import LabSpec, MachineInventory, NodeIdentity, NodeRole

if TYPE_CHECKING:
    from Kathara.model.Lab import Lab

    from nika.net_env.capabilities import (
        BranchOverlayCapability,
        DhcpClientCapability,
        IspBgpCapability,
        KubernetesClusterCapability,
        P4FabricCapability,
        P4GatewayCapability,
        SdnFabricCapability,
        WebTierCapability,
    )
    from nika.net_env.contract import ValidationReport
    from nika.traffic.workload import BusinessWorkload, Workload
    from nika.validation.base import ValidationSnapshot
    from nika.validation.netkat.frontend import ForwardingFrontend


@dataclass(frozen=True)
class ProbePath:
    """Default traffic endpoints for a scenario (inject host pools / probes)."""

    src_host: str
    dst_ip: str | None = None
    http_url: str | None = None
    symptom_url: str | None = None
    control_url: str | None = None
    control_plane_host: str | None = None
    ping_count: int = 20
    gray_ping_count: int = 100
    http_name_url: str | None = None
    peer_host: str | None = None
    old_ip: str | None = None
    # An address that answers ICMP on the way to ``dst_ip`` when ``dst_ip`` is
    # an L4-only service address such as a load-balancer VIP.
    icmp_ip: str | None = None
    # The end host that owns ``dst_ip``. A fault on it is probed from
    # ``src_host``, since a host reaches its own address whatever breaks.
    dst_host: str | None = None

    @property
    def echo_ip(self) -> str | None:
        """Where echoes measure this path."""
        return self.icmp_ip or self.dst_ip


@dataclass(frozen=True)
class LinkTargets:
    """Scenario constraints on reproducible link fault targets."""

    capacity_rate: str = "30kbit"
    corruption_percentage: str = "8"
    detach_at_host: bool = False
    detach_excluded_prefixes: tuple[str, ...] = ()
    canonical_flap_only: bool = False


class NetworkEnvBase:
    ROUTING_PARAMETER_KINDS: ClassVar[frozenset[str]] = frozenset()
    ROUTING_MODELS: frozenset[str] = frozenset()

    LAB_NAME: ClassVar[str] = ""
    LINK_TARGETS: ClassVar[LinkTargets] = LinkTargets()
    # Host-local probes use a peer on the other side of the network.
    PROBE_PEERS: ClassVar[dict[str, str]] = {}
    # Measure receiver contention with a TCP stream or a controlled download.
    RECEIVER_PROBE: ClassVar[Literal["tcp_stream", "download"]] = "tcp_stream"
    # Fixed host images for installation. Otherwise inspect the default lab.
    DEFAULT_HOST_IMAGES: ClassVar[tuple[str, ...]] = ()
    # Scenario-dedicated image repository prefixes safe to prune when stale.
    OWNED_IMAGE_REPO_PREFIXES: ClassVar[tuple[str, ...]] = ()
    # Routers route only frames addressed to their own interface MAC, as real
    # L3 devices do (scenario-declared forwarding behaviour).
    ROUTERS_CHECK_DST_MAC: ClassVar[bool] = False
    # Background traffic profile (``nika.traffic.profiles``) that every
    # generated benchmark case of the environment runs, faulty or healthy, so
    # its presence says nothing about the fault. A failure's
    # ``TRAFFIC_PROFILE`` replaces it for that failure's cases.
    BASELINE_TRAFFIC: ClassVar[dict] = {"pattern": "uniform", "load_mbps": 1.0}
    # Remove deploy-time file copies and align saved configs (see seal_baseline).
    SEAL_BASELINE: ClassVar[bool] = True
    # Consecutive passing readiness samples required before the lab is ready.
    VERIFY_STABLE_PASSES: ClassVar[int] = 1
    """
    Base class for network environments."""

    def __init__(self, *, backend: Backend | str = Backend.KATHARA, **kwargs):
        try:
            self.backend: Backend | str = Backend(backend)
        except ValueError:
            self.backend = backend
        self.runtime: LabRuntime | None = None
        self.topology_file: Path | None = None
        self.runtime_workdir: Path | None = None
        self._metadata: dict = {}
        self._inventory_changed = False
        self.validation_contract: ValidationContract | None = None
        self.name: str | None = None
        self.desc: str | None = None
        self.lab: Lab | None = None
        self.bmv2_switches: list[str] = []
        self.ovs_switches: list[str] = []
        self.sdn_controllers: list[str] = []
        self.hosts: list[str] = []
        self.routers: list[str] = []
        self.links = None
        self.switches: list[str] = []
        self.servers: dict[str, list[str]] = {}
        self.machine_identities: dict[str, NodeIdentity] = {}

    def declare_machine(
        self,
        name: str,
        *,
        role: NodeRole,
        capabilities: tuple[str, ...] = (),
        service_type: str | None = None,
        reachability_target: bool = False,
    ) -> None:
        """Declare the semantic identity of a scenario machine."""
        if name in self.machine_identities:
            raise ValueError(f"Machine identity already declared: {name}")
        identity = NodeIdentity(
            role=role,
            capabilities=tuple(sorted(set(capabilities))),
            service_type=service_type,
            reachability_target=reachability_target,
        )
        self.machine_identities[name] = identity
        self._inventory_changed = True

    @property
    def metadata(self) -> dict:
        """Serialize the sorted inventory once per batch of declarations."""
        if self._inventory_changed:
            self._metadata["machine_identities"] = MachineInventory(
                self.machine_identities
            ).to_dict()
            self._inventory_changed = False
        return self._metadata

    def get_lab_spec(self) -> LabSpec | None:
        """Containerlab-native scenarios may override; Kathara scenarios return None."""
        return None

    @classmethod
    def required_routing_scripts(
        cls, topo_size: str | None, device_profile: str | None
    ) -> dict[str, tuple[str, ...]]:
        """Linux modules each router needs alongside prepared routing configs."""
        return {}

    def bgp_import_peers(self) -> tuple[Any, ...]:
        """Neighbors in the fixed routing sketch available for policy completion."""
        return ()

    def bgp_origin_prefixes(self):
        """Exact prefix ownership in the fixed BGP configuration sketch."""
        import re

        design = getattr(self, "routing_design", None)
        if design is not None:
            return design.origin_prefixes()

        from nika.net_env.native_types import router_sketches

        origins = {}
        for node, (config, _) in router_sketches(self).items():
            for prefix in re.findall(r"^\s*network ([0-9./]+)$", config, re.MULTILINE):
                if prefix in origins:
                    raise ValueError("The BGP sketch requires one origin per prefix")
                origins[prefix] = node
        return origins

    def overlay_interfaces(self) -> list[tuple[str, str]]:
        """``(node, interface)`` pairs created at startup rather than by lab links.

        Tunnel interfaces can carry root causes, so the submission catalog must
        list them alongside link termination points.
        """
        return []

    def target_roles(self) -> dict[str, list[str]]:
        """Scenario node pools keyed by stable target-role name.

        Fault-target resolution reads these instead of matching scenario names.
        Requires a loaded inventory (``load_machines`` on a live or offline
        lab); the default derives every role from that generic inventory and
        scenarios override roles whose members their topology constrains.

        Role keys (each value is a list of node names):

        - ``hosts`` / ``host1_pool``: end hosts eligible as fault targets.
        - ``routers``: routers eligible as router-level fault targets.
        - ``web``: HTTP servers (or the hosts standing in for them).
        - ``attacker_pool``: hosts eligible to source attack traffic.
        - ``controllers``: SDN / control-plane nodes.
        - ``k8s_nodes`` / ``k8s_controllers``: Kubernetes nodes / control plane.
        - ``access_routers``: routers with attached end hosts.
        - ``bgp_originators``: routers that originate BGP ``network`` prefixes;
          empty when every router announces its routes another way.

        Optional roles, absent unless the scenario declares them:

        - ``edges``: site edge routers.
        - ``l2_endpoints``: probe-path hosts that anchor L2 (ARP) endpoint
          faults. When absent, any host may be used.
        """
        hosts = list(self.hosts or [])
        routers = list(self.routers or [])
        k8s_nodes = list(getattr(self, "kubernetes_nodes", None) or [])
        # Clos-style naming: spines only peer and carry no end hosts or
        # ``network`` statements, so prefer leaves when the lab names them.
        access_routers = [r for r in routers if "leaf" in r] or routers
        return {
            "hosts": hosts,
            "host1_pool": hosts,
            "routers": routers,
            "web": list((self.servers or {}).get("web") or []),
            "attacker_pool": hosts,
            "controllers": list(self.sdn_controllers or []),
            "k8s_nodes": k8s_nodes,
            "k8s_controllers": [n for n in k8s_nodes if "controller" in n] or k8s_nodes,
            "access_routers": access_routers,
            "bgp_originators": access_routers,
        }

    def forwarding_frontend(self) -> "ForwardingFrontend | None":
        """Forwarding design of a packet fabric for NetKAT analysis, if it has one."""
        return None

    @classmethod
    def cached_downloads(cls) -> dict[str, set[str]]:
        """Downloads the lab keeps, as entry names per directory of the cache.

        ``nika images prepare`` removes the other entries of those directories.
        """
        return {}

    @classmethod
    def default_probe_path(
        cls, *, topo_size: str = "s", **deploy_kwargs
    ) -> ProbePath | None:
        """Default traffic endpoints probed by injects and symptom checks.

        ``deploy_kwargs`` are the scenario's deploy defaults (e.g. ISP ``topo``).
        Returns ``None`` when the scenario declares no default path.
        """
        return None

    @classmethod
    def host_probe_path(
        cls, host: str, path: ProbePath, *, peer_host: str | None
    ) -> ProbePath:
        """Select the peer for a host-local probe without probing the host itself."""
        peer = cls.PROBE_PEERS.get(host)
        if peer is None and host.startswith(("pc", "client", "host", "br")):
            if path.peer_host and path.peer_host != host:
                peer = path.peer_host
            else:
                peer = next((p for p in cls.PROBE_PEERS.values() if p != host), None)
        return replace(path, peer_host=peer or peer_host or path.peer_host)

    def get_runtime(self) -> LabRuntime:
        """Return this lab’s runtime, constructing it on first access."""
        if self.runtime is None:
            self.runtime = runtime_for_net_env(self)
        return self.runtime

    def require_lab(self) -> "Lab":
        """Return the Kathara design only while this environment owns it."""
        if self.lab is None:
            raise RuntimeError("This environment has no Kathara lab")
        return self.lab

    def load_machines(self):
        inventory = MachineInventory(self.machine_identities)
        inventory.validate(set(self.require_lab().machines))
        self.machine_inventory = inventory
        # Native profiles can replace router capabilities after declaration.
        self._inventory_changed = True
        self.bmv2_switches = inventory.names_for_capability("bmv2")
        self.ovs_switches = inventory.names_for_capability("ovs")
        self.sdn_controllers = inventory.names_for_role(NodeRole.CONTROLLER)
        self.hosts = inventory.names_for_role(NodeRole.HOST)
        self.routers = inventory.names_for_role(NodeRole.ROUTER)
        self.switches = inventory.names_for_role(NodeRole.SWITCH)
        self.servers = inventory.services()

    def _topology_segments(self) -> list[tuple[str, ...]]:
        """Return every interface on each shared collision domain."""
        from nika.telemetry import is_telemetry_link

        topology = defaultdict(list)
        machines = self.require_lab().machines
        for machine, stat in machines.items():
            for intf_num, intf in stat.interfaces.items():
                # The telemetry management network is out-of-band, not a scenario link.
                if is_telemetry_link(intf.link.name):
                    continue
                topology[intf.link.name].append(f"{machine}:eth{intf_num}")
        # sorted by the link name A, B, C, ...
        topology = sorted(topology.items(), key=lambda x: x[0])
        topo_list = []
        for _link, machines in topology:
            # A link with a single endpoint (e.g. vrnetlab's reserved
            # placeholder interface) isn't a pairwise connection to report.
            if len(machines) < 2:
                continue
            topo_list.append(tuple(machines))
        return topo_list

    def get_topology(self) -> list[tuple[str, str]]:
        """Return the representative endpoint pair used by link consumers."""
        return [(segment[0], segment[1]) for segment in self._topology_segments()]

    @staticmethod
    def _platform_label(capabilities: Iterable[str]) -> str:
        from nika.platforms import platform_label

        return platform_label(capabilities)

    def frr_routers(self) -> list[str]:
        """Routers declared as FRR (they run mgmtd and keep a commit history)."""
        return sorted(
            name
            for name, identity in self.machine_identities.items()
            if identity.role is NodeRole.ROUTER and "frr" in identity.capabilities
        )

    def _router_platform_groups(self) -> dict[str, list[str]]:
        """Routers grouped by the platform their declared capabilities imply."""
        groups: dict[str, list[str]] = {}
        for name in self.routers or []:
            identity = self.machine_identities.get(name)
            label = self._platform_label(identity.capabilities if identity else ())
            groups.setdefault(label, []).append(name)
        return groups

    def _format_role_inventory_lines(self) -> str:
        """Role / service inventory lines for the agent-facing network brief."""
        lines: list[str] = []
        if self.bmv2_switches:
            lines.append(f"BMV2 switches: {', '.join(self.bmv2_switches)}")
        if self.ovs_switches:
            lines.append(f"OVS switches: {', '.join(self.ovs_switches)}")
        if self.switches:
            lines.append(f"Switches: {', '.join(self.switches)}")
        if self.hosts:
            lines.append(f"PCs: {', '.join(self.hosts)}")
        if self.servers:
            for server_type, server_list in self.servers.items():
                lines.append(
                    f"{server_type.capitalize()} Servers: {', '.join(server_list)}"
                )
        for label, names in self._router_platform_groups().items():
            lines.append(f"Routers ({label}): {', '.join(names)}")
        if self.links:
            lines.append(f"Links: {', '.join(self.links)}")
        return "".join(f"{line}\n" for line in lines)

    def get_info(self):
        """
        Generate a summary of the network configuration.

        Agent brief contract: short description, role inventory, and topology
        edges. Device configs and fault ground truth stay outside this prompt.
        """
        self.load_machines()
        summary = f"Network Description: {self.desc}\n"
        summary += self._format_role_inventory_lines()
        summary += f"Topology: {', '.join('(' + ', '.join(segment) + ')' for segment in self._topology_segments())}"
        return summary

    def __str__(self):
        """
        Return a string representation of the network environment.
        """
        return self.get_info()

    def prepare_runtime_files(self) -> None:
        """Create any host-side runtime files or workdirs needed before deploy.

        Implementations must be idempotent so callers may invoke this during
        session registration as well as before ``lab_exists()`` and ``deploy()``.
        """

    def lab_exists(self):
        """Check if the lab exists"""
        self.prepare_runtime_files()
        return self.get_runtime().exists()

    def _collect_lab_images(self) -> set[str]:
        if not self.lab or not self.lab.machines:
            return set()
        return {machine.get_image() for machine in self.lab.machines.values()}

    def _ensure_docker_images(self) -> None:
        """Ensure local NIKA Docker images required by this lab are available."""
        from nika.net_env.utils.kathara.docker_files.docker_images import (
            ensure_nika_docker_images,
        )

        ensure_nika_docker_images(self._collect_lab_images())

    def _has_readiness_verifier(self) -> bool:
        cls = type(self)
        return (
            cls.startup_verify_lab is not NetworkEnvBase.startup_verify_lab
            or cls.verify_lab is not NetworkEnvBase.verify_lab
        )

    def deploy(self):
        """Deploy the lab.

        The runtime checks for an existing lab and, on Kathara, required
        images once per deploy. After a fresh deploy, environments without
        ``startup_verify_lab`` or ``verify_lab`` wait ``deploy_settle_sec``.
        Environments that implement either skip the delay; callers poll
        readiness instead.
        """
        self.prepare_runtime_files()
        deployed = self.get_runtime().deploy()
        if deployed is False or self._has_readiness_verifier():
            return
        import time

        from nika.runtime.shared.settings import lab_settings

        time.sleep(lab_settings().deploy_settle_sec)

    def on_deployed(self) -> None:
        """Run immediately after ``deploy()``, before startup verification."""

    def startup_verify_lab(self) -> dict | None:
        """Fast readiness verification polled during startup; defaults to ``verify_lab``."""
        return self.verify_lab()

    def verify_lab(self) -> dict | None:
        """Return post-deploy verification result, or ``None`` when not implemented."""
        return None

    def get_validation_contract(self) -> ValidationContract | None:
        """Return the scenario's backend-independent healthy baseline contract."""
        return self.validation_contract

    def batfish_snapshot(
        self,
        contract: ValidationContract,
        root: Path,
        *,
        runtime: LabRuntime | None = None,
        expectations: dict[str, Any] | None = None,
    ) -> "ValidationSnapshot | None":
        """Export the prepared design or the observed faulty state when supported.

        ``expectations`` is snapshot metadata a failure declares for its faulty
        state, such as ``expected_ospf_router_ids``.
        """
        return None

    def fault_contract_report(
        self, runtime: LabRuntime, contract: ValidationContract
    ) -> "ValidationReport | None":
        """Recheck the original intents after fault injection when supported."""
        return None

    def probe_intent(self) -> ProbeIntent | None:
        """Designed isolation and RTT expectations for fleet-wide reachability probes.

        Scenarios whose healthy baseline intentionally isolates endpoint pairs or
        adds WAN latency override this; the default declares nothing.
        """
        return None

    def post_deploy(self):
        """Run once the lab is deployed and verified."""
        return

    def post_restore(self) -> bool:
        """Resume transient protocols while preserving the running configuration.

        Called for healthy and injected snapshots. Never restore deployment
        defaults: a case image must keep its injected fault. Healthy snapshots
        require full verification when this hook changes protocol state.
        """
        return False

    def seal_baseline(self) -> None:
        """Leave no pristine on-disk baseline that a fault could be diffed against.

        Drops the backend's deploy-time file copies, saves running configurations
        on declared router platforms, and refreshes saved-file metadata on their peers.
        """
        if not self.SEAL_BASELINE:
            return
        from nika.platforms import all_platforms
        from nika.utils.parallel import bounded_parallel_map

        runtime = self.get_runtime()
        runtime.drop_boot_sources()
        for platform in all_platforms():
            if platform.save_baseline_config is None:
                continue
            nodes = (
                self.frr_routers()
                if platform.profile == "frr"
                else sorted(
                    node
                    for node, identity in self.machine_identities.items()
                    if platform.profile in identity.capabilities
                )
            )
            if nodes:
                save_fn = platform.save_baseline_config
                bounded_parallel_map(
                    lambda router, fn=save_fn: fn(runtime, router), nodes
                )
        self.align_saved_configs()

    def align_saved_configs(self) -> None:
        """Refresh saved configurations across declared router platforms."""
        if not self.SEAL_BASELINE:
            return
        import time

        from nika.platforms import all_platforms

        runtime = self.get_runtime()
        timestamp = time.time()
        for platform in all_platforms():
            if platform.align_saved_configs is None:
                continue
            nodes = (
                self.frr_routers()
                if platform.profile == "frr"
                else [
                    node
                    for node, identity in self.machine_identities.items()
                    if platform.profile in identity.capabilities
                ]
            )
            if nodes or platform.profile == "frr":
                platform.align_saved_configs(runtime, nodes, timestamp)

    def business_workload(self) -> "BusinessWorkload | None":
        """Always-on traffic of the scenario's users and services.

        Return ``None`` for a quiet lab. The workload must be symmetric across
        cases: it never depends on a fault. See :mod:`nika.traffic.workload`.
        """
        return None

    def traffic_demands(self) -> dict[tuple[str, str], float] | None:
        """Measured demand between host pairs, keyed ``(src_host, dst_host)``.

        The ``demand`` background traffic pattern replays it
        (:mod:`nika.traffic.profiles`). ``None`` when the scenario has none.
        """
        return None

    def link_probe_target(self, ctx) -> dict[str, str] | None:
        """Choose an on-path link and observer for intermittent faults."""
        return None

    def link_corruption_target(self, ctx) -> dict[str, str] | None:
        """Select a corruption egress when it differs from the flap target."""
        return None

    def link_attachment_target(self, ctx, *, detach: bool) -> dict[str, str] | None:
        """Select a specific attachment for link failure or detachment."""
        return None

    def forwarding_probe_target(
        self, ctx, destination: str | None
    ) -> dict[str, str] | None:
        """Choose the forwarding port and observer for an intermittent fault."""
        return None

    def path_mtu_egress(
        self, rng: Random, routers: list[str], interfaces: dict[str, list[str]]
    ) -> tuple[str, str] | None:
        """Choose an intermediate egress for the path MTU probe."""
        return self.backbone_egress(rng)

    def p4_client_ingresses(self) -> list[dict[str, str]] | None:
        """Programmable switches paired with clients entering through them."""
        return None

    def backbone_egress(self, rng: Random) -> tuple[str, str] | None:
        """Choose a backbone link endpoint, or use the ordinary access path."""
        return None

    def benchmark_link_observers(self, node: str, intf: str) -> dict[str, str] | None:
        """Observer overrides for a candidate link, or None to exclude it."""
        return {}

    def p4_gateway_capability(self) -> "P4GatewayCapability | None":
        """Return the P4 gateway capability adapter when supported."""
        return None

    def p4_fabric_capability(self) -> "P4FabricCapability | None":
        """Return the P4 fabric capability adapter when supported."""
        return None

    def sdn_fabric_capability(self) -> "SdnFabricCapability | None":
        """Return the SDN fabric capability adapter when supported."""
        return None

    def branch_overlay_capability(self) -> "BranchOverlayCapability | None":
        """Return the enterprise branch overlay capability adapter when supported."""
        return None

    def isp_bgp_capability(self) -> "IspBgpCapability | None":
        """Return the ISP BGP capability adapter when supported."""
        return None

    def web_tier_capability(self) -> "WebTierCapability | None":
        """Return the web tier capability adapter when supported."""
        return None

    def k8s_cluster_capability(self) -> "KubernetesClusterCapability | None":
        """Return the Kubernetes cluster capability adapter when supported."""
        return None

    def dhcp_capability(self) -> "DhcpClientCapability | None":
        """Return the DHCP client capability adapter when supported."""
        return None

    def link_symptom_targets(self, node: str, intf: str) -> dict[str, str] | None:
        """Observer and destination whose path crosses the link at ``node:intf``.

        Returns ``{"observer_device": ..., "probe_dst_ip": ...}`` for links the
        scenario's default probe path misses, or ``None`` to keep that path.
        Link-quality failures probe from the observer to the destination.
        """
        return None

    @classmethod
    def path_rate_limit_kbps(cls, device_profile: str | None) -> int | None:
        """Kbit/s that business paths carry at most under ``device_profile``.

        The routers' declared send cap; a scenario that shapes its paths below
        it says so. ``None`` when nothing caps them.
        """
        from nika.platforms.registry import get_platform

        platform = get_platform(device_profile)
        return platform.interface_rate_kbps if platform is not None else None

    def background_rate_limit_kbps(self) -> int | None:
        """Capacity available to background profiles on this deployed lab."""
        limits = [
            self.router_rate_limit_kbps(),
            type(self).path_rate_limit_kbps(getattr(self, "device_profile", None)),
        ]
        return min((limit for limit in limits if limit), default=None)

    def nat_probe_server(self) -> tuple[str, str] | None:
        """An outside ``(node, ipv4)`` Linux server that NATed hosts reach.

        NAT symptom probes listen there. ``None`` makes them use the edge's
        WAN next hop, which must then run Linux.
        """
        return None

    def router_rate_limit_kbps(self) -> int | None:
        """Lowest per-interface send cap of the lab's router platforms, or None.

        Traffic that crosses the routers stays below it
        (``nika.traffic.workload.rate_budget_kbps``).
        """
        from nika.platforms.registry import get_platform, native_kathara_profiles

        capabilities = {
            capability
            for identity in self.machine_identities.values()
            for capability in identity.capabilities
        }
        limits = [
            platform.interface_rate_kbps
            for profile in native_kathara_profiles() & capabilities
            if (platform := get_platform(profile)) is not None
        ]
        return min((limit for limit in limits if limit), default=None)

    def traffic_pod_nodes(self) -> frozenset[str]:
        """Nodes without Python that run traffic programs in Kubernetes pods.

        ``start_traffic_programs`` must start their programs.
        """
        return frozenset()

    def start_traffic_programs(self, workload: "Workload") -> None:
        """Start the prepared business or task programs idempotently."""
        from nika.traffic.workload import start_workload

        start_workload(self.get_runtime(), workload)

    def stop_traffic_programs(self) -> None:
        """Stop task profile programs running outside the hosts."""

    def undeploy(self):
        """Undeploy the lab"""
        runtime = self.runtime or self.get_runtime()
        runtime.destroy()
        self.runtime = None
