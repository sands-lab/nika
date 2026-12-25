import ipaddress

from pydantic import BaseModel, Field

from nika.problems.base import FailureDomain, ProblemBase, build_verify_result
from nika.problems.rca import node_resource
from nika.problems.support.benchmark_targets import choice
from nika.problems.forwarding_encapsulation_policy.p4runtime_helpers import (
    capture_entity,
    restore_entities,
    fabric_misconfig_group_id,
    fabric_table_entry_prefix,
    load_intent,
    run_manager,
)
from nika.problems.forwarding_encapsulation_policy.p4_runtime import (
    attached_endpoints,
    declared_intent,
    endpoint_in,
    intent_drift,
    mismatch,
    route_group_is,
    scope_ping,
    switch_state,
)
from nika.problems.support.p4_oracle import table_read
from nika.problems.support.oracle import OraclePlaybook
from nika.problems.support.p4runtime_writes import p4runtime_write
from nika.utils.logger import system_logger

logger = system_logger


def _fabric_table_entry_target(ctx) -> dict[str, str]:
    """Observer leaf plus an off-leaf web probe on p4_dc_fabric, else any BMv2."""
    if ctx.scenario != "p4_dc_fabric":
        return {"host_name": choice(ctx.rng, ctx.bmv2, ctx.host0)}
    return ctx.rng.choice(_fabric_table_entry_options(ctx))


def _fabric_table_entry_options(ctx):
    model = ctx.net_env.model
    rows = []
    for client in model.client_endpoints():
        # The HTTP probe reaches the remote web endpoint selected for this client.
        _, web, _ = model.probe_endpoints(client.name)
        rows.append(
            {
                "host_name": f"leaf_{client.leaf_id}",
                "observer_device": client.name,
                "probe_dst_ip": web.ip,
            }
        )
    return rows


class _TableEntryParams(BaseModel):
    host_name: str = Field(description="Target BMv2 switch name.")
    observer_device: str | None = None
    probe_dst_ip: str | None = None
    peer_host: str | None = None
    probe_flows: bool = Field(
        default=False,
        description="Probe with fixed-port flows that cover every ECMP path.",
    )

    @property
    def probe_url(self) -> str | None:
        return f"http://{self.probe_dst_ip}/" if self.probe_dst_ip else None


def _gateway_table_entry_probe(problem, parsed):
    """Fill a client-to-service HTTP probe through the faulted entry.

    One end of the pair sits in the faulted prefix. A switch attached to
    neither end carries only the flows its neighbors hash onto it, so the
    probe then uses several fixed-port flows.
    """
    switch = parsed.host_name
    # Only a fabric that declares clients and services has this probe pair.
    model = getattr(problem.net_env, "model", None)
    if (
        parsed.probe_dst_ip
        or parsed.observer_device
        or not getattr(model, "clients", None)
        or not getattr(model, "services", None)
        or switch not in model.fabric_switches()
    ):
        return parsed
    prefix = fabric_table_entry_prefix(
        declared_intent(problem.net_env), switch, problem.scenario_name
    )
    if not prefix:
        return parsed
    network = ipaddress.ip_network(prefix)
    covered = [e for e in model.endpoints if ipaddress.ip_address(e.ip) in network]
    near = [e for e in model.endpoints if e.attached_switch == switch]
    client = next((e for e in covered if e in model.clients), None)
    if client is not None:
        # The VIP can select a different leaf. Request a service directly.
        service = next((e for e in near if e in model.services), model.services[0])
    else:
        service = next((e for e in covered if e in model.services), None)
        if service is None:
            return parsed
        client = next((e for e in near if e in model.clients), model.clients[0])
    # For a gateway target, another gateway's client can reach this service
    # independently. For leaf/spine targets, a service on another leaf can
    # reach this client independently.
    peer_pool = model.clients if switch == client.attached_switch else model.services
    peer = parsed.peer_host or next(
        (e.name for e in peer_pool if e.attached_switch != switch and e not in covered),
        None,
    )
    return parsed.model_copy(
        update={
            "observer_device": client.name,
            "probe_dst_ip": service.ip,
            "peer_host": peer,
            "probe_flows": switch
            not in {client.attached_switch, service.attached_switch},
        }
    )


class P4TableEntryMissingParams(_TableEntryParams):
    """Parameters for removing a P4Runtime forwarding entry."""


class P4TableEntryMissing(ProblemBase):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "path_http"
    symptom_class = "unreachable"
    root_cause_name = "p4_table_entry_missing"
    description = "A required P4 forwarding table entry is missing."
    TAGS: str = ["p4", "p4_runtime"]
    Params = P4TableEntryMissingParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return _fabric_table_entry_target(ctx)

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        if ctx.scenario == "p4_dc_fabric":
            return _fabric_table_entry_options(ctx)
        return super().benchmark_inject_options(ctx, base)

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._cleared_prefix: str | None = None

    def parse_params(self, params=None, **overrides):
        # The failure tests parse their params without resolve_params.
        return _gateway_table_entry_probe(
            self, super().parse_params(params, **overrides)
        )

    def root_cause_resources(self, params: P4TableEntryMissingParams):
        return [node_resource(params.host_name)]

    def inject_fault(self, params: P4TableEntryMissingParams):
        import time

        intent = load_intent(self.runtime)
        prefix = fabric_table_entry_prefix(
            intent, params.host_name, self.scenario_name, params.probe_dst_ip
        )
        if not prefix:
            raise RuntimeError(f"No IPv4 LPM prefix on {params.host_name}")
        self._original_entities = [
            (
                "lpm",
                capture_entity(
                    self.runtime, params.host_name, "ipv4_lpm", "prefix", prefix
                ),
            )
        ]
        written = p4runtime_write(
            self.runtime,
            params.host_name,
            [{"type": "DELETE", "lpm": {"prefix": prefix}}],
            read=True,
        )
        present = any(
            entry.get("prefix") == prefix
            for entry in (written.get("observed") or {}).get("ipv4_lpm") or []
        )
        result = {"ok": written.get("ok"), "prefix": prefix, "present": present}
        if not result["ok"] or present:
            raise RuntimeError(
                f"LPM delete failed for {prefix} on {params.host_name}: {result}"
            )
        self._cleared_prefix = prefix
        # Brief settle so the data plane drops before symptom probes.
        time.sleep(1.0)
        logger.info(
            "Injected fault: deleted P4Runtime LPM %s on %s (%s)",
            prefix,
            params.host_name,
            result,
        )

    def recover_fault(self, params: P4TableEntryMissingParams) -> dict:
        return restore_entities(
            self, params.host_name, getattr(self, "_original_entities", [])
        )

    def verify_fault(self, params: P4TableEntryMissingParams) -> dict:
        """Verify that the selected live P4Runtime entry is absent."""
        intent = load_intent(self.runtime)
        prefix = self._cleared_prefix or fabric_table_entry_prefix(
            intent, params.host_name, self.scenario_name, params.probe_dst_ip
        )
        observed = run_manager(
            self.runtime, "read", "--switch", params.host_name, timeout=60
        )
        switch_state = (observed.get("switches") or {}).get(params.host_name) or {}
        entries = switch_state.get("ipv4_lpm") or []
        # Require a successful read that still shows other routes; an empty
        # switch view would false-verify "prefix absent" on a failed read.
        readable = bool(switch_state) and len(entries) >= 1
        present = any(entry.get("prefix") == prefix for entry in entries)
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=readable and not present,
            details={
                "params.host_name": params.host_name,
                "prefix": prefix,
                "present": present,
                "readable": readable,
                "ipv4_lpm": entries,
            },
        )

    def oracle_playbook(self, params: P4TableEntryMissingParams) -> OraclePlaybook:
        switch = params.host_name
        intent = declared_intent(self.net_env)
        prefix = fabric_table_entry_prefix(
            intent, switch, self.scenario_name, params.probe_dst_ip
        )
        local = [e["name"] for e in attached_endpoints(intent, switch)]
        dst = endpoint_in(intent, prefix, exclude=local)

        def route_gone(rows: list[dict]) -> bool:
            import ipaddress

            routes = []
            for row in rows:
                match = row["match"].get("dstAddr")
                if isinstance(match, list) and len(match) == 2:
                    try:
                        match = str(
                            ipaddress.IPv4Network(
                                f"{ipaddress.IPv4Address(match[0])}/{ipaddress.IPv4Address(match[1])}",
                                strict=False,
                            )
                        )
                    except ValueError:
                        match = str(match)
                routes.append(str(match))
            return bool(routes) and prefix not in routes

        return OraclePlaybook(
            finding=(
                f"The ipv4_lpm entry for {prefix} is missing on {switch}, so "
                "traffic to that prefix misses the route lookup and is dropped."
            ),
            steps=[
                *scope_ping(intent, switch, dst),
                intent_drift(switch, "ipv4_lpm"),
                table_read(
                    switch,
                    "ipv4_lpm",
                    f"{switch} still programs other routes but none for {prefix}",
                    route_gone,
                    f"List the live ipv4_lpm entries on {switch}.",
                ),
            ],
        )


class P4TableEntryMisconfigParams(_TableEntryParams):
    """Parameters for changing a P4Runtime forwarding entry."""


class P4TableEntryMisconfig(ProblemBase):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "path_http"
    symptom_class = "unreachable"
    root_cause_name = "p4_table_entry_misconfig"
    description = "A P4 forwarding table entry is misconfigured."
    TAGS: str = ["p4", "p4_runtime"]
    Params = P4TableEntryMisconfigParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return _fabric_table_entry_target(ctx)

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        if ctx.scenario == "p4_dc_fabric":
            return _fabric_table_entry_options(ctx)
        return super().benchmark_inject_options(ctx, base)

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._misconfig_details: dict | None = None

    def parse_params(self, params=None, **overrides):
        # The failure tests parse their params without resolve_params.
        return _gateway_table_entry_probe(
            self, super().parse_params(params, **overrides)
        )

    def root_cause_resources(self, params: P4TableEntryMisconfigParams):
        return [node_resource(params.host_name)]

    def inject_fault(self, params: P4TableEntryMisconfigParams):
        intent = load_intent(self.runtime)
        prefix = fabric_table_entry_prefix(
            intent, params.host_name, self.scenario_name, params.probe_dst_ip
        )
        if prefix is None:
            raise RuntimeError(f"No IPv4 LPM prefix on {params.host_name}")
        other = fabric_misconfig_group_id(
            intent, params.host_name, prefix, self.scenario_name
        )
        if other is None:
            raise RuntimeError(
                f"No alternate ActionSelector group on {params.host_name}"
            )
        self._original_entities = [
            (
                "lpm",
                capture_entity(
                    self.runtime, params.host_name, "ipv4_lpm", "prefix", prefix
                ),
            )
        ]
        result = p4runtime_write(
            self.runtime,
            params.host_name,
            [
                {"type": "DELETE", "lpm": {"prefix": prefix}},
                {"lpm": {"prefix": prefix, "group_id": int(other)}},
            ],
            sequential=True,
        )
        if not result.get("ok"):
            raise RuntimeError(
                f"LPM rewrite failed for {prefix} on {params.host_name}: {result}"
            )
        self._misconfig_details = {
            "prefix": prefix,
            "group_id": int(other),
            "result": result,
        }
        logger.info(
            "Injected fault: misconfigured P4Runtime LPM %s on %s -> group %s",
            prefix,
            params.host_name,
            other,
        )

    def recover_fault(self, params: P4TableEntryMisconfigParams) -> dict:
        return restore_entities(
            self, params.host_name, getattr(self, "_original_entities", [])
        )

    def verify_fault(self, params: P4TableEntryMisconfigParams) -> dict:
        """Verify that the selected live P4Runtime entry uses the wrong group."""
        intent = load_intent(self.runtime)
        details = self._misconfig_details or {}
        prefix = details.get("prefix") or fabric_table_entry_prefix(
            intent, params.host_name, self.scenario_name, params.probe_dst_ip
        )
        group_id = details.get("group_id")
        if group_id is None and prefix:
            group_id = fabric_misconfig_group_id(
                intent, params.host_name, prefix, self.scenario_name
            )
        observed = run_manager(
            self.runtime, "read", "--switch", params.host_name, timeout=60
        )
        entries = (observed.get("switches") or {}).get(params.host_name, {}).get(
            "ipv4_lpm"
        ) or []
        got = next((entry for entry in entries if entry.get("prefix") == prefix), None)
        verified = (
            got is not None
            and prefix is not None
            and group_id is not None
            and int(got.get("group_id") or -1) == int(group_id)
        )
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=verified,
            details={
                "params.host_name": params.host_name,
                "prefix": prefix,
                "expected_group_id": group_id,
                "observed": got,
            },
        )

    def oracle_playbook(self, params: P4TableEntryMisconfigParams) -> OraclePlaybook:
        switch = params.host_name
        intent = declared_intent(self.net_env)
        prefix = fabric_table_entry_prefix(
            intent, switch, self.scenario_name, params.probe_dst_ip
        )
        wrong = fabric_misconfig_group_id(intent, switch, prefix, self.scenario_name)
        intended = next(
            int(e["group_id"])
            for e in intent["switches"][switch]["ipv4_lpm"]
            if e["prefix"] == prefix
        )
        local = [e["name"] for e in attached_endpoints(intent, switch)]
        dst = endpoint_in(intent, prefix, exclude=local)

        return OraclePlaybook(
            finding=(
                f"The ipv4_lpm entry for {prefix} on {switch} points at selector "
                f"group {wrong} instead of {intended}, so that traffic leaves "
                "toward the wrong next hop."
            ),
            steps=[
                *scope_ping(intent, switch, dst),
                intent_drift(switch, "ipv4_lpm"),
                switch_state(
                    switch,
                    f"Read the routes on {switch} (intent: {prefix} uses group "
                    f"{intended}).",
                    route_group_is(prefix, int(wrong)),
                    mismatch(switch, "ipv4_lpm"),
                ),
            ],
        )
