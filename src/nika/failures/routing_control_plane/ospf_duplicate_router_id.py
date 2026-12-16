import ipaddress
import json
import re
from dataclasses import replace

from pydantic import BaseModel, Field

from nika.failures.base import CustomProbes, Failure, FailureDomain, build_verify_result
from nika.failures.rca import node_resource
from nika.failures.support import oracle
from nika.failures.support.frr import FRR_CONF, frr_config_command
from nika.failures.support.ospf import ospf_health, routing_restored
from nika.failures.support.ospf_config import (
    OSPF_BLOCK_RANGE,
    ospf_area_bindings,
    ospf_block,
)
from nika.failures.support.ospf_topology import ospf_area_peers, ospf_router_links
from nika.failures.support.polling import wait_until
from nika.failures.support.router_ops import (
    native_fault_ops,
    native_router_profile,
    profile_routes_with_frr,
    srl_api,
)
from nika.runtime.base import RuntimeCapabilityError
from nika.service.containerlab.srl_api import srl_instance

_ROUTER_ID_LINE_RE = r"^[[:space:]]*(ospf )?router-id "


def _ospf_router_id(raw_json: str) -> str | None:
    try:
        return json.loads(raw_json).get("routerId")
    except (ValueError, AttributeError):
        return None


class OSPFDuplicateRouterIdParams(BaseModel):
    """Parameters for injecting an OSPF router ID that another router already uses."""

    host_name: str = Field(description="Target router host name.")


class OSPFDuplicateRouterId(Failure):
    """The router takes the OSPF router ID of another router in its area.

    With a non-adjacent router, both originate a router-LSA under the same
    ID. They may re-flood it against each other for a few minutes. Different
    observers can retain different versions while the LSAs compete. Routes
    to the two routers' subnets can withdraw or change repeatedly while
    adjacencies stay Full. Which routes disappear depends on LSA timing. With a
    neighbor, the neighbor ignores hellos that carry its own ID and the
    adjacency never forms. Inject prefers the lowest non-adjacent router ID
    in the target's areas and otherwise takes the lowest neighbor ID, so the
    choice is reproducible. See Cisco, "Troubleshooting Duplicate Router IDs
    with OSPF":
    https://www.cisco.com/c/en/us/support/docs/ip/open-shortest-path-first-ospf/23862-duplicate-router-id-ospf.html
    SR Linux OSPF instance and interface configuration:
    https://documentation.nokia.com/srlinux/24-10/books/routing-protocols/ospf.html
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.validation.symptom import routing_probes as probes

        return CustomProbes(
            baseline=probes.ospf_stub_baseline, symptom=probes.ospf_stubs_withdrawn
        )

    root_cause_name = "ospf_duplicate_router_id"
    root_cause_resource_match = "any"
    CONFUSABLE_WITH = ("ospf_neighbor_missing",)
    description = "OSPF router ID duplicates the router ID of another router."
    effect_protocol = "ospf"
    effect_required_sanity = "ospf_router_ids"
    TAGS = ["ospf"]
    supported_backends = ("kathara", "containerlab")
    Params = OSPFDuplicateRouterIdParams
    native_router_operations = frozenset(
        {
            "ospf_router_id",
            "ospf_router_lsa_ids",
            "ospf_neighbor_ids",
            "ospf_neighbors",
            "set_ospf_router_id",
            "ospf_routes",
            "connected_routes",
            "save_config",
            "restore_config",
        }
    )

    @classmethod
    def benchmark_inject_params(cls, ctx):
        from nika.failures.support.benchmark_targets import choice

        if cls._has_declared_stub(ctx.net_env, ctx.router0):
            return {"host_name": ctx.router0}
        targets = [r for r in ctx.routers if cls._has_declared_stub(ctx.net_env, r)]
        return {"host_name": choice(ctx.rng, targets, ctx.router0)}

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        from nika.failures.support.benchmark_targets import node_target_options

        return node_target_options(cls, ctx, base, node=base["host_name"])

    @staticmethod
    def _has_declared_stub(net_env, host: str) -> bool:
        from nika.net_env.native_routers import router_sketches

        plan = getattr(net_env, "plan", None)
        if plan is not None:
            return plan.igp == "ospf" and any(
                node.device_name == host
                and any(not interface.passive for interface in node.interfaces)
                for node in plan.nodes
            )
        design = getattr(net_env, "routing_design", None)
        if design is not None:
            router = design.routers.get(host)
            if router is None:
                return False
            connected = {
                name: {
                    ipaddress.ip_interface(i.address).network for i in peer.interfaces
                }
                for name, peer in design.routers.items()
            }
            networks = router.ospf_networks
        else:
            sketches = router_sketches(net_env)
            connected = {
                name: {
                    ipaddress.ip_interface(cidr).network
                    for cidr in re.findall(r"ip addr add ([0-9./]+) dev", startup)
                }
                for name, (_, startup) in sketches.items()
            }
            networks, _ = ospf_area_bindings(sketches.get(host, ("", ""))[0])

        own = connected.get(host, set())
        others = set().union(
            *(prefixes for r, prefixes in connected.items() if r != host)
        )
        areas = [ipaddress.ip_network(network) for network, _ in networks]
        return any(
            prefix.network_address in area and prefix.broadcast_address in area
            for prefix in own - others
            for area in areas
        )

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.failures.support.benchmark_targets import require_node_capability

        host = inject.get("host_name")
        require_node_capability(ctx, cls.root_cause_name, host, "ospf")
        if not host or not cls._has_declared_stub(ctx.net_env, host):
            raise ValueError(
                f"{cls.root_cause_name} needs a router with an OSPF stub subnet"
            )
        try:
            cls._declared_twin(ctx.net_env, host)
        except RuntimeCapabilityError as exc:
            raise ValueError(str(exc)) from exc

    def root_cause_resources(self, params: OSPFDuplicateRouterIdParams):
        return [
            node_resource(params.host_name),
            node_resource(self._declared_twin(self.net_env, params.host_name)),
        ]

    @staticmethod
    def _declared_twin(net_env, host):
        from nika.net_env.native_routers import router_sketches

        links = ospf_router_links(net_env)
        peers = {
            right if left == host else left
            for (left, _), (right, _) in links
            if host in {left, right}
        }
        plan = getattr(net_env, "plan", None)
        if plan is not None:
            ids = {node.device_name: node.router_id for node in plan.nodes}
            component = {host}
            pending = [host]
            graph = {}
            for (left, _), (right, _) in links:
                graph.setdefault(left, set()).add(right)
                graph.setdefault(right, set()).add(left)
            while pending:
                current = pending.pop()
                for peer in graph.get(current, set()) - component:
                    component.add(peer)
                    pending.append(peer)
            candidates = component - {host}
        else:
            ids = {}
            for name, (config, _) in router_sketches(net_env).items():
                match = re.search(r"(?:ospf )?router-id ([0-9.]+)", config)
                if match:
                    ids[name] = match[1]
            candidates = ospf_area_peers(net_env, host) & ids.keys()
        candidates = (candidates - peers) or (candidates & peers)
        if not candidates:
            raise RuntimeCapabilityError(
                f"No declared OSPF router shares an area with {host!r}"
            )
        return min(candidates, key=lambda name: ipaddress.ip_address(ids[name]))

    def oracle_playbook(
        self, params: OSPFDuplicateRouterIdParams
    ) -> oracle.OraclePlaybook:
        from nika.net_env.native_routers import router_sketches

        host = params.host_name
        routers = sorted(self.net_env.routers or router_sketches(self.net_env))
        observations = {}

        def read_id(output, node):
            if (
                getattr(self.net_env, "backend", None) == "containerlab"
            ) and native_router_profile(self.net_env, node) is None:
                return srl_instance(output, "ospf").get("router-id")
            match = re.search(
                r"Router ID[: ]+(\d+\.\d+\.\d+\.\d+)|with ID (\d+\.\d+\.\d+\.\d+)|router-id=(\d+\.\d+\.\d+\.\d+)",
                output,
                re.I,
            )
            return next((g for g in match.groups() if g), None) if match else None

        steps = []
        for router in [host, *(r for r in routers if r != host)]:

            def remember(output, node=router):
                observations[node] = read_id(output, node)
                return observations[node] is not None

            steps.append(
                oracle.router_cli(
                    self.net_env,
                    router,
                    f"Read the live OSPF router ID on {router}.",
                    oracle.Check(
                        "the running OSPF process reports its router ID", remember
                    ),
                    frr=oracle.vtysh("show ip ospf"),
                    iosxr_command="show ospf",
                    routeros_command="/routing/ospf/instance/print terse where version=2 and !disabled",
                    srl_command="info from state network-instance default protocols ospf instance * router-id | as json",
                    attempts=12,
                    interval_sec=10,
                )
            )
        last = steps[-1]

        def duplicate(output):
            last.expect(output)
            own = observations.get(host)
            return bool(
                own and any(r != host and rid == own for r, rid in observations.items())
            )

        steps[-1] = replace(
            last,
            expect=oracle.Check(
                "distinct routers report the same live OSPF router ID, distinguishing an ID collision from timer or area disagreement",
                duplicate,
            ),
            evidence=True,
        )
        return oracle.OraclePlaybook(
            finding=f"{host} shares its running OSPF router ID with another router.",
            steps=steps,
        )

    def _router_id(self, host: str) -> str | None:
        ops = native_fault_ops(self, host, "ospf_router_id")
        if ops is not None:
            return ops.ospf_router_id()
        if getattr(self.net_env, "backend", None) == "containerlab":
            return srl_api(self.runtime).srl_protocol_instance(host, "ospf")[
                "router-id"
            ]
        return _ospf_router_id(
            self.runtime.exec(host, "vtysh -c 'show ip ospf json' 2>/dev/null")
        )

    def _set_router_id(self, host: str, router_id: str | None) -> None:
        """Apply ``router_id`` (``None``: derive it) to ospfd and frr.conf."""
        if (
            getattr(self.net_env, "backend", None) == "containerlab"
        ) and native_router_profile(self.net_env, host) is None:
            instance = srl_api(self.runtime).srl_protocol_instance(
                host, "ospf", state=False
            )
            srl_api(self.runtime).srl_configure(
                host,
                f"/network-instance default protocols ospf instance {instance['name']} router-id {router_id}",
            )
            return
        line = f"ospf router-id {router_id}" if router_id else "no ospf router-id"
        self.runtime.exec(host, frr_config_command("router ospf", line))
        # A new router ID takes effect only when the OSPF process restarts.
        self.runtime.exec(host, "vtysh -c 'clear ip ospf process' >/dev/null 2>&1")
        if router_id is None:
            edit = f"'{OSPF_BLOCK_RANGE} {{/{_ROUTER_ID_LINE_RE}/d}}'"
        elif self._file_has_router_id:
            edit = f"'{OSPF_BLOCK_RANGE} s/{_ROUTER_ID_LINE_RE}\\S+/ \\1router-id {router_id}/'"
        else:
            edit = f"'/^router ospf$/a\\ ospf router-id {router_id}'"
        self.runtime.exec(host, f"sed -i -E {edit} {FRR_CONF}")

    def effect_intents(self, node, intents):
        # Non-neighbors can originate conflicting LSAs with every session up.
        # The exact router ID inventory proves the collision in either case.
        twin = self._twin_host
        if twin == node:
            raise ValueError("An OSPF collision requires two routers")
        return [
            i
            for i in intents
            if twin in {i.adjacency.local_node, i.adjacency.remote_node}
        ]

    def effect_snapshot_expectations(self):
        plan = getattr(self.net_env, "plan", None)
        if plan is None:
            raise RuntimeCapabilityError(
                f"{type(self).__name__}: routing plan unavailable"
            )
        nodes = plan.nodes
        ids = {node.device_name: node.router_id for node in nodes}
        if len(set(ids.values())) != len(ids):
            raise ValueError("Baseline OSPF router IDs must be unique")
        params = self._resolved_params
        host_name = getattr(params, "host_name", None)
        if not isinstance(host_name, str) or not host_name:
            raise RuntimeError(
                f"{type(self).__name__}: fault parameters are not resolved"
            )
        ids[host_name] = ids[self._twin_host]
        return {"expected_ospf_router_ids": ids}

    def inject_fault(self, params: OSPFDuplicateRouterIdParams):
        own = self._router_id(params.host_name)
        if not own:
            raise RuntimeCapabilityError(
                f"{type(self).__name__}: OSPF is not running on {params.host_name!r}."
            )
        self._twin_host = self._declared_twin(self.net_env, params.host_name)
        self.duplicate_router_id = self._router_id(self._twin_host)
        if not self.duplicate_router_id:
            raise RuntimeCapabilityError(
                f"OSPF router ID unavailable on {self._twin_host}"
            )
        self._healthy_router_id = own
        self._healthy_routing = {
            host: ospf_health(self, host)
            for host in (params.host_name, self._twin_host)
            if host is not None
        }
        ops = native_fault_ops(self, params.host_name, "set_ospf_router_id")
        if ops is not None:
            self._saved_config = ops.save_config()
            self._orig_router_id = own
            ops.set_ospf_router_id(self.duplicate_router_id)
            return
        if getattr(self.net_env, "backend", None) == "containerlab":
            self._orig_router_id = own
            self._set_router_id(params.host_name, self.duplicate_router_id)
            return
        config = self.runtime.exec(params.host_name, f"cat {FRR_CONF}")
        self._file_has_router_id = bool(
            re.search(r"^\s*(ospf )?router-id ", ospf_block(config), re.M)
        )
        self._orig_router_id = own if self._file_has_router_id else None
        self._set_router_id(params.host_name, self.duplicate_router_id)
        self.logger.info(
            f"Injected OSPF router ID {self.duplicate_router_id} on "
            f"{params.host_name} (was {own})."
        )

    def verify_fault(self, params: OSPFDuplicateRouterIdParams) -> dict:
        expected = getattr(self, "duplicate_router_id", None)
        running = self._router_id(params.host_name)
        return build_verify_result(
            self,
            expected is not None and running == expected,
            {
                "host": params.host_name,
                "running_router_id": running,
                "duplicate_router_id": expected,
            },
        )

    def recover_fault(self, params: OSPFDuplicateRouterIdParams) -> dict:
        baseline = getattr(self, "_healthy_routing", None)
        if not baseline:
            return {"verified": False, "details": {"error": "no_healthy_baseline"}}
        ops = native_fault_ops(self, params.host_name, "restore_config")
        if ops is not None:
            saved = getattr(self, "_saved_config", None)
            if saved:
                if not self._orig_router_id:
                    return {
                        "verified": False,
                        "details": {"error": "no_original_router_id"},
                    }
                ops.set_ospf_router_id(self._orig_router_id)
                ops.restore_config(saved)
        else:
            self._set_router_id(
                params.host_name, getattr(self, "_orig_router_id", None)
            )
        # The twin that originally owned this ID can keep a stale LSA until
        # its OSPF process restarts, so stub prefixes never return.
        twin = getattr(self, "_twin_host", None)
        if twin:
            twin_ops = (
                native_fault_ops(self, twin, "frr_shell")
                if profile_routes_with_frr(native_router_profile(self.net_env, twin))
                else None
            )
            command = "vtysh -c 'clear ip ospf process' >/dev/null 2>&1"
            if twin_ops is not None:
                twin_ops.frr_shell(command)
            elif (
                getattr(self.net_env, "backend", None) != "containerlab"
                and native_router_profile(self.net_env, twin) is None
            ):
                self.runtime.exec(twin, command)

        def healthy():
            if self._router_id(params.host_name) != self._healthy_router_id:
                return False
            return routing_restored(self, baseline)

        restored = wait_until(healthy, 240, interval_s=3)
        running = self._router_id(params.host_name)
        return {
            "verified": restored and running == self._healthy_router_id,
            "details": {"host": params.host_name, "running_router_id": running},
        }
