import ipaddress
import re

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.rca.inventory import linked_routers
from nika.failures.routing_control_plane import ospf_oracle
from nika.failures.support.frr import FRR_CONF, frr_config_command, frr_save_config
from nika.failures.support.oracle import OraclePlaybook
from nika.failures.support.ospf import (
    frr_full_adjacencies,
    full_frr_neighbors,
    ospf_health,
    ospf_route_prefixes,
    routing_restored,
    srl_ospf_interface,
    srl_restore_lines,
)
from nika.failures.support.ospf_config import (
    OSPF_BLOCK_RANGE,
    frr_binding_views,
    ospf_area_bindings,
)
from nika.failures.support.srlinux import srl_api
from nika.platforms.fault_ops import (
    native_fault_ops,
    native_router_profile,
    platform_fault_ops,
)
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.polling import wait_until


def _frr_binding(kind: str, binding: str, area: str) -> tuple[str, str]:
    if kind == "network":
        return "router ospf", f"network {binding} area {area}"
    return f"interface {binding}", f"ip ospf area {area}"


class OSPFNeighborMissingParams(BaseModel):
    """Parameters for injecting an OSPF neighbor missing fault."""

    host_name: str = Field(description="Target router host name.")


class OSPFNeighborMissing(HostFailure):
    """One OSPF interface loses its protocol binding and stops sending Hellos.

    RFC 2328 section 9.2 describes interface activation; section 10.3 expires
    the neighbor after its inactivity timer. Remove a binding covering exactly
    one Full adjacency, preserving the other bindings and node ground truth.
    https://www.rfc-editor.org/rfc/rfc2328#section-9.2
    SR Linux OSPF instance and interface configuration:
    https://documentation.nokia.com/srlinux/24-10/books/routing-protocols/ospf.html
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.routing_control_plane import ospf_probes as probes

        return CustomProbes(baseline=probes.ospf_baseline, symptom=probes.ospf_one_lost)

    root_cause_name = "ospf_neighbor_missing"
    description = "Expected OSPF neighbor adjacency is missing."
    effect_protocol = "ospf"

    TAGS = ["ospf"]
    supported_backends = ("kathara", "containerlab")
    native_router_operations = frozenset(
        {
            "ospf_neighbors",
            "ospf_bindings",
            "remove_ospf_binding",
            "ipv4_addresses",
            "ospf_routes",
            "save_config",
            "restore_config",
        }
    )

    Params = OSPFNeighborMissingParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": ctx.router0}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.failures.support.benchmark_targets import require_node_capability

        require_node_capability(
            ctx, cls.root_cause_name, inject.get("host_name"), "ospf"
        )

    def _uses_srl(self, host: str) -> bool:
        return (
            getattr(self.net_env, "backend", None) == "containerlab"
            and native_router_profile(self.net_env, host) != "sonic"
        )

    def _single_adjacency_binding(self, host: str) -> tuple[str, str, str]:
        """Select one network or interface binding covering exactly one Full peer."""
        config = self.runtime.exec(host, "vtysh -c 'show running-config'")
        statements, interfaces = ospf_area_bindings(config)
        raw = self.runtime.exec(host, "vtysh -c 'show ip ospf neighbor json'")
        adjacencies = frr_full_adjacencies(raw)
        self._frr_neighbors = set(adjacencies)
        full_peers = []
        for _, iface_name in adjacencies:
            try:
                interface, address = iface_name.split(":", 1)
                full_peers.append((interface, ipaddress.ip_address(address)))
            except ValueError:
                continue
        local_ips = [address for _, address in full_peers]
        for prefix, area in statements:
            network = ipaddress.ip_network(prefix, strict=False)
            if sum(ip in network for ip in local_ips) == 1:
                return "network", prefix, area
        for interface, area in interfaces:
            if (
                sum(peer_interface == interface for peer_interface, _ in full_peers)
                == 1
            ):
                return "interface", interface, area
        raise RuntimeCapabilityError(
            f"{type(self).__name__}: no OSPF binding on {host!r} covers exactly one Full adjacency."
        )

    def oracle_playbook(self, params: OSPFNeighborMissingParams) -> OraclePlaybook:
        host = params.host_name
        return ospf_oracle.neighbor_playbook(
            self.net_env, host, linked_routers(self.net_env, host)
        )

    def inject_fault(self, params: OSPFNeighborMissingParams):
        host = params.host_name
        if self._uses_srl(host):
            self._srl_health = ospf_health(self, host)
            neighbors = platform_fault_ops(
                self, host, "ospf_neighbors"
            ).ospf_neighbors()
            interface = next(
                (
                    n.interface
                    for n in neighbors
                    if n.state.lower().startswith("full")
                    and sum(r.interface == n.interface for r in neighbors) == 1
                ),
                None,
            )
            if interface is None:
                raise RuntimeCapabilityError(f"No single Full OSPF adjacency on {host}")
            path, binding = srl_ospf_interface(self, host, interface, state=False)
            self._srl_binding = path, binding
            self._srl_restore = srl_restore_lines(srl_api(self.runtime), host, path)
            if not self._srl_restore:
                raise RuntimeCapabilityError(
                    f"Unreadable OSPF binding on {host}:{interface}"
                )
            self._srl_before = srl_api(self.runtime).srl_protocol_instance(
                host, "ospf", state=False
            )
            srl_api(self.runtime).srl_configure(host, f"delete {path}")
            return
        self._original_routes = ospf_route_prefixes(self, host, selected=False)
        ops = native_fault_ops(self, host, "remove_ospf_binding")
        if ops is not None:
            neighbors = [
                n for n in ops.ospf_neighbors() if n.state.lower().startswith("full")
            ]
            bindings = ops.ospf_bindings()
            binding = next(
                (
                    key
                    for key, interfaces in bindings.items()
                    if sum(n.interface in interfaces for n in neighbors) == 1
                ),
                None,
            )
            if binding is None:
                raise RuntimeCapabilityError(
                    f"No OSPF binding on {host!r} covers exactly one Full adjacency."
                )
            self._saved_config = ops.save_config()
            self._native_bindings = bindings
            self._native_neighbors = {
                (n.router_id, n.address, n.interface) for n in neighbors
            }
            self._dropped_native_binding = binding
            ops.remove_ospf_binding(binding)
            return
        # Drop the one binding that brings a single adjacency into OSPF, the
        # way a deleted ``network`` line loses that neighbor and only it. The
        # startup file loses the line too, leaving no commented-out line that
        # points at the change.
        kind, binding, area = self._single_adjacency_binding(host)
        context, statement = _frr_binding(kind, binding, area)
        self.runtime.exec(host, frr_config_command(context, f"no {statement}"))
        if kind == "network":
            line = statement.replace(".", "\\.").replace("/", "\\/")
            edit = f"{OSPF_BLOCK_RANGE} {{/^[[:space:]]+{line}[[:space:]]*$/d}}"
        else:
            edit = (
                f"/^interface {re.escape(binding)}$/,/^[^[:space:]!#]/ "
                f"{{/^[[:space:]]*ip ospf area {re.escape(area)}$/d}}"
            )
        self.runtime.exec(host, f"sed -i -E '{edit}' {FRR_CONF}")
        self._dropped_binding = (kind, binding, area)
        self.logger.info(
            f"Injected OSPF neighbor missing on {host} "
            f"(removed {kind} binding {binding} area {area})."
        )

    def effect_intents(self, node, intents):
        binding = getattr(self, "_dropped_binding", None)
        if not binding:
            return intents
        kind, value, _area = binding
        if kind == "interface":
            plan = getattr(self.net_env, "plan", None)
            if plan is None:
                raise RuntimeCapabilityError(
                    f"{type(self).__name__}: routing plan unavailable"
                )
            (value,) = (
                iface.address
                for router in plan.nodes
                if router.device_name == node
                for iface in router.interfaces
                if iface.name == value
            )
        elif kind != "network":
            raise ValueError(f"Unknown OSPF binding {kind!r}")
        network = ipaddress.ip_network(value, strict=False)
        affected = [
            i
            for i in intents
            if ipaddress.ip_address(
                i.adjacency.local_address
                if i.adjacency.local_node == node
                else i.adjacency.remote_address
            )
            in network
        ]
        if len(affected) != 1:
            raise ValueError(
                "Removed OSPF binding must cover exactly one declared adjacency"
            )
        return affected

    def verify_fault(self, params: OSPFNeighborMissingParams) -> dict:
        """Verify one OSPF binding is gone while the other bindings remain."""
        host = params.host_name
        if self._uses_srl(host):
            from copy import deepcopy

            expected = deepcopy(self._srl_before)
            _, binding = self._srl_binding
            for area in expected["area"]:
                area["interface"] = [
                    i
                    for i in area["interface"]
                    if i["interface-name"] != binding["interface-name"]
                ]
            running = srl_api(self.runtime).srl_protocol_instance(
                host, "ospf", state=False
            )
            return build_verify_result(
                self,
                running == expected,
                {
                    "host": host,
                    "removed_interface": binding["interface-name"],
                },
            )
        ops = native_fault_ops(self, host, "ospf_bindings")
        if ops is not None:
            before = getattr(self, "_native_bindings", {})
            dropped = getattr(self, "_dropped_native_binding", None)
            running = ops.ospf_bindings()
            return build_verify_result(
                self,
                bool(dropped)
                and running == {k: v for k, v in before.items() if k != dropped},
                {
                    "host": host,
                    "dropped_binding": dropped,
                    "bindings_before": len(before),
                    "bindings_after": len(running),
                },
            )
        dropped = getattr(self, "_dropped_binding", None)
        kind, binding, area = dropped or (None, None, None)
        (saved_networks, saved_interfaces), (networks, interfaces) = frr_binding_views(
            self.runtime, host
        )
        # Each view has at most one binding style. Both must retain the same
        # nonempty set of bindings of the original style after the deletion.
        remaining = interfaces if kind == "interface" else networks
        verified = (
            kind in ("network", "interface")
            and bool(remaining)
            and (binding, area) not in remaining
            and set(saved_networks) == set(networks)
            and set(saved_interfaces) == set(interfaces)
        )
        return build_verify_result(
            self,
            verified,
            {
                "host": host,
                "dropped_network": [binding, area] if kind == "network" else None,
                "dropped_interface_binding": (
                    [binding, area] if kind == "interface" else None
                ),
                "running_network_count": len(networks),
                "running_interface_binding_count": len(interfaces),
            },
        )

    def recover_fault(self, params: OSPFNeighborMissingParams) -> dict:
        """Restore the binding and wait for Full neighbors and OSPF-learned routes."""
        host = params.host_name
        if self._uses_srl(host):
            saved = getattr(self, "_srl_binding", None)
            if not saved:
                return {"verified": False, "details": {"error": "no_saved_binding"}}
            _, binding = saved
            # Restore the exact authored subtree, including metrics and timers.
            srl_api(self.runtime).srl_configure(host, *self._srl_restore)

            return {
                "verified": wait_until(
                    lambda: routing_restored(self, {host: self._srl_health}),
                    120,
                    interval_s=3,
                ),
                "details": {
                    "host": host,
                    "restored_interface": binding["interface-name"],
                },
            }
        ops = native_fault_ops(self, host, "restore_config")
        if ops is not None:
            saved = getattr(self, "_saved_config", None)
            if not saved:
                return {"verified": False, "details": {"error": "no_saved_config"}}
            ops.restore_config(saved)
        else:
            dropped = getattr(self, "_dropped_binding", None)
            if not dropped:
                return {"verified": False, "details": {"error": "no_saved_binding"}}
            self.runtime.exec(host, frr_config_command(*_frr_binding(*dropped)))
            frr_save_config(self.runtime, host)

        def healthy():
            if ops is not None:
                # Restoring RouterOS templates can allocate new internal IDs.
                peers_ok = self._native_neighbors == {
                    (n.router_id, n.address, n.interface)
                    for n in ops.ospf_neighbors()
                    if n.state.lower().startswith("full")
                }
            else:
                raw = self.runtime.exec(host, "vtysh -c 'show ip ospf neighbor json'")
                peers_ok = (
                    bool(self._frr_neighbors)
                    and full_frr_neighbors(raw) == self._frr_neighbors
                )
            return peers_ok and self._original_routes <= ospf_route_prefixes(
                self, host, selected=False
            )

        ok = wait_until(healthy, 120, interval_s=3)
        return {
            "verified": ok,
            "details": {
                "host": host,
                "adjacencies_restored": ok,
                "original_route_count": len(self._original_routes),
                "routes_restored": ok,
            },
        }
