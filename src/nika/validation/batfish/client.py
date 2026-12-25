from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from collections import defaultdict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from ipaddress import IPv4Address
from typing import TYPE_CHECKING, Any, Literal

from nika.net_env.contract import ValidationSanityResult
from nika.validation.base import ValidationSnapshot
from nika.validation.batfish.compiler import BatfishQuestion

if TYPE_CHECKING:
    from pandas import DataFrame
    from pybatfish.client.session import Session
    from pybatfish.datamodel.route import BgpRoute


QueryName = Literal[
    "bidirectionalReachability",
    "reachability",
    "differentialReachability",
    "bgpSessionCompatibility",
    "bgpSessionStatus",
    "bgpPeerConfiguration",
    "ospfSessionCompatibility",
    "ospfInterfaceConfiguration",
    "ospfProcessConfiguration",
    "interfaceProperties",
    "routes",
    "bgpRib",
    "testRoutePolicies",
    "edges",
    "fileParseStatus",
    "parseWarning",
]


def query_frame(
    session: Session,
    snapshot: str,
    name: QueryName,
    *,
    reference_snapshot: str | None = None,
    **parameters: object,
) -> DataFrame:
    """Pybatfish installs the server's question constructors on session.q at runtime."""
    question = getattr(session.q, name)(**parameters)
    return question.answer(
        snapshot=snapshot, reference_snapshot=reference_snapshot
    ).frame()


def policy_route(
    prefix: str,
    *,
    next_hop: str | None,
    as_path: tuple[int, ...] = (),
    communities: tuple[str, ...] = (),
    local_preference: int = 0,
) -> BgpRoute:
    """Build an input advertisement using pybatfish's serialized route fields."""
    from pybatfish.datamodel.route import BgpRoute

    return BgpRoute.from_dict(
        {
            "network": prefix,
            "originatorIp": "0.0.0.0",
            "originType": "igp",
            "protocol": "bgp",
            "srcProtocol": "bgp",
            "asPath": list(as_path),
            "communities": list(communities),
            "localPreference": local_preference,
            "nextHopIp": next_hop,
        }
    )


# Parse warnings whose statements do not change the routing Batfish models,
# with the reason. Any other warning fails the configuration_parse check.
ACCEPTED_PARSE_WARNINGS = (
    (r"no shutdown", "interfaces are enabled unless shut down"),
    (r"#!/usr/bin/vtysh -f|exit|!.*", "generator markup, not configuration"),
    (r"timers (throttle|lsa) .*|bgp update-delay \d+", "convergence timing only"),
    (r"bgp default show-(nexthop-)?hostname", "display only"),
    (r"domain ipv4 host .*", "name resolution only"),
    (r"debug .*", "logging only"),
    (
        r"no zebra nexthop kernel enable|no fpm use-next-hop-groups|"
        r"fpm address 127\.0\.0\.1|zebra nexthop-group keep 1",
        "SONiC FRR-to-FIB service plumbing; native checks verify route installation",
    ),
    (r"no management enable", "management plane only"),
    (
        r"(no )?neighbor \S+ send-community.*",
        "Batfish propagates communities without per-neighbor send controls",
    ),
    (
        r"no bgp ebgp-requires-policy|bgp unsafe-ebgp-policy",
        "Batfish does not deny eBGP routes without policy (RFC 8212); native "
        "execution checks those sessions",
    ),
    (r"loopback stub-network enable", "the loopback is announced as a /32 either way"),
    (
        r"ip ospf network non-broadcast|neighbor \S+ poll-interval \d+",
        "the OSPF network type changes adjacency procedure, not computed routes",
    ),
    (
        r"no bgp network import-check",
        "Batfish originates only networks in the RIB, stricter than the router",
    ),
    (
        "Duplicate IP peer group in neighbor config.",
        "Batfish merges repeated IOS XR neighbor blocks",
    ),
)


def unaccepted_parse_warnings(
    warnings: list[dict[str, Any]], *, unmodeled_protocols=()
) -> list[dict[str, Any]]:
    """Return parse warnings that may change the modeled routing."""
    # Mixed SONiC snapshots explicitly exclude IS-IS. Only its standalone
    # commands are outside the model. Redistribution still affects OSPF/BGP.
    return [
        w
        for w in warnings
        if not (
            "isis" in unmodeled_protocols
            and re.fullmatch(r"sonic_configs/[^/]+/frr\.conf", str(w.get("Filename")))
            and re.fullmatch(
                r"(?:ip |ipv6 )?router isis default|isis (?:passive|network point-to-point)|"
                r"net [0-9a-fA-F]{2}(?:\.[0-9a-fA-F]{4}){4}\.00|is-type level-2-only|metric-style wide",
                str(w.get("Text")).strip(),
            )
        )
        and not any(
            w.get("Comment") == pattern
            or re.fullmatch(pattern, str(w.get("Text") or "").strip())
            for pattern, _ in ACCEPTED_PARSE_WARNINGS
        )
    ]


class BatfishClient:
    """Small pybatfish adapter that keeps Batfish types out of the verifier."""

    def __init__(self, *, host: str = "127.0.0.1", port: int = 9996) -> None:
        try:
            from pybatfish.client.session import Session
        except ImportError as exc:
            raise RuntimeError(
                "Batfish validation requires `uv sync --extra batfish`."
            ) from exc
        self._session = Session(host=host, port_v2=port)
        self._empty_flows = set()
        self._network: str | None = None
        self._snapshot_name: str | None = None
        self._snapshot_metadata: dict[str, Any] = {}
        self._question_cache: dict[str, list[dict[str, Any]]] = {}

    def initialize(self, snapshot: ValidationSnapshot) -> dict[str, Any]:
        identity = snapshot.snapshot_id.replace(".", "_")
        # A shared analyzer serves concurrent validations of the same snapshot
        # ID; scope the network by process and snapshot path so none of them
        # overwrites another's snapshot.
        scope = hashlib.sha256(
            f"{os.getpid()}:{snapshot.path.resolve()}".encode()
        ).hexdigest()[:12]
        network = f"nika_{identity}_{scope}"
        snapshot_name = f"snapshot_{identity}"
        self._session.set_network(network)
        self._network = network
        self._snapshot_metadata = snapshot.metadata
        self._question_cache.clear()
        self._empty_flows.clear()
        from nika.validation.batfish.snapshot import analysis_input

        with analysis_input(snapshot) as path:
            self._snapshot_name = self._session.init_snapshot(
                str(path), name=snapshot_name, overwrite=True
            )
        return {
            "network": network,
            "snapshot": self._snapshot_name,
            "components": dict(self._session.get_component_versions()),
        }

    def close(self) -> None:
        """Delete this validation's network so the shared analyzer does not keep it."""
        network, self._network = self._network, None
        if network is not None:
            with suppress(Exception):
                self._session.delete_network(network)

    def prefetch_flow_queries(self, questions):
        """Prove empty counterexample sets for unions of destination addresses.

        Batfish searches the union symbolically. A nonempty result does not
        classify its members, so each original query still runs in that case.
        """
        groups = defaultdict(dict)
        for q in questions:
            if q.kind not in {"reachability", "bidirectional_reachability"}:
                continue
            headers = dict(q.parameters["headers"])
            dest = headers.pop("dstIps", None)
            try:
                IPv4Address(dest)
            except ValueError:
                continue
            base = {**q.parameters, "headers": headers}
            groups[(q.kind, json.dumps(base, sort_keys=True))][dest] = q
        for group in groups.values():
            if len(group) < 2:
                continue
            question = next(iter(group.values()))
            headers = {
                **question.parameters["headers"],
                "dstIps": ",".join(sorted(group)),
            }
            union = replace(
                question, parameters={**question.parameters, "headers": headers}
            )
            try:
                counterexamples = self.execute(union)
            except Exception:  # noqa: BLE001 - report backend errors on individual predicates
                continue
            if not counterexamples:
                self._empty_flows.update(
                    (q.kind, json.dumps(q.parameters, sort_keys=True))
                    for q in group.values()
                )

    def execute(self, question: BatfishQuestion) -> list[dict[str, Any]]:
        snapshot = self._require_snapshot()
        if question.kind in self._question_cache:
            return self._question_cache[question.kind]
        if question.kind in {"reachability", "bidirectional_reachability"}:
            if (
                question.kind,
                json.dumps(question.parameters, sort_keys=True),
            ) in self._empty_flows:
                return []
            from pybatfish.datamodel import HeaderConstraints, PathConstraints

            parameters = question.parameters
            path = PathConstraints(
                **{
                    key: value
                    for key, value in parameters["path_constraints"].items()
                    if value is not None
                }
            )
            headers = HeaderConstraints(**parameters["headers"])
            frame = (
                query_frame(
                    self._session,
                    snapshot,
                    "bidirectionalReachability",
                    headers=headers,
                    pathConstraints=path,
                    returnFlowType=parameters["return_flow_type"],
                )
                if question.kind == "bidirectional_reachability"
                else query_frame(
                    self._session,
                    snapshot,
                    "reachability",
                    actions=parameters["actions"],
                    headers=headers,
                    pathConstraints=path,
                    maxTraces=parameters["max_traces"],
                )
            )
        elif question.kind == "bgp_adjacency":
            compatibility = query_frame(
                self._session, snapshot, "bgpSessionCompatibility"
            )
            status = query_frame(self._session, snapshot, "bgpSessionStatus")
            rows = [
                {"analysis": "compatibility", **row}
                for row in query_records(compatibility)
            ] + [{"analysis": "establishment", **row} for row in query_records(status)]
            rows += [
                {"analysis": "configuration", **row}
                for row in self._peer_configuration(snapshot)
            ]
            self._question_cache[question.kind] = rows
            return rows
        elif question.kind == "ospf_adjacency":
            frame = query_frame(self._session, snapshot, "ospfSessionCompatibility")
        elif question.kind == "route_next_hops":
            rows = query_records(query_frame(self._session, snapshot, "routes"))
            self._question_cache[question.kind] = rows
            return rows
        elif question.kind == "bgp_route":
            # Best and backup paths; the verifier selects best paths when required.
            rows = query_records(
                query_frame(self._session, snapshot, "bgpRib", status="/.*/")
            )
            self._question_cache[question.kind] = rows
            return rows
        elif question.kind == "route_policy":
            parameters = question.parameters
            configured = [
                row
                for row in self._peer_configuration(snapshot)
                if row.get("Node") == parameters["node"]
                and str(row.get("Remote_IP")) == parameters["remote_address"]
            ]
            if len(configured) != 1:
                raise ValueError("Expected exactly one configured external BGP peer.")
            policies = configured[0].get("Export_Policy")
            policies = [policies] if isinstance(policies, str) else policies
            if not policies or len(policies) != 1:
                raise ValueError(
                    "External export checking requires one configured export policy."
                )
            frame = query_frame(
                self._session,
                snapshot,
                "testRoutePolicies",
                nodes=json.dumps(parameters["node"]),
                policies=json.dumps(policies[0]),
                direction="out",
                inputRoutes=[policy_route(parameters["prefix"], next_hop="0.0.0.1")],
            )
        elif question.kind == "isis_adjacency":
            frame = query_frame(self._session, snapshot, "edges", edgeType="isis")
        else:  # pragma: no cover - compiler constrains this field
            raise ValueError(f"unknown Batfish question kind {question.kind!r}")
        rows = query_records(frame)
        if question.kind in {"ospf_adjacency", "isis_adjacency"}:
            rows = _normalize_interfaces(
                rows, self._snapshot_metadata.get("interface_aliases", {})
            )
            self._question_cache[question.kind] = rows
        return rows

    def _peer_configuration(self, snapshot):
        if "peer_configuration" not in self._question_cache:
            self._question_cache["peer_configuration"] = query_records(
                query_frame(self._session, snapshot, "bgpPeerConfiguration")
            )
        return self._question_cache["peer_configuration"]

    def sanity_checks(self) -> tuple[ValidationSanityResult, ...]:
        snapshot = self._require_snapshot()
        checks: list[ValidationSanityResult] = []
        started = time.monotonic()
        try:
            rows = query_records(
                query_frame(self._session, snapshot, "fileParseStatus")
            )
            bad = [
                row
                for row in rows
                if str(row.get("Status", "")).upper()
                not in {"PASSED", "PARTIALLY_UNRECOGNIZED"}
            ]
            expected_format = self._snapshot_metadata.get("snapshot_config_format")
            wrong_format = [
                row
                for row in rows
                if str(row.get("File_Name", "")).startswith("configs/")
                and expected_format
                and str(row.get("File_Format")) != expected_format
            ]
            invalid = bad + wrong_format
            warnings = query_records(
                query_frame(self._session, snapshot, "parseWarning")
            )
            dropped = unaccepted_parse_warnings(
                warnings,
                unmodeled_protocols=self._snapshot_metadata.get(
                    "unmodeled_protocols", ()
                ),
            )
            checks.append(
                ValidationSanityResult(
                    check="configuration_parse",
                    status="failed" if invalid or dropped else "passed",
                    evidence={
                        "files": rows,
                        "invalid_files": invalid,
                        "unaccepted_warnings": dropped[:100],
                        "parse_warnings": warnings[:100],
                        "parse_warning_count": len(warnings),
                    },
                    reason="Batfish could not parse one or more configuration files"
                    if invalid
                    else "Batfish ignored statements that may change routing"
                    if dropped
                    else None,
                    duration_ms=_elapsed(started),
                )
            )
        except Exception as exc:  # noqa: BLE001 - recorded as verifier evidence
            checks.append(_sanity_error("configuration_parse", started, exc))

        from pybatfish.client import asserts

        expected_ids = self._snapshot_metadata.get("expected_ospf_router_ids")
        if expected_ids:
            # An injected collision requires an exact OSPF process inventory.
            # Additional, absent or misplaced duplicates must still fail.
            started = time.monotonic()
            try:
                rows = query_records(
                    query_frame(self._session, snapshot, "ospfProcessConfiguration")
                )
                checks.append(_check_ospf_router_ids(rows, expected_ids, started))
            except Exception as exc:  # noqa: BLE001 - recorded as verifier evidence
                checks.append(_sanity_error("ospf_router_ids", started, exc))

        assertion_checks: tuple[
            tuple[str, Callable[..., bool], dict[str, Any]], ...
        ] = (
            ("undefined_references", asserts.assert_no_undefined_references, {}),
            (
                "duplicate_router_ids",
                asserts.assert_no_duplicate_router_ids,
                {"protocols": ["bgp"] if expected_ids else ["bgp", "ospf"]},
            ),
            ("forwarding_loops", asserts.assert_no_forwarding_loops, {}),
        )
        from pybatfish.exception import BatfishAssertException

        for name, assertion, kwargs in assertion_checks:
            started = time.monotonic()
            try:
                assertion(
                    snapshot=snapshot,
                    session=self._session,
                    df_format="records",
                    **kwargs,
                )
                checks.append(
                    ValidationSanityResult(
                        check=name, status="passed", duration_ms=_elapsed(started)
                    )
                )
            except BatfishAssertException as exc:
                checks.append(
                    ValidationSanityResult(
                        check=name,
                        status="failed",
                        evidence={"counterexample": str(exc)},
                        reason=str(exc).splitlines()[0],
                        duration_ms=_elapsed(started),
                    )
                )
            except Exception as exc:  # noqa: BLE001 - recorded as verifier evidence
                checks.append(_sanity_error(name, started, exc))
        return tuple(checks)

    def _require_snapshot(self) -> str:
        if self._snapshot_name is None:
            raise RuntimeError("Batfish snapshot has not been initialized")
        return self._snapshot_name


def _check_ospf_router_ids(rows, expected_ids, started) -> ValidationSanityResult:
    actual = sorted(
        (r["Node"], r["VRF"], r["Process_ID"], r["Router_ID"]) for r in rows
    )
    expected = sorted(
        (node, "default", "default", rid) for node, rid in expected_ids.items()
    )
    return ValidationSanityResult(
        check="ospf_router_ids",
        status="passed" if actual == expected else "failed",
        evidence={"expected": expected, "actual": actual},
        duration_ms=_elapsed(started),
    )


def _sanity_error(name: str, started: float, exc: Exception) -> ValidationSanityResult:
    return ValidationSanityResult(
        check=name,
        status="error",
        reason=str(exc),
        evidence={"error_type": type(exc).__name__},
        duration_ms=_elapsed(started),
    )


def _elapsed(started: float) -> float:
    return (time.monotonic() - started) * 1000


def query_records(frame: Any) -> list[dict[str, Any]]:
    return [
        {str(key): _json_value(value) for key, value in row.items()}
        for row in frame.to_dict(orient="records")
    ]


def _json_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return None if math.isnan(value) else value
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_value(item) for item in value]
    return str(value)


def _normalize_interfaces(
    rows: list[dict[str, Any]], aliases: dict[str, dict[str, str]]
) -> list[dict[str, Any]]:
    """Map Batfish interface names back to the topology's original names."""
    normalized = []
    for row in rows:
        item = dict(row)
        for field in ("Interface", "Remote_Interface"):
            value = str(item.get(field) or "")
            if "[" not in value or not value.endswith("]"):
                continue
            node, interface = value[:-1].split("[", 1)
            original = aliases.get(node, {}).get(interface)
            if original:
                item[field] = f"{node}[{original}]"
        normalized.append(item)
    return normalized
