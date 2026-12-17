"""P4Runtime / ActionSelector failures for shared P4 forwarding intent."""

from __future__ import annotations

import copy
import json
import re

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.forwarding_encapsulation_policy.p4_runtime_helpers import (
    _BLACKHOLE_P4,
    CONTROLLER,
    CONTROLLER_LOG,
    _host_route_filler,
    attached_endpoints,
    bmv2_running,
    declared_intent,
    endpoint_in,
    group_has,
    intent_drift,
    member_defined,
    member_port_is,
    mismatch,
    partial_write_intent,
    route_group_is,
    scope_ping,
    switch_state,
)
from nika.failures.support.benchmark_targets import (
    bmv2_leaves,
    choice,
)
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    all_of,
    contains,
    lacks,
    p4rt,
    shell,
)
from nika.failures.support.p4_oracle import bmv2_ports, p4rt_json, summary_regex
from nika.failures.support.p4_runtime import (
    BAD_PORT as _BAD_PORT,
)
from nika.failures.support.p4_runtime import (
    capture_entity,
    capture_switch,
    load_blackhole_pipeline,
    load_intent,
    lpm_capacity,
    partial_write_routes,
    probe_table_capacity,
    remove_staged_pipeline,
    restore_entities,
    restore_switch,
    run_manager,
    table_capacity_command,
    table_capacity_rejected,
)
from nika.failures.support.p4_runtime import (
    ecmp_target as _ecmp_target,
)
from nika.net_env.utils.kathara.p4runtime_writes import p4runtime_write, require_ok
from nika.utils.logger import system_logger

logger = system_logger

__all__ = [
    "CONTROLLER",
    "CONTROLLER_LOG",
    "P4ActionSelectorMemberMisconfig",
    "P4ActionSelectorMemberMisconfigParams",
    "P4EcmpGroupMemberMissing",
    "P4EcmpGroupMemberMissingParams",
    "P4RuntimePartialWrite",
    "P4RuntimePartialWriteParams",
    "P4RuntimePipelineMismatch",
    "P4RuntimePipelineMismatchParams",
    "P4TableResourceExhaustion",
    "P4TableResourceExhaustionParams",
    "_BLACKHOLE_P4",
    "attached_endpoints",
    "bmv2_running",
    "declared_intent",
    "endpoint_in",
    "group_has",
    "intent_drift",
    "member_defined",
    "member_port_is",
    "mismatch",
    "partial_write_intent",
    "route_group_is",
    "scope_ping",
    "switch_state",
]


class P4ActionSelectorMemberMisconfigParams(BaseModel):
    host_name: str = Field(description="Target BMv2 switch name.")


class P4ActionSelectorMemberMisconfig(HostFailure):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "custom"
    symptom_class = "loss"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.forwarding_encapsulation_policy import (
            p4_runtime_probes as probes,
        )

        return CustomProbes(
            baseline=probes.selector_sweep_baseline,
            symptom=probes.selector_member_blackhole,
        )

    root_cause_name = "p4_action_selector_member_misconfig"
    description = "A P4 ActionSelector member is misconfigured."
    TAGS = ["p4", "p4_runtime"]
    Params = P4ActionSelectorMemberMisconfigParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": choice(ctx.rng, bmv2_leaves(ctx.bmv2), "leaf_1")}

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._target: dict | None = None

    def inject_fault(self, params: P4ActionSelectorMemberMisconfigParams):
        intent = load_intent(self.runtime)
        prefix, group_id, member_id, peer = _ecmp_target(intent, params.host_name)
        member = next(
            dict(m)
            for m in intent["switches"][params.host_name]["members"]
            if int(m["member_id"]) == int(member_id)
        )
        self._original_entities = [
            (
                "member",
                capture_entity(
                    self.runtime, params.host_name, "members", "member_id", member_id
                ),
            )
        ]
        member["port"] = _BAD_PORT
        result = require_ok(
            p4runtime_write(
                self.runtime,
                params.host_name,
                [{"type": "MODIFY", "member": member}],
            ),
            f"member update on {params.host_name}",
        )
        self._target = {
            "prefix": prefix,
            "group_id": group_id,
            "member_id": member_id,
            "peer": peer,
            "port": _BAD_PORT,
            "result": result,
        }
        logger.info(
            "Misconfigured ActionSelector member %s on %s (port %s)",
            member_id,
            params.host_name,
            _BAD_PORT,
        )

    def recover_fault(self, params: P4ActionSelectorMemberMisconfigParams) -> dict:
        return restore_entities(
            self, params.host_name, getattr(self, "_original_entities", [])
        )

    def verify_fault(self, params: P4ActionSelectorMemberMisconfigParams) -> dict:
        intent = load_intent(self.runtime)
        prefix, group_id, member_id, peer = _ecmp_target(intent, params.host_name)
        target = self._target or {
            "prefix": prefix,
            "group_id": group_id,
            "member_id": member_id,
            "peer": peer,
            "port": _BAD_PORT,
        }
        observed = run_manager(
            self.runtime, "read", "--switch", params.host_name, timeout=60
        )
        members = (observed.get("switches") or {}).get(params.host_name, {}).get(
            "members"
        ) or []
        got = next(
            (
                m
                for m in members
                if int(m.get("member_id") or 0) == int(target.get("member_id") or -1)
            ),
            None,
        )
        member_ok = got is not None and int(got.get("port") or 0) == _BAD_PORT
        return build_verify_result(
            self,
            member_ok,
            {
                "host": params.host_name,
                "member": got,
                "target": target,
            },
        )

    def oracle_playbook(
        self, params: P4ActionSelectorMemberMisconfigParams
    ) -> OraclePlaybook:
        switch = params.host_name
        prefix, group_id, member_id, peer = _ecmp_target(
            declared_intent(self.net_env), switch
        )

        return OraclePlaybook(
            finding=(
                f"ActionSelector member {member_id} of ECMP group {group_id} "
                f"({prefix}) on {switch} forwards to port {_BAD_PORT}, which has no "
                f"interface, instead of toward {peer}, so flows hashed onto it are "
                "dropped."
            ),
            steps=[
                intent_drift(switch, "members"),
                switch_state(
                    switch,
                    f"Read the ActionSelector members and groups on {switch}.",
                    member_port_is(member_id, _BAD_PORT),
                    group_has(group_id, member_id),
                    mismatch(switch, "members"),
                ),
                bmv2_ports(
                    switch,
                    lacks(
                        rf"(^|\s){_BAD_PORT}@",
                        f"no interface is bound to BMv2 port {_BAD_PORT}",
                    ),
                ),
            ],
        )


class P4EcmpGroupMemberMissingParams(BaseModel):
    host_name: str = Field(description="Target BMv2 switch name.")


class P4EcmpGroupMemberMissing(HostFailure):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "custom"
    symptom_class = "degradation"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.forwarding_encapsulation_policy import (
            p4_runtime_probes as probes,
        )

        return CustomProbes(
            baseline=probes.ecmp_sweep_baseline, symptom=probes.ecmp_member_missing
        )

    root_cause_name = "p4_ecmp_group_member_missing"
    description = "A member is missing from a P4 ECMP group."
    TAGS = ["p4", "p4_runtime"]
    Params = P4EcmpGroupMemberMissingParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": choice(ctx.rng, bmv2_leaves(ctx.bmv2), "leaf_1")}

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._target: dict | None = None

    def inject_fault(self, params: P4EcmpGroupMemberMissingParams):
        intent = load_intent(self.runtime)
        prefix, group_id, member_id, peer = _ecmp_target(intent, params.host_name)
        group = next(
            g
            for g in intent["switches"][params.host_name]["groups"]
            if int(g["group_id"]) == int(group_id)
        )
        self._original_entities = [
            (
                "group",
                capture_entity(
                    self.runtime, params.host_name, "groups", "group_id", group_id
                ),
            )
        ]
        remaining = [m for m in group["member_ids"] if int(m) != int(member_id)]
        result = require_ok(
            p4runtime_write(
                self.runtime,
                params.host_name,
                [
                    {
                        "type": "MODIFY",
                        "group": {"group_id": group_id, "member_ids": remaining},
                    }
                ],
            ),
            f"group update on {params.host_name}",
        )
        self._target = {
            "prefix": prefix,
            "group_id": group_id,
            "member_id": member_id,
            "peer": peer,
            "result": result,
        }

    def recover_fault(self, params: P4EcmpGroupMemberMissingParams) -> dict:
        return restore_entities(
            self, params.host_name, getattr(self, "_original_entities", [])
        )

    def verify_fault(self, params: P4EcmpGroupMemberMissingParams) -> dict:
        intent = load_intent(self.runtime)
        prefix, group_id, member_id, peer = _ecmp_target(intent, params.host_name)
        target = self._target or {
            "prefix": prefix,
            "group_id": group_id,
            "member_id": member_id,
            "peer": peer,
        }
        observed = run_manager(
            self.runtime, "read", "--switch", params.host_name, timeout=60
        )
        groups = (observed.get("switches") or {}).get(params.host_name, {}).get(
            "groups"
        ) or []
        got = next(
            (
                g
                for g in groups
                if int(g.get("group_id") or 0) == int(target.get("group_id") or -1)
            ),
            None,
        )
        missing = got is not None and int(target.get("member_id") or -1) not in [
            int(m) for m in (got.get("member_ids") or [])
        ]
        remaining = bool(got and got.get("member_ids"))
        return build_verify_result(
            self,
            missing and remaining,
            {
                "host": params.host_name,
                "group": got,
                "target": target,
            },
        )

    def oracle_playbook(self, params: P4EcmpGroupMemberMissingParams) -> OraclePlaybook:
        switch = params.host_name
        prefix, group_id, member_id, peer = _ecmp_target(
            declared_intent(self.net_env), switch
        )

        return OraclePlaybook(
            finding=(
                f"ECMP group {group_id} ({prefix}) on {switch} lacks member "
                f"{member_id} (next hop {peer}) although the member is still "
                "programmed, so its traffic shares the remaining paths."
            ),
            steps=[
                intent_drift(switch, "groups"),
                switch_state(
                    switch,
                    f"Read the ActionSelector groups and members on {switch}.",
                    group_has(group_id, member_id, present=False),
                    member_defined(member_id),
                    mismatch(switch, "groups"),
                ),
            ],
        )


class P4RuntimePipelineMismatchParams(BaseModel):
    host_name: str = Field(description="Target BMv2 switch name.")
    observer_device: str | None = None


class P4RuntimePipelineMismatch(HostFailure):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "path_ping"
    symptom_class = "unreachable"
    root_cause_name = "p4runtime_pipeline_mismatch"
    description = "Loaded P4 pipeline does not match the intended program."
    TAGS = ["p4", "p4_runtime"]
    Params = P4RuntimePipelineMismatchParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        ingresses = ctx.net_env.p4_client_ingresses()
        if ingresses is not None:
            return ctx.rng.choice(ingresses)
        return {"host_name": choice(ctx.rng, ctx.bmv2, ctx.host0)}

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        if base.get("observer_device"):
            # Each probe enters through the switch whose pipeline fails.
            ingresses = ctx.net_env.p4_client_ingresses()
            if ingresses is not None:
                return ingresses
        return super().benchmark_inject_options(ctx, base)

    def inject_fault(self, params: P4RuntimePipelineMismatchParams):
        self._original_switch = capture_switch(self.runtime, params.host_name)
        p4info, json_path = load_blackhole_pipeline(
            self.runtime, params.host_name, _BLACKHOLE_P4
        )
        try:
            result = p4runtime_write(
                self.runtime,
                params.host_name,
                [],
                pipeline={"p4info": p4info, "json": json_path},
                timeout=60,
            )
        finally:
            remove_staged_pipeline(self.runtime, p4info, json_path)
        set_error = result.get("set_error")
        if set_error:
            raise RuntimeError(
                f"pipeline push failed on {params.host_name}: {set_error}"
            )
        logger.info("Loaded mismatched pipeline on %s: %s", params.host_name, result)

    def recover_fault(self, params: P4RuntimePipelineMismatchParams) -> dict:
        return restore_switch(
            self, params.host_name, getattr(self, "_original_switch", None)
        )

    def verify_fault(self, params: P4RuntimePipelineMismatchParams) -> dict:
        observed = run_manager(
            self.runtime, "read", "--switch", params.host_name, timeout=60
        )
        switch = (observed.get("switches") or {}).get(params.host_name) or {}
        pipeline = switch.get("pipeline") or {}
        # A readable device whose loaded P4Info differs from the intended one.
        mismatched = (
            bool(pipeline.get("ok")) and pipeline.get("matches_intent") is False
        )
        return build_verify_result(
            self,
            mismatched,
            {
                "host": params.host_name,
                "pipeline": pipeline,
                "mismatched": mismatched,
            },
        )

    def oracle_playbook(
        self, params: P4RuntimePipelineMismatchParams
    ) -> OraclePlaybook:
        switch = params.host_name
        return OraclePlaybook(
            finding=(
                f"{switch} runs a forwarding pipeline whose P4Info lacks the "
                "intended tables, so it no longer forwards the fabric's traffic."
            ),
            steps=[
                *scope_ping(declared_intent(self.net_env), switch),
                bmv2_running(switch),
                p4rt(
                    f"read --switch {switch}",
                    f"Read the loaded pipeline on {switch}.",
                    all_of(
                        contains(
                            summary_regex(
                                switch,
                                r'"pipeline_ok":\s*true,\s*'
                                r'"pipeline_matches_intent":\s*false',
                            ),
                            f"{switch} answers P4Runtime but its pipeline does not "
                            "match the intent",
                        ),
                        contains(
                            r'"missing_tables":\s*\[\s*"',
                            "the loaded P4Info lacks intended tables",
                        ),
                    ),
                    evidence=True,
                ),
            ],
        )


class P4RuntimePartialWriteParams(BaseModel):
    host_name: str = Field(description="Target BMv2 switch name.")


class P4RuntimePartialWrite(HostFailure):
    """The controller's own batch to a new intent is only partially applied.

    The controller re-derives the selector-group IDs of two routes (e.g. a new
    primary after failover), stores that intent, and sends one
    ``CONTINUE_ON_ERROR`` WriteRequest: both group MODIFYs, then the two
    routes as INSERTs instead of MODIFYs. The device applies the group
    rewrites and rejects the route INSERTs with ALREADY_EXISTS. The
    controller's write log records the per-update status, and the device
    state matches the new intent for the groups but not for the routes, so
    each route forwards to the other route's next hops.
    """

    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.forwarding_encapsulation_policy import (
            p4_runtime_probes as probes,
        )

        return CustomProbes(
            baseline=probes.crossed_routes_baseline, symptom=probes.crossed_routes
        )

    root_cause_name = "p4runtime_partial_write"
    description = "A P4Runtime update was only partially applied."
    TAGS = ["p4", "p4_runtime"]
    Params = P4RuntimePartialWriteParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        # Fabric leaves have the local host routes and remote ECMP groups exchanged by the batch.
        if ctx.net_env.p4_client_ingresses() is not None:
            return {"host_name": ctx.rng.choice(bmv2_leaves(ctx.bmv2))}
        return {"host_name": choice(ctx.rng, ctx.bmv2, ctx.host0)}

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._pair: dict | None = None

    def inject_fault(self, params: P4RuntimePartialWriteParams):
        from nika.net_env.utils.kathara.p4_fabric import INTENT_PATH, copy_into_switch

        intent = load_intent(self.runtime)
        self._original_intent = copy.deepcopy(intent)
        pair = partial_write_routes(intent, params.host_name)
        self._original_entities = [
            (
                "group",
                capture_entity(
                    self.runtime, params.host_name, "groups", "group_id", gid
                ),
            )
            for gid in (pair["victim_group"], pair["host_group"])
        ]
        self._pair = pair
        copy_into_switch(
            self.runtime,
            "fabric_mgr",
            INTENT_PATH,
            json.dumps(partial_write_intent(intent, pair), indent=2).encode(),
        )
        victim, host = pair["victim_group"], pair["host_group"]
        batch = [
            {
                "type": "MODIFY",
                "group": {"group_id": victim, "member_ids": pair["host_members"]},
            },
            {
                "type": "MODIFY",
                "group": {"group_id": host, "member_ids": pair["victim_members"]},
            },
            {"lpm": {"prefix": pair["victim_prefix"], "group_id": host}},
            {"lpm": {"prefix": pair["host_prefix"], "group_id": victim}},
        ]
        result = p4runtime_write(self.runtime, params.host_name, batch, logged=True)
        codes = [status["code"] for status in result["statuses"]]
        if codes[:2] != ["OK", "OK"] or "OK" in codes[2:]:
            raise RuntimeError(
                f"batch on {params.host_name} was not partially applied: {result}"
            )
        logger.info("Partial P4Runtime batch on %s: %s", params.host_name, codes)

    def recover_fault(self, params: P4RuntimePartialWriteParams) -> dict:
        from nika.net_env.utils.kathara.p4_fabric import INTENT_PATH, copy_into_switch

        original = getattr(self, "_original_intent", None)
        if original is not None:
            copy_into_switch(
                self.runtime,
                "fabric_mgr",
                INTENT_PATH,
                json.dumps(original, indent=2).encode(),
            )
        return restore_entities(
            self, params.host_name, getattr(self, "_original_entities", [])
        )

    def verify_fault(self, params: P4RuntimePartialWriteParams) -> dict:
        """Read groups and routes: the group rewrites applied, the routes did not."""
        raw = self.recheck_artifact(params)
        return build_verify_result(self, bool(raw["present"]), raw["evidence"])

    def recheck_artifact(self, params: P4RuntimePartialWriteParams) -> dict:
        pair = self._pair or partial_write_routes(
            load_intent(self.runtime), params.host_name
        )
        observed = run_manager(
            self.runtime, "read", "--switch", params.host_name, timeout=30
        )
        switch = (observed.get("switches") or {}).get(params.host_name) or {}
        groups = {
            int(g["group_id"]): sorted(int(m) for m in g["member_ids"])
            for g in switch.get("groups") or []
        }
        routes = {
            e.get("prefix"): int(e["group_id"]) for e in switch.get("ipv4_lpm") or []
        }
        victim, host = pair["victim_group"], pair["host_group"]
        groups_rewritten = groups.get(victim) == sorted(
            pair["host_members"]
        ) and groups.get(host) == sorted(pair["victim_members"])
        routes_unchanged = (
            routes.get(pair["victim_prefix"]) == victim
            and routes.get(pair["host_prefix"]) == host
        )
        artifact_ok = groups_rewritten and routes_unchanged
        return {
            "present": artifact_ok,
            "fault": self.root_cause_name,
            "scope": "artifact",
            "evidence": {
                "host": params.host_name,
                "victim_prefix": pair["victim_prefix"],
                "host_prefix": pair["host_prefix"],
                "groups": {
                    str(victim): groups.get(victim),
                    str(host): groups.get(host),
                },
                "routes": {
                    pair["victim_prefix"]: routes.get(pair["victim_prefix"]),
                    pair["host_prefix"]: routes.get(pair["host_prefix"]),
                },
                "groups_rewritten": groups_rewritten,
                "routes_unchanged": routes_unchanged,
            },
            "error": None if artifact_ok else "fault artifact absent",
        }

    def oracle_playbook(self, params: P4RuntimePartialWriteParams) -> OraclePlaybook:
        switch = params.host_name
        return OraclePlaybook(
            finding=(
                f"The controller's last batch to {switch} was only partly applied: "
                "the selector-group rewrites succeeded but the route updates were "
                "rejected (ALREADY_EXISTS), so the routes point at the exchanged "
                "groups and forward to the wrong next hops."
            ),
            steps=[
                intent_drift(switch, "ipv4_lpm"),
                shell(
                    CONTROLLER,
                    f"grep -n -A6 -E 'Write device=.* failed=[1-9]' {CONTROLLER_LOG} "
                    "| tail -30",
                    "Look for controller writes the device rejected in part.",
                    all_of(
                        contains(
                            rf"Write device={switch} .*failed=[1-9]",
                            f"a write to {switch} has failed updates",
                        ),
                        contains(
                            r"MODIFY action_profile_group .*: OK",
                            "its selector-group updates were applied",
                        ),
                        contains(
                            r"INSERT table_entry ipv4_lpm .*ALREADY_EXISTS",
                            "its route updates were rejected",
                        ),
                    ),
                    evidence=True,
                ),
                p4rt(
                    f"read --switch {switch}",
                    f"Compare {switch}'s live groups and routes with the intent.",
                    contains(
                        summary_regex(switch, r'"mismatches":\s*\[\s*"ipv4_lpm"\s*\]'),
                        "groups and members match the intent; only the routes differ",
                    ),
                    evidence=True,
                ),
            ],
        )


class P4TableResourceExhaustionParams(BaseModel):
    host_name: str = Field(description="Target BMv2 switch name.")


class P4TableResourceExhaustion(HostFailure):
    failure_domain = FailureDomain.FORWARDING_ENCAPSULATION_POLICY
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.forwarding_encapsulation_policy import (
            p4_runtime_probes as probes,
        )

        return CustomProbes(
            baseline=probes.table_exhaustion_baseline, symptom=probes.table_exhaustion
        )

    root_cause_name = "p4_table_resource_exhaustion"
    description = "A P4 table has exhausted its capacity."
    TAGS = ["p4", "p4_runtime"]
    RECORDED_ATTRS = ("_filler_prefixes",)
    Params = P4TableResourceExhaustionParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"host_name": choice(ctx.rng, bmv2_leaves(ctx.bmv2), "leaf_1")}

    def inject_fault(self, params: P4TableResourceExhaustionParams):
        intent = load_intent(self.runtime)
        size = lpm_capacity(intent)
        observed = run_manager(
            self.runtime, "read", "--switch", params.host_name, timeout=60
        )
        state = (observed.get("switches") or {}).get(params.host_name) or {}
        existing = {e.get("prefix") for e in state.get("ipv4_lpm") or []}
        group_id = int(intent["switches"][params.host_name]["ipv4_lpm"][0]["group_id"])
        prefixes = _host_route_filler(
            intent, params.host_name, max(0, size - len(existing))
        )
        healthy = probe_table_capacity(self.runtime, params.host_name)
        if (
            not healthy.get("inserted")
            or healthy.get("present_after")
            or "error" in healthy
        ):
            raise RuntimeError(
                f"Table cannot accept a route before injection: {healthy}"
            )
        self._filler_prefixes = [p for p in prefixes if p not in existing]
        require_ok(
            p4runtime_write(
                self.runtime,
                params.host_name,
                [
                    {"lpm": {"prefix": p, "group_id": group_id}}
                    for p in self._filler_prefixes
                ],
                timeout=120,
            ),
            "table fill",
        )

    def recover_fault(self, params: P4TableResourceExhaustionParams) -> dict:
        prefixes = getattr(self, "_filler_prefixes", None)
        observed = run_manager(
            self.runtime, "read", "--switch", params.host_name, timeout=60
        )
        state = (observed.get("switches") or {}).get(params.host_name) or {}
        existing = {row["prefix"] for row in state.get("ipv4_lpm", [])}
        if prefixes is not None:
            remove = [p for p in prefixes if p in existing]
            if remove:
                require_ok(
                    p4runtime_write(
                        self.runtime,
                        params.host_name,
                        [{"type": "DELETE", "lpm": {"prefix": p}} for p in remove],
                        timeout=120,
                    ),
                    "filler removal",
                )
        observed = run_manager(
            self.runtime, "read", "--switch", params.host_name, timeout=60
        )
        state = (observed.get("switches") or {}).get(params.host_name) or {}
        remaining = {row["prefix"] for row in state.get("ipv4_lpm", [])}
        write = probe_table_capacity(self.runtime, params.host_name)
        return build_verify_result(
            self,
            prefixes is not None
            and bool(state)
            and not remaining.intersection(prefixes)
            and write.get("inserted") is True
            and write.get("present_after") is False
            and "error" not in write,
            {"host": params.host_name, "write": write},
        )

    def verify_fault(self, params: P4TableResourceExhaustionParams) -> dict:
        """Require a full table and a new route rejected for lack of resources."""
        capacity = lpm_capacity(load_intent(self.runtime))
        observed = run_manager(
            self.runtime, "read", "--switch", params.host_name, timeout=60
        )
        switch = (observed.get("switches") or {}).get(params.host_name) or {}
        occupancy = len(switch.get("ipv4_lpm") or [])
        at_cap = bool(switch) and occupancy >= capacity
        write = probe_table_capacity(self.runtime, params.host_name)
        return build_verify_result(
            self,
            at_cap and table_capacity_rejected(write),
            {
                "host": params.host_name,
                "capacity": capacity,
                "occupancy": occupancy,
                "at_cap": at_cap,
                "write": write,
            },
        )

    def oracle_playbook(
        self, params: P4TableResourceExhaustionParams
    ) -> OraclePlaybook:
        from nika.net_env.utils.kathara.p4_fabric import P4INFO_PATH

        switch = params.host_name
        capacity = lpm_capacity(declared_intent(self.net_env))
        lpm_count = summary_regex(switch, r'"ipv4_lpm":\s*(\d+),')
        return OraclePlaybook(
            finding=(
                f"The ipv4_lpm table on {switch} is full ({capacity} of {capacity} "
                "entries) with host routes the intent does not contain, so no "
                "further route can be installed."
            ),
            steps=[
                shell(
                    CONTROLLER,
                    table_capacity_command(switch),
                    "Attempt an unused route and check the device resource error.",
                    p4rt_json(
                        "The full table rejects a new route and leaves no diagnostic entry",
                        table_capacity_rejected,
                    ),
                    evidence=True,
                ),
                intent_drift(switch, "ipv4_lpm"),
                shell(
                    CONTROLLER,
                    f"awk '/alias: \"ipv4_lpm\"/{{f=1}} f&&/size:/{{print; exit}}' "
                    f"{P4INFO_PATH}",
                    "Read the ipv4_lpm table size declared in the pipeline P4Info.",
                    contains(rf"size:\s*{capacity}\b", f"ipv4_lpm holds {capacity}"),
                    evidence=True,
                ),
                p4rt(
                    f"read --switch {switch}",
                    f"Count the live ipv4_lpm entries on {switch}.",
                    all_of(
                        Check(
                            f"{switch} holds at least {capacity} routes",
                            lambda out: (
                                (m := re.search(lpm_count, out, re.IGNORECASE))
                                is not None
                                and int(m.group(1)) >= capacity
                            ),
                        ),
                        mismatch(switch, "ipv4_lpm"),
                    ),
                    evidence=True,
                ),
            ],
        )
