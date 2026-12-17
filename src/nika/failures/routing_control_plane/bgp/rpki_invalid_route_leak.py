import json
import re

from pydantic import BaseModel, Field

from nika.failures.base import CustomProbes, Failure, FailureDomain, build_verify_result
from nika.failures.rca import node_resource
from nika.failures.support import oracle
from nika.failures.support.benchmark_targets import loaded_inventory
from nika.failures.support.bgp import (
    apply_export_policy,
    profile_leaker,
    require_kathara,
    session_ip,
)
from nika.net_env.routing.bgp.frr import EXPORT_DENY_PREFIX_LIST
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.polling import wait_until


class BGPRPKIInvalidRouteLeakParams(BaseModel):
    """Parameters for injecting an RPKI-invalid BGP route leak."""

    host_name: str = Field(
        description="Primary leaker router from the ISP RPKI profile inventory."
    )


class BGPRPKIInvalidRouteLeak(Failure):
    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.routing_control_plane import bgp_route_probes as probes

        return CustomProbes(
            baseline=probes.rpki_leak_baseline, symptom=probes.rpki_leak_split
        )

    root_cause_name = "bgp_rpki_invalid_route_leak"
    description = "RPKI-invalid prefixes are leaked into BGP."
    TAGS = ["rpki"]
    required_protocols = {"igp": "ospf", "bgp_mode": "ebgp", "rpki": True}

    Params = BGPRPKIInvalidRouteLeakParams

    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        from nika.net_env.capabilities import require_isp_bgp

        return require_isp_bgp(ctx.net_env).invalid_route_target(
            ctx, cls.required_protocols
        )

    @classmethod
    def routing_validation_handler(cls):
        from nika.net_env.experiment_spec import RoutingFailureCheck
        from nika.net_env.routing_checks import (
            FailureCheckHandler,
            already_checked,
            fault_contract,
        )

        def _build(design, case, ctx):
            failure, params = case["failure"], case["inject"]
            if already_checked(ctx, failure, params):
                return None
            info, healthy = design.env.bgp_plan.inventory, design.healthy
            failed = tuple(
                i.id
                for i in healthy.intents
                if i.id.startswith("rpki.non_rov_observer.")
            )
            edits = {
                node: ("route-map BGP-OUT deny 5", "route-map BGP-OUT permit 5")
                for node in info["leaker_as_devices"]
            }
            return RoutingFailureCheck(
                name="benchmark-rpki-leak",
                failure=failure,
                params=params,
                restore_nodes=tuple(info["leaker_as_devices"]),
                expected_failed_ids=failed,
                unconstrained_ids=(),
                requirements=fault_contract(healthy, failed, (), invert=True),
                static_edits=edits,
            )

        return FailureCheckHandler(build=_build)

    symptom_desc = (
        "Some BGP speakers learn RPKI-invalid routes from a leaked origin while "
        "ROV-enabled peers reject them."
    )

    def root_cause_resources(self, params: BGPRPKIInvalidRouteLeakParams):
        bgp = self._rpki_bgp_inventory()
        return [node_resource(profile_leaker(self, bgp, params.host_name))]

    def _set_export_policy(self, leaker: str, action: str) -> None:
        apply_export_policy(
            self.runtime,
            leaker,
            "*",
            f"route-map BGP-OUT {action} 5",
            f"match ip address prefix-list {EXPORT_DENY_PREFIX_LIST}",
        )

    def _prefix_learned(self, device: str, prefix: str, origin_asn: int) -> bool:
        """Whether ``device`` holds a path for ``prefix`` originated by ``origin_asn``."""
        out = self.runtime.exec(
            device,
            f"vtysh -c 'show bgp ipv4 unicast {prefix} json' 2>/dev/null || true",
        )
        try:
            paths = (json.loads(out or "{}") or {}).get("paths") or []
        except ValueError:
            return False
        for path in paths:
            tokens = str((path.get("aspath") or {}).get("string") or "").split()
            if tokens and tokens[-1] == str(origin_asn):
                return True
        return False

    def _rpki_bgp_inventory(self) -> dict:
        bgp = loaded_inventory(self.net_env).get("bgp")
        if not isinstance(bgp, dict) or not bgp.get("rpki"):
            raise RuntimeCapabilityError(
                f"{type(self).__name__} requires an RPKI ISP scenario "
                "(deploy with: nika env run isp_abilene_ebgp_rpki)."
            )
        return bgp

    def inject_fault(self, params: BGPRPKIInvalidRouteLeakParams):
        require_kathara(self, "inject_fault")
        bgp = self._rpki_bgp_inventory()
        leaker = profile_leaker(self, bgp, params.host_name)
        self._set_export_policy(leaker, "permit")
        # Wait for eBGP export to reach the non-ROV observer before verify_fault.
        prefixes = [str(p) for p in (bgp.get("leak_prefixes") or [])]
        non_rov = str(bgp.get("non_rov_observer") or "")
        leaker_asn = int(bgp.get("leaker_asn") or 0)
        if non_rov and prefixes:
            wait_until(
                lambda: all(
                    self._prefix_learned(non_rov, p, leaker_asn) for p in prefixes
                ),
                25,
            )
        self.logger.info(
            f"Injected RPKI-invalid route leak via incorrect BGP export policy "
            f"on {leaker}."
        )

    def verify_fault(self, params: BGPRPKIInvalidRouteLeakParams) -> dict:
        """Verify the leaker AS's live export policy now sends the leak prefixes.

        Reads only the leaker side: the running ``BGP-OUT`` permit on the
        border router and the eBGP peers the leaker advertises each prefix
        to. Which remote ASes accept or reject the leak is the symptom.
        """
        require_kathara(self, "verify_fault")
        bgp = self._rpki_bgp_inventory()
        leaker = profile_leaker(self, bgp, params.host_name)
        prefixes = [str(p) for p in (bgp.get("leak_prefixes") or [])]
        ebgp_peers = {
            str(s.get("remote_ip"))
            for s in bgp.get("sessions") or []
            if s.get("local_device") == leaker and s.get("session_type") == "ebgp"
        }
        export_permit = "route-map BGP-OUT permit 5" in self.runtime.exec(
            leaker, "vtysh -c 'show running-config' 2>/dev/null || true"
        )
        advertised_to: dict[str, list[str]] = {}
        for prefix in prefixes:
            out = self.runtime.exec(
                leaker,
                f"vtysh -c 'show bgp ipv4 unicast {prefix} json' 2>/dev/null || true",
            )
            try:
                targets = set((json.loads(out) or {}).get("advertisedTo") or {})
            except ValueError:
                targets = set()
            advertised_to[prefix] = sorted(targets & ebgp_peers)
        verified = bool(prefixes) and export_permit and all(advertised_to.values())
        return build_verify_result(
            self,
            verified,
            {
                "host": params.host_name,
                "leaker_device": leaker,
                "leak_prefixes": prefixes,
                "export_permit": {leaker: export_permit},
                "advertised_to_ebgp_peers": advertised_to,
            },
        )

    def oracle_playbook(
        self, params: BGPRPKIInvalidRouteLeakParams
    ) -> oracle.OraclePlaybook:
        bgp = self._rpki_bgp_inventory()
        leaker = profile_leaker(self, bgp, params.host_name)
        prefix = str((bgp.get("leak_prefixes") or [""])[0])
        leaker_asn = str(bgp.get("leaker_asn") or "")
        rov = str(bgp.get("rov_observer") or "")
        non_rov = str(bgp.get("non_rov_observer") or "")
        ebgp_peers = [
            str(s.get("remote_ip"))
            for s in bgp.get("sessions") or []
            if s.get("local_device") == leaker and s.get("session_type") == "ebgp"
        ]
        peer_ip = session_ip(bgp, leaker, non_rov) or (ebgp_peers or [""])[0]
        vrp_net = re.escape(prefix.split("/")[0])
        origin_path = rf"^\s+(?:\d+ )*{re.escape(leaker_asn)}(?: \{{[^}}]*\}})?\s*$"
        return oracle.OraclePlaybook(
            finding=(
                f"{leaker}'s eBGP export route-map BGP-OUT permits the "
                f"{EXPORT_DENY_PREFIX_LIST} prefixes, leaking {prefix} with origin "
                f"AS{leaker_asn}, which RPKI marks invalid."
            ),
            steps=[
                oracle.shell(
                    non_rov,
                    oracle.vtysh(f"show bgp ipv4 unicast {prefix}"),
                    f"Check which origin {non_rov} (no ROV) learns for {prefix}.",
                    oracle.contains(
                        origin_path,
                        f"{non_rov} holds a path for {prefix} originated by "
                        f"AS{leaker_asn}",
                    ),
                    evidence=True,
                    attempts=3,
                    interval_sec=10,
                ),
                oracle.OracleStep(
                    f"Validate {prefix} against RPKI on the ROV router {rov}.",
                    "frr_get_rpki_status",
                    {"device": rov, "prefix": prefix},
                    oracle.all_of(
                        oracle.contains(
                            rf"^{vrp_net}\s+\d+\s+-\s+\d+\s+\d+",
                            f"a ROA (VRP) covers {prefix}",
                        ),
                        oracle.lacks(
                            rf"^{vrp_net}\s+\d+\s+-\s+\d+\s+{re.escape(leaker_asn)}\b",
                            f"no VRP authorizes AS{leaker_asn}, so its origin is "
                            "RPKI-invalid",
                        ),
                    ),
                    evidence=True,
                ),
                oracle.shell(
                    leaker,
                    oracle.vtysh(
                        f"show bgp ipv4 unicast neighbors {peer_ip} advertised-routes",
                    )
                    + f" | grep -E '{re.escape(prefix)}|Total' ",
                    f"Check whether {leaker} advertises {prefix} to eBGP peer {peer_ip}.",
                    oracle.contains(
                        rf"^\S*\s*{re.escape(prefix)}\s",
                        f"{leaker} announces {prefix} to {peer_ip}",
                    ),
                    evidence=True,
                ),
                oracle.shell(
                    leaker,
                    oracle.vtysh("show running-config")
                    + " | grep -E '^route-map BGP-OUT |^ match |^ip prefix-list "
                    f"{EXPORT_DENY_PREFIX_LIST} '",
                    f"Inspect {leaker}'s eBGP export policy BGP-OUT.",
                    oracle.contains(
                        r"^route-map BGP-OUT permit \d+\n match ip address prefix-list "
                        rf"{re.escape(EXPORT_DENY_PREFIX_LIST)}\b",
                        f"BGP-OUT permits the {EXPORT_DENY_PREFIX_LIST} prefix-list",
                    ),
                    evidence=True,
                ),
            ],
        )

    def _leak_absent(
        self, observers: list[str], prefixes: list[str], leaker_asn: int
    ) -> bool:
        return not any(
            self._prefix_learned(observer, prefix, leaker_asn)
            for observer in observers
            for prefix in prefixes
        )

    def recover_fault(self, params: BGPRPKIInvalidRouteLeakParams) -> dict:
        """Restore healthy BGP-OUT deny for leak prefixes on the leaker AS."""
        require_kathara(self, "recover_fault")
        bgp = self._rpki_bgp_inventory()
        leaker = profile_leaker(self, bgp, params.host_name)
        prefixes = [str(p) for p in (bgp.get("leak_prefixes") or [])]
        observers = [
            str(bgp.get("rov_observer") or ""),
            str(bgp.get("non_rov_observer") or ""),
        ]
        observers = [o for o in observers if o]

        self._set_export_policy(leaker, "deny")
        leaker_asn = int(bgp.get("leaker_asn") or 0)
        wait_until(lambda: self._leak_absent(observers, prefixes, leaker_asn), 25)
        leak_absent = self._leak_absent(observers, prefixes, leaker_asn)

        ok = leak_absent
        details = {
            "host": params.host_name,
            "leaker_device": leaker,
            "recovered_devices": [leaker],
            "leak_prefixes": prefixes,
            "leak_absent": leak_absent,
            "observers": observers,
        }
        self.logger.info(
            f"recover_fault bgp_rpki_invalid_route_leak: ok={ok} {details}"
        )
        return {"verified": ok, "details": details}
