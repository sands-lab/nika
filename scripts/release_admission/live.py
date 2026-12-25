"""Live admission checks for one task.

Benchmark runs do not call this module. It deploys a lab and measures, on the
same lab:

1. the healthy lab and a same-metric healthy reading of the symptom signal;
2. a negative control: the symptom predicate evaluated on the healthy lab;
3. the injected artifact and the symptom after inject, with a control path;
4. the artifact and the symptom again after ``PERSISTENCE_WAIT_SEC`` and after
   a further ``FINAL_WAIT_SEC``.

It also runs the stages in ``scripts.release_admission.agent_view``:
what an agent's default tools show on the healthy lab, and a scan of the state
inject added for artifacts that name NIKA or the fault.

It closes only the session it started.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from nika.net_env.verify import (
    LabVerifyTimeoutError,
    http_ok,
    ping_ok,
    verify_lab_with_retry,
)
from nika.problems.compat import is_published_legacy_release
from nika.problems.rca.inventory import (
    canonical_link_name,
    iter_link_termination_points,
    parse_endpoint,
)
from nika.problems.registry import get_problem_class
from nika.runtime.shared.execution import collect_exec_failures
from nika.validation.presence import recheck_artifact_with_retry
from nika.validation.symptom.contracts import get_symptom_contract
from nika.validation.symptom.custom import evaluate_custom_baseline
from nika.validation.symptom.evaluate import evaluate_symptom
from nika.validation.symptom.probe import _resolve_path, run_probe_snapshot
from nika.workflows.benchmark.healthy import is_healthy_case
from nika.workflows.benchmark.multi_fault import nested_inject_map, row_problems
from scripts.release_admission.confusable import neighbors
from scripts.release_admission.environment import (
    CaseResult,
    StageResult,
    admission_status,
    classify_observation,
    identity_from_row,
)
from scripts.release_admission.provenance import capture_provenance

# The persistence read comes after the OSPF dead interval (40 s) and BGP hold
# timers used in the labs, so a fault that only perturbs a protocol briefly does
# not persist. The final read comes one more window later.
PERSISTENCE_WAIT_SEC = 60.0
FINAL_WAIT_SEC = 60.0
# Stages whose pass means "the symptom is present". A probe command that timed
# out or raised there reads as a broken path, so it fails the stage instead.
_SYMPTOM_STAGES = frozenset({"symptom", "persistence_symptom", "final_symptom"})


def declared_probe(fault: str) -> str:
    """Return the symptom probe the fault class declares, or ``undeclared``."""
    parts = [part for part in fault.split("+") if part]
    if len(parts) > 1:
        probes = [declared_probe(part) for part in parts]
        return "undeclared" if "undeclared" in probes else "+".join(probes)
    contract = get_symptom_contract(fault)
    return contract.probe if contract is not None else "undeclared"


def _stage(
    stage: str, status: str, reason: str | None = None, evidence: dict | None = None
) -> StageResult:
    return StageResult(
        stage=stage,
        status=status,  # type: ignore[arg-type]
        reason=reason,
        evidence=evidence or {},
    )


def _timed(name: str, measure: Callable[[], StageResult]) -> StageResult:
    """Run one stage, stamp its time, and fail a symptom read on command errors."""
    started = datetime.now(UTC).isoformat()
    clock = time.monotonic()
    with collect_exec_failures() as failures:
        try:
            stage = measure()
        except Exception as exc:  # noqa: BLE001 - one stage records its own error
            stage = _stage(name, "fail", f"{type(exc).__name__}: {exc}"[:500])
    stage.started_at = started
    stage.duration_sec = round(time.monotonic() - clock, 1)
    if failures:
        stage.evidence["exec_failures"] = failures[:20]
        if name in _SYMPTOM_STAGES and stage.status == "pass":
            stage.status = "fail"
            stage.reason = "a probe command timed out or raised"
    return stage


def _from_observation(
    stage: str, payload: dict[str, Any] | None, *, ok: bool | None
) -> StageResult:
    status, reason = classify_observation(payload, ok=ok)
    evidence = payload if isinstance(payload, dict) else {}
    return _stage(stage, status, reason, evidence)


def _baseline_path(probe: str, snapshot: Any) -> StageResult:
    data = snapshot.as_dict() if hasattr(snapshot, "as_dict") else {}
    if probe == "dns_answer":
        return _stage(
            "baseline_path",
            "pass" if data.get("dns_answers") else "fail",
            None
            if data.get("dns_answers")
            else "DNS name did not resolve before inject",
            data,
        )
    if probe == "bgp_hijack_route":
        absent = (
            data.get("bgp_query_ok") is True and data.get("bgp_target_present") is False
        )
        return _stage(
            "baseline_path",
            "pass" if absent else "fail",
            None if absent else "hijacked prefix was already present or unreadable",
            data,
        )
    if probe in {"custom", "undeclared"}:
        return _stage(
            "baseline_path",
            "unsupported",
            f"{probe} probe has no shared healthy baseline",
            data,
        )
    signals = [
        value
        for value in (
            getattr(snapshot, "ping_ok", None),
            getattr(snapshot, "http_ok", None),
            getattr(snapshot, "control_plane_ok", None),
            getattr(snapshot, "symptom_ok", None),
            getattr(snapshot, "control_ok", None),
        )
        if value is not None
    ]
    if not signals:
        return _stage("baseline_path", "no_evidence", "missing observation", data)
    if all(signals):
        return _stage("baseline_path", "pass", evidence=data)
    return _stage(
        "baseline_path",
        "fail",
        "target path was not healthy before inject",
        data,
    )


def _node(endpoint: str) -> str:
    return parse_endpoint(endpoint)[0] or ""


def _independent_control_ip(
    problem: Any, parsed: Any, runtime: Any, source: str, dst_ip: str
) -> tuple[str, str] | None:
    """Return a control ``(source, destination)`` that does not depend on the root cause.

    A source attached only to a root-cause node, or an attacker or load host
    named in the inject parameters, is replaced by an endpoint on an
    unaffected device. The probe destination is kept unless it is the control
    source itself or an endpoint reached only through a root-cause interface or
    node. It is then replaced by a neighbor on the same device or segment, else
    by an endpoint on an unaffected device. ``None`` means no independent
    control exists.
    """
    if getattr(problem, "net_env", None) is None:
        return source, dst_ip
    try:
        resources = problem.root_cause_resources(parsed)
    except Exception:  # noqa: BLE001 - faults without resolvable resources
        resources = []
    kinds = [(str(getattr(r.kind, "value", r.kind)), r.node, r.name) for r in resources]
    dead_nodes = {n for kind, n, _ in kinds if kind == "node" and n}
    links = [
        [str(ep) for ep in tps]
        for _key, tps in iter_link_termination_points(problem.net_env)
    ]
    faulted = {f"{n}:{name}" for kind, n, name in kinds if kind == "interface"}
    faulted |= {ep for eps in links for ep in eps if _node(ep) in dead_nodes}
    dead_links = {name for kind, _, name in kinds if kind == "link"}
    faulted |= {
        ep
        for eps in links
        if canonical_link_name(tuple(eps)) in dead_links
        for ep in eps
    }
    link_count: dict[str, int] = {}
    for eps in links:
        for ep in eps:
            link_count[_node(ep)] = link_count.get(_node(ep), 0) + 1
    endpoints = {n for n, count in link_count.items() if count == 1}
    endpoints |= set(getattr(problem.net_env, "hosts", None) or [])
    for members in (getattr(problem.net_env, "servers", None) or {}).values():
        endpoints |= set(members or [])

    behind = {ep for ep in faulted if _node(ep) in endpoints}
    # Attackers and load generators named in the inject parameters carry the fault.
    values = parsed.model_dump() if hasattr(parsed, "model_dump") else parsed
    actors = {
        item.strip()
        for key, value in (values.items() if isinstance(values, dict) else [])
        if "attacker" in key or key.startswith("load_")
        for entry in (value if isinstance(value, list) else [value])
        if isinstance(entry, str)
        for item in entry.split(",")
        if item.strip() in endpoints
    }
    behind |= {ep for eps in links for ep in eps if _node(ep) in actors}
    # A destination inside a prefix the fault withdraws or hijacks is the fault.
    nets = []
    for value in values.values() if isinstance(values, dict) else []:
        if isinstance(value, str) and "/" in value:
            try:
                nets.append(ipaddress.ip_network(value, strict=False))
            except ValueError:
                pass
    in_fault_prefix = any(
        ipaddress.ip_address(dst_ip) in net
        for net in nets
        if ipaddress.ip_address(dst_ip).version == net.version
    )
    siblings: list[tuple[bool, set[str], list[str]]] = []
    for eps in links:
        hit = [ep for ep in eps if ep in faulted]
        if not hit:
            continue
        if len(eps) == 2:
            behind |= {ep for ep in eps if ep not in hit and _node(ep) in endpoints}
            device = next(
                (_node(ep) for ep in hit if _node(ep) not in endpoints), _node(hit[0])
            )
            ports = [
                ep
                for other in links
                if len(other) == 2 and device in map(_node, other)
                for ep in other
                if _node(ep) != device and _node(ep) in endpoints
            ]
            siblings.append((False, set(map(_node, eps)), ports))
        else:
            siblings.append((True, set(map(_node, eps)), list(eps)))
    behind_nodes = {_node(ep) for ep in behind}
    peers = {ep: far for eps in links if len(eps) == 2 for ep, far in (eps, eps[::-1])}
    addresses: dict[str, str | None] = {}

    def lookup(endpoint: str, with_prefix: bool = False) -> str | None:
        try:
            node, intf = parse_endpoint(endpoint)
            return runtime.get_host_ip(node, intf, with_prefix=with_prefix)
        except RuntimeError:
            return None

    def address(endpoint: str) -> str | None:
        # A root-cause host may be too starved or broken to answer `ip addr`, and
        # router OSes may keep addresses outside the kernel. On a /30 or /31 the
        # far side's prefix still names this end.
        if endpoint not in addresses:
            found = lookup(endpoint)
            far = (
                None
                if found or endpoint not in peers
                else lookup(peers[endpoint], True)
            )
            if far and "/" in far:
                iface = ipaddress.ip_interface(far)
                net = iface.network
                if net.version == 4 and net.prefixlen >= 30:
                    found = next(
                        (str(ip) for ip in net.hosts() if ip != iface.ip), None
                    )
            addresses[endpoint] = found
        return addresses[endpoint]

    def crosses_fault(start: str, ip: str) -> bool:
        """Whether the live forwarding walk from ``start`` to ``ip`` uses the root cause.

        Static and policy routes can send traffic over a failed node that an
        intact link would bypass, so follow each node's kernel route lookup.
        A node that cannot be read ends the walk without a verdict.
        """
        run = getattr(runtime, "exec", None)
        node, seen = start, set()
        while run is not None and node and node not in seen and len(seen) < 16:
            seen.add(node)
            try:
                route = run(node, f"ip -4 route get {ip}", timeout=10)
            except Exception:  # noqa: BLE001 - unreadable nodes end the walk
                return False
            words = str(route).split()
            if not words or words[0] == "local" or "dev" not in words[:-1]:
                return False
            egress = f"{node}:{words[words.index('dev') + 1]}"
            if egress in faulted:
                return True
            hop = words[words.index("via") + 1] if "via" in words[:-1] else ip
            link = next((eps for eps in links if egress in eps), [])
            node = next(
                (
                    _node(ep)
                    for ep in link
                    if ep != egress and (len(link) == 2 or address(ep) == hop)
                ),
                "",
            )
            if node in dead_nodes:
                return True
        return False

    # A host inside a prefix the fault withdraws or hijacks loses its replies too.
    if nets:
        for ep in sorted({ep for eps in links for ep in eps if _node(ep) in endpoints}):
            ip = address(ep)
            if ip and any(
                ipaddress.ip_address(ip) in net
                for net in nets
                if ipaddress.ip_address(ip).version == net.version
            ):
                behind_nodes.add(_node(ep))
    unaffected = sorted(
        ep
        for eps in links
        if len(eps) == 2 and not set(eps) & faulted
        for ep in eps
        if _node(ep) in endpoints
    )
    intent = getattr(problem.net_env, "probe_intent", lambda: None)()
    isolated = intent.isolation_matcher() if intent else lambda _a, _b: False
    if source in behind_nodes or source in dead_nodes:
        # If both ends depend on a failed hub, two spokes may still route
        # through it. Prefer two mutually reachable hosts on one other edge.
        if in_fault_prefix or any(address(ep) == dst_ip for ep in behind):
            by_device: dict[str, list[str]] = {}
            for ep in unaffected:
                if _node(ep) not in behind_nodes and not isolated(source, _node(ep)):
                    by_device.setdefault(_node(peers[ep]), []).append(ep)
            for ports in by_device.values():
                for start in ports:
                    for end in ports:
                        if _node(start) == _node(end) or isolated(
                            _node(start), _node(end)
                        ):
                            continue
                        ip = address(end)
                        if ip and ip != dst_ip and address(start) not in (None, ip):
                            return _node(start), ip
        source = next(
            (
                _node(ep)
                for ep in unaffected
                if _node(ep) not in behind_nodes | dead_nodes
                and not isolated(source, _node(ep))
                and address(ep) not in (None, dst_ip)
            ),
            "",
        )
        if not source:
            return None
    # A failed transit router can cut off a whole access network, including
    # hosts behind switches that are not directly attached to that router.
    if faulted and not in_fault_prefix:
        adjacent: dict[str, set[str]] = {}
        for eps in links:
            nodes = {_node(ep) for ep in eps if ep not in faulted} - dead_nodes
            for node in nodes:
                adjacent.setdefault(node, set()).update(nodes - {node})

        def component(start):
            reached = {start}
            pending = [start]
            while pending:
                new = adjacent.get(pending.pop(), set()) - reached
                reached.update(new)
                pending.extend(new)
            return reached

        def peer_in(nodes, owner):
            for other in unaffected:
                node = _node(other)
                if node in nodes and node != owner and not isolated(node, owner):
                    ip = address(other)
                    if ip and ip != dst_ip:
                        return node, ip
            return None

        reachable = component(source) - behind_nodes
        for ep in unaffected:
            owner = _node(ep)
            if owner in reachable or owner in behind_nodes or address(ep) != dst_ip:
                continue
            # Keep the destination if a peer can reach it. Otherwise use
            # two endpoints on the source side of the cut.
            far = peer_in(component(owner) - behind_nodes, owner)
            if far:
                return far[0], dst_ip
            near = peer_in(reachable, source)
            return (source, near[1]) if near else None
    attached = {_node(ep) for eps in links if source in map(_node, eps) for ep in eps}
    # From the far end of a faulted link, the device's other ports are normally
    # reached across that same link. Segment members only count from inside it.
    neighbors = [
        ep
        for segment, link_nodes, ports in siblings
        if (source in link_nodes if segment else not attached & link_nodes)
        for ep in ports
    ]
    own = [ep for eps in links for ep in eps if _node(ep) == source]
    if not in_fault_prefix and not any(address(ep) in (None, dst_ip) for ep in behind):
        if not any(address(ep) == dst_ip for ep in own):
            if not any(
                isolated(source, _node(ep))
                for ep in unaffected
                if address(ep) == dst_ip
            ) and not crosses_fault(source, dst_ip):
                return source, dst_ip
        else:
            neighbors += [ep for eps in links if set(own) & set(eps) for ep in eps]
    neighbors += unaffected
    # Address the neighbor on the interface that shares the device or segment.
    for endpoint in dict.fromkeys(neighbors):
        candidate, intf = parse_endpoint(endpoint)
        if not candidate or not intf or candidate in behind_nodes:
            continue
        if (
            candidate == source
            or candidate in dead_nodes
            or isolated(source, candidate)
        ):
            continue
        candidate_ip = address(endpoint)
        if (
            candidate_ip
            and candidate_ip != dst_ip
            and not crosses_fault(source, candidate_ip)
        ):
            return source, candidate_ip
    return None


def _note_sibling_control(
    runtime: Any,
    scenario: str,
    parsed: Any,
    topo_size: str,
    payload: dict[str, Any],
    problem: Any,
) -> dict[str, Any]:
    """Record a declared control's outcome, including a failed observation."""
    after = payload.get("after") if isinstance(payload.get("after"), dict) else {}
    details = payload.get("details")
    controls = (
        payload.get("control_ok"),
        after.get("control_ok"),
        details.get("control_ok") if isinstance(details, dict) else None,
    )
    if any(value is False for value in controls):
        return {**payload, "control_ok": False}
    if any(value is True for value in controls):
        return {**payload, "control_ok": True}
    path = _resolve_path(scenario, parsed, topo_size=topo_size, net_env=problem.net_env)
    if path is None or not path.peer_host or path.peer_host == path.src_host:
        return {**payload, "control_unavailable": "scenario declares no peer host"}
    ok: bool | None = None
    source = path.peer_host
    dst_ip = path.dst_ip
    if dst_ip:
        control = _independent_control_ip(problem, parsed, runtime, source, dst_ip)
        if control is None:
            return {
                **payload,
                "control_unavailable": "every peer path crosses the root cause",
            }
        source, dst_ip = control
    url = None
    # A destination the scenario serves over HTTP (a load-balancer VIP) need
    # not answer ICMP, so probe the service itself.
    if dst_ip and path.http_url and urlparse(path.http_url).hostname == dst_ip:
        url = path.http_url
        ok = http_ok(runtime, source, url)
    elif dst_ip:
        ok = ping_ok(runtime, source, dst_ip, count=3)
    elif path.http_url:
        url = path.http_url
        ok = http_ok(runtime, source, url)
    if ok is None:
        return {**payload, "control_unavailable": "no destination to probe"}
    noted = dict(payload)
    noted["control_ok"] = ok
    noted["control_path"] = {
        "source": source,
        "destination_ip": dst_ip,
        "http_url": url,
    }
    return noted


def _control_stage(fault: str, payload: dict[str, Any] | None) -> StageResult:
    body = payload if isinstance(payload, dict) else {}
    after = body.get("after") if isinstance(body.get("after"), dict) else {}
    details = body.get("details") if isinstance(body.get("details"), dict) else {}
    controls = (
        body.get("control_ok"),
        after.get("control_ok"),
        details.get("control_ok"),
    )
    evidence: dict[str, Any] = {"fault": fault}
    if isinstance(body.get("control_path"), dict):
        evidence["path"] = body["control_path"]
    if any(value is False for value in controls):
        return _stage("control_path", "fail", "control path failed", evidence)
    if any(value is True for value in controls):
        return _stage("control_path", "pass", evidence=evidence)
    unavailable = body.get("control_unavailable")
    if unavailable:
        # The lab has no path that avoids the root cause. That is a property of
        # the topology, recorded and reported, and it does not block admission.
        return _stage(
            "control_path",
            "unsupported",
            "no_control_path",
            {**evidence, "why": unavailable},
        )
    return _stage(
        "control_path",
        "unsupported",
        "control path was not measured",
        evidence,
    )


def _artifact_stage(stage: str, raw: dict[str, Any]) -> StageResult:
    present = bool(raw.get("present"))
    return _stage(
        stage,
        "pass" if present else "fail",
        None if present else str(raw.get("error") or "fault artifact absent"),
        raw.get("evidence") if isinstance(raw.get("evidence"), dict) else {},
    )


def _lab_stage(name: str, net_env: Any) -> StageResult:
    """Verify the lab within the same retry window as production startup."""
    try:
        result = verify_lab_with_retry(net_env, full=True)
    except LabVerifyTimeoutError as exc:
        stage = _from_observation(name, exc.last_result, ok=False)
        stage.evidence = {
            **stage.evidence,
            "failed": sorted(exc.failed_checks),
            "max_wait_sec": exc.max_wait_sec,
        }
        return stage
    if result is None:
        return _stage(name, "unsupported", "no_verify_lab")
    checks = result.get("checks") or {}
    ok = bool(result.get("verified")) and bool(checks) and all(checks.values())
    return _from_observation(name, result, ok=ok)


def _deployed_effect_stage(problem, directory):
    """Check the failure's declared intents against its deployed FRR configuration."""
    if hasattr(problem, "sub_faults"):
        return _stage(
            "deployed_effect",
            "not_applicable",
            "Deployed effect check is not applicable to multi-fault tasks",
        )
    from nika.net_env.isp.identity import is_isp_scenario
    from nika.validation.effect import (
        _faulty_batfish_report,
        build_failure_effect_contract,
    )
    from scripts.release_admission.static_gate import modeled_impact

    env = problem.net_env
    contract = env.get_validation_contract()
    if (
        contract is None
        or not is_isp_scenario(contract.scenario)
        or env.backend != "kathara"
        or env.device_profile != "frr"
    ):
        return _stage(
            "deployed_effect",
            "not_applicable",
            "No deployed configuration snapshot adapter for this environment",
        )
    effect = build_failure_effect_contract(problem, contract)
    if not effect.supported:
        return _stage("deployed_effect", "not_applicable", effect.reason)
    failed = {change.intent for change in effect.expected_change}
    scope = failed | set(effect.must_preserve)
    scoped = contract.model_copy(
        update={"intents": tuple(i for i in contract.intents if i.id in scope)}
    )
    report = _faulty_batfish_report(problem, scoped, directory)
    if (
        report is None
        or not report.sanity
        or not scope
        or (not failed and not effect.required_sanity)
        or not effect.has_required_sanity(report)
    ):
        return _stage(
            "deployed_effect",
            "no_evidence",
            "Missing configuration or fault expectation",
        )
    impact, exclusions = modeled_impact(report, scope, failed)
    if exclusions:
        impact["model_limitations"] = exclusions
    if effect.required_sanity:
        impact["required_sanity"] = effect.required_sanity
        if exclusions:
            return _stage(
                "deployed_effect",
                "no_evidence",
                "Incomplete adjacency evidence",
                impact,
            )
    elif impact["status"] == "passed" and not impact["must_fail_ids"]:
        return _stage(
            "deployed_effect",
            "not_applicable",
            "Expected violations are outside the deployed snapshot model",
            impact,
        )
    ok = impact["status"] == "passed"
    return _stage(
        "deployed_effect",
        "pass" if ok else "fail",
        None if ok else "Deployed configuration did not satisfy the fault contract",
        impact,
    )


def _traffic_stage(session, traffic):
    from nika.inspect.adapters import iter_jsonl
    from nika.traffic.profiles import normalize_traffic

    for event in iter_jsonl(Path(session.session_dir) / "nika.jsonl"):
        if event.get("event") != "env_traffic":
            continue
        data = event["data"]
        if (
            data.get("session_id") == session.session_id
            and normalize_traffic(data.get("traffic")) == normalize_traffic(traffic)
            and data.get("process_count", 0) > 0
        ):
            return _stage("baseline_traffic", "pass", evidence=data)
    return _stage(
        "baseline_traffic",
        "no_evidence",
        "Declared traffic has no recorded running processes",
    )


def _sham_stage(observe: Callable[[], tuple[bool, dict[str, Any]]]) -> StageResult:
    """Evaluate the symptom predicate on the healthy lab. It must not hold."""
    ok, payload = observe()
    payload = payload if isinstance(payload, dict) else {}
    status, reason = classify_observation(payload, ok=None)
    if status in {"fail", "no_evidence", "unsupported", "skipped"} and payload.get(
        "error"
    ):
        return _stage("sham_symptom", status, reason, payload)
    if ok:
        return _stage(
            "sham_symptom",
            "fail",
            "the symptom predicate holds on the healthy lab",
            payload,
        )
    return _stage("sham_symptom", "pass", None, payload)


def _custom_baseline_stage(fault: str, problem: Any, parsed: Any) -> StageResult:
    own = evaluate_custom_baseline(fault, problem, parsed)
    if own is None:
        return _stage(
            "baseline_path",
            "unsupported",
            "the fault declares no same-metric healthy baseline",
            {"scope": fault},
        )
    ok, evidence = own
    return _stage(
        "baseline_path",
        "pass" if ok else "fail",
        None if ok else "the symptom signal was not healthy before inject",
        evidence,
    )


def _agent_view_stage(name: str, measure: Callable[[], dict[str, Any]]) -> StageResult:
    """Healthy agent view: fail on checks that failed in every round."""

    def stage() -> StageResult:
        try:
            evidence = measure()
        except Exception as exc:  # noqa: BLE001 - record probe errors separately from case failures
            return _stage(name, "no_evidence", f"{type(exc).__name__}: {exc}"[:500])
        violated = int(evidence.get("violated_count") or 0)
        if violated:
            return _stage(
                name,
                "fail",
                f"{violated} check(s) an agent would read as a fault failed in every round",
                evidence,
            )
        if not any(evidence.get("checks", {}).values()):
            return _stage(name, "no_evidence", "no agent-view check ran", evidence)
        return _stage(name, "pass", evidence=evidence)

    return _timed(name, stage)


def _leak_stage(measure: Callable[[], dict[str, Any]]) -> StageResult:
    """Injection leak scan: fail on any fault-revealing artifact."""

    def stage() -> StageResult:
        try:
            evidence = measure()
        except Exception as exc:  # noqa: BLE001 - record probe errors separately from case failures
            return _stage(
                "leak_scan", "no_evidence", f"{type(exc).__name__}: {exc}"[:500]
            )
        flagged = int(evidence.get("flagged_count") or 0)
        if flagged:
            return _stage(
                "leak_scan",
                "fail",
                f"inject left {flagged} artifact(s) that name NIKA or the fault, "
                "or copy pre-fault state",
                evidence,
            )
        if unreadable := evidence.get("unreadable_nodes"):
            return _stage(
                "leak_scan",
                "no_evidence",
                f"incomplete snapshots on {len(unreadable)} node(s): {', '.join(unreadable)}",
                evidence,
            )
        if not evidence.get("nodes_scanned"):
            return _stage("leak_scan", "no_evidence", "no node was readable", evidence)
        return _stage("leak_scan", "pass", evidence=evidence)

    return _timed("leak_scan", stage)


def _recorded_mesh_clean(output: str) -> bool:
    try:
        rows = json.loads(output)
    except ValueError:
        return False
    if isinstance(rows, dict):
        rows = [rows]
    return (
        isinstance(rows, list)
        and len(rows) == 1
        and isinstance(rows[0], dict)
        and rows[0].get("value") == 0
    )


def _run_oracle(
    session_id: str, planned: dict[str, dict[str, Any]] | None = None
) -> tuple[Path, dict[str, Any]]:
    from nika.agents.mcp_config import agent_facing_mcp_session_id, engine_gateway
    from nika.agents.oracle.agent import ORACLE_FILENAME, FaultVerdict, OracleAgent
    from nika.agents.oracle.plan import fault_plan
    from nika.benchmark_engine.protocol import GatewayRequest
    from nika.problems.compat import is_published_legacy_release
    from nika.problems.support.oracle import Check, OraclePlaybook, OracleStep
    from nika.runtime.factory import resolve_backend

    class AdmissionOracle(OracleAgent):
        """Run controls without changing injection records or the agent's tools."""

        def _faults(self):
            release = getattr(self.session, "benchmark_version", None)
            if planned is None:
                faults = super()._faults()
                if is_published_legacy_release(release):
                    return faults
                for fault in faults:
                    if is_healthy_case(fault.fault_type):
                        # Current sessions expose recorded probes through Prometheus.
                        fault.finding = "Recorded probes match the reachability policy."
                        fault.playbook = OraclePlaybook(
                            finding=fault.finding,
                            anomaly=False,
                            steps=[
                                OracleStep(
                                    "Check endpoint reachability and isolation.",
                                    "prometheus_query",
                                    {
                                        "query": 'sum(min_over_time(probe_success{expected="reachable"}[1m]) < bool 1) + (sum(max_over_time(probe_success{expected="isolated"}[1m])) or vector(0))'
                                    },
                                    Check(
                                        "no recorded reachability violations",
                                        _recorded_mesh_clean,
                                    ),
                                    evidence=True,
                                    attempts=2,
                                    interval_sec=20,
                                )
                            ],
                        )
                return faults
            params = dict(self.session.scenario_params or {})
            params.setdefault("backend", resolve_backend(self.session))
            verdicts = []
            for name, inject in planned.items():
                plan = fault_plan(
                    name,
                    self.scenario_name,
                    params,
                    inject,
                    release=release,
                )
                verdicts.append(
                    FaultVerdict(
                        name,
                        plan.playbook.finding,
                        plan.playbook.anomaly,
                        plan.root_causes,
                        playbook=plan.playbook,
                    )
                )
            return verdicts

    agent = AdmissionOracle(
        agent_facing_mcp_session_id(session_id), stream_output=False
    )
    path = Path(agent.session_dir) / ORACLE_FILENAME
    # A planned run is a control: keep the task's own Oracle result in place.
    kept = path.read_bytes() if planned is not None and path.is_file() else None
    task = getattr(agent.session, "task_description", None) or ""
    if planned is None and not task:
        raise ValueError("the session has no prepared task description")
    try:
        if kept is not None:
            path.unlink()
        with engine_gateway(session_id, agent.session_dir, GatewayRequest()):
            asyncio.run(agent.diagnose(task))
        result = json.loads(path.read_text())
    finally:
        if planned is not None:
            if kept is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(kept)

    return path, result


def _fault_summaries(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in fault.items() if key != "steps"}
        for fault in result.get("faults") or []
    ]


def _oracle_stage(
    session_id: str, expected_faults: set[str] | None = None
) -> StageResult:
    """Require the reference playbook to diagnose this lab through MCP."""

    def diagnose() -> StageResult:
        try:
            path, result = _run_oracle(session_id)
        except ValueError as exc:
            if str(exc) == "the session has no prepared task description":
                return _stage("oracle", "no_evidence", str(exc))
            raise
        faults = result.get("faults") or []
        solved = (
            result.get("solved") is True
            and bool(faults)
            and all(fault.get("confirmed") is True for fault in faults)
            and (
                expected_faults is None
                or {fault.get("fault_type") for fault in faults} == expected_faults
            )
        )
        return _stage(
            "oracle",
            "pass" if solved else "fail",
            None if solved else "Oracle did not confirm the task from live evidence",
            {"path": str(path), "solved": solved, "faults": _fault_summaries(result)},
        )

    return _timed("oracle", diagnose)


def _negative_control_plan(
    session_id: str, planned: dict[str, dict[str, Any]], stage: str
) -> StageResult:
    """Only completed observations across every planned fault can rule them out."""

    def diagnose():
        from nika.agents.oracle.agent import _FAILED_CALL

        _, result = _run_oracle(session_id, planned=planned)
        raw_faults = result.get("faults") or []
        faults = _fault_summaries(result)
        evidence = {"faults": faults}
        if (
            len(raw_faults) != len(planned)
            or {entry.get("fault_type") for entry in raw_faults} != set(planned)
            or any(
                entry.get("error") or type(entry.get("confirmed")) is not bool
                for entry in raw_faults
            )
        ):
            return _stage(stage, "no_evidence", "missing diagnosis", evidence)
        for entry in raw_faults:
            steps = [step for step in entry.get("steps", []) if step.get("evidence")]
            if not steps or any(
                type(step.get("passed")) is not bool
                or not step.get("attempts")
                or _FAILED_CALL.match(step.get("excerpt", "").lstrip())
                for step in steps
            ):
                return _stage(
                    stage,
                    "no_evidence",
                    "reference diagnosis did not complete its observations",
                    evidence,
                )
        if any(entry["confirmed"] for entry in raw_faults):
            return _stage(
                stage, "fail", "diagnosis confirmed on a negative control", evidence
            )
        return _stage(stage, "pass", evidence=evidence)

    return _timed(stage, diagnose)


def _negative_control(session_id, fault, inject, stage):
    """Only a completed observation can rule out the planned failure."""
    return _negative_control_plan(session_id, {fault: inject}, stage)


def _sham_oracle_stage(session_id, fault, inject):
    return _negative_control(session_id, fault, inject, "sham_oracle")


def _multi_sham_oracle_stage(
    session_id: str, planned: dict[str, dict[str, Any]]
) -> StageResult:
    return _negative_control_plan(session_id, planned, "sham_oracle")


def _confusable_plans(
    fault: str, identity: Any, scenario_params: dict[str, Any], net_env: Any, shared=()
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Inject params of each look-alike failure, aimed where ``fault`` was injected.

    Each look-alike starts from its own target on this scenario and takes the
    task's inject fields it shares, so its playbook inspects the same place.
    """
    from nika.problems.support.benchmark_targets import NoValidTargetError, role_nodes
    from nika.problems.support.router_ops import (
        target_nodes,
        unsupported_native_targets,
    )
    from nika.workflows.benchmark.inject_resolve import (
        resolve_inject_params,
        validate_benchmark_case,
    )

    isp_options = {
        key: getattr(identity, key, None) or scenario_params.get(key)
        for key in ("igp", "bgp_mode", "backend", "device_profile")
        if getattr(identity, key, None) or scenario_params.get(key)
    }
    if getattr(identity, "rpki", None):
        isp_options["rpki"] = identity.rpki.lower() == "true"
    topo_size = identity.topo_size or str(getattr(net_env, "topo_size", "") or "")
    planned: dict[str, dict[str, Any]] = {}
    skipped: dict[str, str] = {}
    for other in neighbors(fault):
        if other in shared:
            continue
        cls = get_problem_class(
            other, identity.scenario, scenario_params.get("release")
        )
        if cls is None:
            skipped[other] = "Failure is not registered for this release."
            continue
        if not cls.is_compatible(
            identity.scenario,
            isp_options.get("device_profile"),
            backend=isp_options.get("backend"),
        ):
            skipped[other] = "Failure is not supported on this deployment."
            continue
        try:
            base = resolve_inject_params(
                other,
                identity.scenario,
                topo_size,
                isp_options=isp_options or None,
                net_env=net_env,
            )
        except NoValidTargetError as exc:
            skipped[other] = str(exc)
            continue
        fields = cls.Params.model_fields
        aimed = {
            **base,
            **{key: value for key, value in identity.inject.items() if key in fields},
        }
        # Device and link faults use different field names for the same
        # attachment. Aim both playbooks at that attachment, not two defaults.
        if "forwarding_device" in identity.inject and "host_name" in fields:
            aimed["host_name"] = identity.inject["forwarding_device"]
        if "host_name" in identity.inject and "forwarding_device" in fields:
            target = identity.inject["host_name"]
            port = identity.inject.get("intf_name")
            forwarding = set(net_env.routers or []) | set(net_env.switches or [])
            if target in forwarding:
                aimed["forwarding_device"] = target
            else:
                for _, ends in iter_link_termination_points(net_env):
                    if f"{target}:{port}" not in ends:
                        continue
                    for end in ends:
                        node, intf = parse_endpoint(str(end))
                        if node in forwarding:
                            aimed.update(forwarding_device=node, intf_name=intf)
                            break
        from itertools import chain

        from nika.workflows.benchmark.inject_enumerate import enumerate_inject_params

        options = enumerate_inject_params(
            other,
            identity.scenario,
            topo_size,
            isp_options=isp_options or None,
            net_env=net_env,
        )
        # A control-plane object has no host_name to copy. Prefer a legal
        # target directly attached to its control node over an unrelated leaf.
        control = identity.inject.get("control_node")
        nearby = []
        if control and "host_name" in fields and "host_name" not in identity.inject:
            attached = {
                _node(ep)
                for _, ends in iter_link_termination_points(net_env)
                if control in map(_node, ends)
                for ep in ends
            }
            nearby = [p for p in options if p.get("host_name") in attached]
        # The copied task target must fill a role this failure can target, for
        # example a host for a host-only failure, not a router.
        roles = {
            node
            for row in (base, *options)
            for target in target_nodes(row)
            for node in role_nodes(net_env, target)
        }
        if not set(target_nodes(aimed)) <= roles:
            aimed = base
        validate_target = getattr(cls, "validate_confusable_target", None)
        for params in chain(nearby, (aimed, base), options):
            unsupported = unsupported_native_targets(cls, net_env, target_nodes(params))
            if unsupported:
                skipped[other] = f"No native implementation for {unsupported}"
                continue
            try:
                if validate_target and not is_published_legacy_release(
                    scenario_params.get("release")
                ):
                    validate_target(net_env, params)
                validate_benchmark_case(
                    identity.scenario,
                    other,
                    params,
                    topo_size,
                    isp_options=isp_options or None,
                    net_env=net_env,
                    release=scenario_params.get("release"),
                )
            except ValueError as exc:
                skipped[other] = str(exc)
                continue
            planned[other] = params
            skipped.pop(other, None)
            break
    return planned, skipped


def load_neighbor_environment(row):
    from nika.problems.rca.inventory import load_offline_net_env
    from scripts.release_admission.environment import deployment_options

    options = deployment_options(row)
    return load_offline_net_env(row["scenario"], **options), options


def neighbor_rows(row, shared=()):
    """Resolve concrete look-alike deployments for one reference diagnosis."""
    if len(row_problems(row)) > 1:
        return [], {
            "multi_fault": "Confusable neighbor controls are not applicable to multi-fault tasks"
        }
    identity = identity_from_row(row)
    if is_healthy_case(identity.fault) or not set(neighbors(identity.fault)).difference(
        shared
    ):
        return [], {}
    env, options = load_neighbor_environment(row)
    plans, skipped = _confusable_plans(identity.fault, identity, options, env, shared)
    return [
        {**row, "problem": fault, "inject": params} for fault, params in plans.items()
    ], skipped


def cross_observation(session_id, source):
    identity = identity_from_row(source)

    return _negative_control(
        session_id, identity.fault, identity.inject, "neighbor_oracle"
    )


def fallback_check(source, target):
    from nika.utils.session import Session
    from nika.workflows.failure.inject import inject_prepared_failure, prepare_failure

    with deployed(target) as sid:
        session = Session().load_running_session(session_id=sid)
        fault = target["problem"]
        params = target["inject"]
        prepared = prepare_failure(session, [fault], params)
        provenance = capture_provenance(sid, prepared.problem.runtime)
        if (
            target.get("traffic")
            and _traffic_stage(session, target["traffic"]).status != "pass"
        ):
            return _stage(
                "neighbor_oracle", "no_evidence", "Look-alike workload did not start"
            )
        baseline = _lab_stage("baseline_lab", prepared.problem.net_env)
        if baseline.status != "pass":
            return _stage(
                "neighbor_oracle",
                "fail",
                "look-alike baseline failed",
                baseline.model_dump(),
            )
        verified = inject_prepared_failure(
            session, [fault], prepared, param_overrides=params
        )
        if not verified or verified.get("verified") is not True:
            return _stage("neighbor_oracle", "fail", "look-alike injection failed")
        stage = cross_observation(sid, source)
        provenance.completed_at = datetime.now(UTC).isoformat()
        stage.evidence["provenance"] = provenance.model_dump()
        return stage


def neighbor_stage(checks, skipped):
    from scripts.release_admission.environment import admission_status

    if not checks:
        return _stage(
            "neighbor_oracle",
            "not_applicable",
            "no_confusable_on_scenario",
            {"skipped": skipped},
        )
    return _stage(
        "neighbor_oracle",
        admission_status([check.status for check in checks.values()]),
        evidence={
            "checks": {key: check.model_dump() for key, check in checks.items()},
            "skipped": skipped,
        },
    )


def _member_baseline(
    runtime: Any,
    scenario: str,
    topo_size: str,
    fault: str,
    problem: Any,
    parsed: Any,
) -> tuple[StageResult, Any]:
    probe = declared_probe(fault)
    if probe == "custom":
        return _custom_baseline_stage(fault, problem, parsed), None
    path = _resolve_path(scenario, parsed, topo_size=topo_size, net_env=problem.net_env)
    if path is None:
        return _stage("baseline_path", "no_evidence", "no_probe_path"), None
    snap = run_probe_snapshot(runtime, probe, path, params=parsed)
    return _baseline_path(probe, snap), snap


def _multi_baseline_path_stage(
    runtime: Any,
    scenario: str,
    topo_size: str,
    fault_pairs: list[tuple[str, Any]],
    sub_params: dict[str, Any],
    before_by_problem: dict[str, Any],
) -> StageResult:
    results: dict[str, StageResult] = {}
    for name, sub_fault in fault_pairs:
        stage, snap = _member_baseline(
            runtime, scenario, topo_size, name, sub_fault, sub_params.get(name)
        )
        before_by_problem[name] = snap
        results[name] = stage
    status = admission_status([stage.status for stage in results.values()])
    failed = [name for name, stage in results.items() if stage.status != "pass"]
    reason = (
        None
        if status == "pass"
        else f"member baseline_path failed for {', '.join(failed)}"
    )
    return _stage(
        "baseline_path",
        status,
        reason,
        {"problems": {name: stage.model_dump() for name, stage in results.items()}},
    )


def _multi_sham_symptom_stage(
    fault_pairs: list[tuple[str, Any]],
    observe_member: Callable[[str, Any], tuple[bool, dict[str, Any]]],
) -> StageResult:
    results = {
        name: _sham_stage(
            lambda name=name, sub_fault=sub_fault: observe_member(name, sub_fault)
        )
        for name, sub_fault in fault_pairs
    }
    status = admission_status([stage.status for stage in results.values()])
    failed = [name for name, stage in results.items() if stage.status != "pass"]
    reason = (
        None
        if status == "pass"
        else f"member sham_symptom failed for {', '.join(failed)}"
    )
    return _stage(
        "sham_symptom",
        status,
        reason,
        {"problems": {name: stage.model_dump() for name, stage in results.items()}},
    )


def _composite_symptom_stage(
    stage_name: str,
    fault_pairs: list[tuple[str, Any]],
    observe_member: Callable[[str, Any], tuple[bool, dict[str, Any]]],
) -> StageResult:
    """Evaluate each member symptom probe; pass when at least one observes a symptom."""
    per_member: dict[str, dict[str, Any]] = {}
    for name, sub_fault in fault_pairs:
        ok, payload = observe_member(name, sub_fault)
        member = _from_observation(stage_name, payload, ok=ok)
        per_member[name] = {
            "status": member.status,
            "reason": member.reason,
            "observed": bool(ok and member.status == "pass"),
            "evidence": member.evidence,
        }
    observed = [name for name, item in per_member.items() if item["observed"]]
    unobserved = [name for name in per_member if name not in observed]
    evidence = {
        "problems": per_member,
        "observed_problems": observed,
        "unobserved_problems": unobserved,
    }
    if observed:
        return _stage(stage_name, "pass", evidence=evidence)
    status = (
        admission_status([item["status"] for item in per_member.values()])
        if per_member
        else "no_evidence"
    )
    return _stage(
        stage_name,
        status,
        "no member symptom probe observed a network effect",
        evidence,
    )


def check_open_session(
    session_id: str, row: dict[str, Any], *, reverse=(), defer_neighbors=False
) -> CaseResult:
    """Check a case whose lab is already deployed. Does not close the session."""
    from nika.net_env.isp.identity import is_isp_scenario
    from nika.net_env.net_env_pool import get_net_env_instance
    from nika.utils.session import Session
    from nika.workflows.failure.inject import inject_prepared_failure, prepare_failure

    identity = identity_from_row(row)
    fault = identity.fault
    probe = "" if is_healthy_case(fault) else declared_probe(fault)
    session = Session().load_running_session(session_id=session_id)
    kwargs = dict(getattr(session, "scenario_params", None) or {})
    kwargs.pop("traffic", None)
    kwargs.pop("telemetry", None)
    # Session metadata records the fixed ISP scale for benchmark sampling.
    # The scenario id owns the topology, and the lab constructor rejects topo_size.
    if is_isp_scenario(session.scenario_name):
        kwargs.pop("topo_size", None)
        kwargs.pop("topo", None)
    net_env = get_net_env_instance(session.scenario_name, **kwargs)
    provenance = capture_provenance(session_id, net_env._build_runtime())
    stages: list[StageResult] = []

    cross_checks = {}

    def done() -> CaseResult:
        return CaseResult(
            identity=identity,
            stages=stages,
            symptom_probe=probe,
            provenance=provenance,
            cross_checks=cross_checks,
        )

    if identity.traffic:
        stages.append(
            _timed(
                "baseline_traffic", lambda: _traffic_stage(session, identity.traffic)
            )
        )
    stages.append(_timed("baseline_lab", lambda: _lab_stage("baseline_lab", net_env)))

    def view(name: str) -> StageResult:
        from scripts.release_admission.agent_view import run_agent_view

        return _agent_view_stage(
            name,
            lambda: run_agent_view(
                session_id, net_env, identity.scenario, identity.topo_size
            ),
        )

    if is_healthy_case(fault):
        from nika.workflows.benchmark.healthy import write_healthy_session_artifacts

        clock = time.monotonic()
        stages.append(view("agent_view"))
        write_healthy_session_artifacts(session_id)
        stages.append(_oracle_stage(session_id))
        # The agent view runs inside the wait, so final_lab keeps its offset.
        time.sleep(
            max(0.0, PERSISTENCE_WAIT_SEC + FINAL_WAIT_SEC - (time.monotonic() - clock))
        )
        stages.append(_timed("final_lab", lambda: _lab_stage("final_lab", net_env)))
        return done()

    problems = row_problems(row)
    multi_fault = len(problems) > 1
    release = row.get("_release")
    missing_classes = [
        name
        for name in problems
        if get_problem_class(name, identity.scenario, release) is None
    ]
    if missing_classes or probe == "undeclared":
        stages.append(_stage("baseline_path", "unsupported", f"no symptom for {fault}"))
        return done()

    prepared = prepare_failure(session, problems, identity.inject)
    problem, parsed = prepared.problem, prepared.params
    runtime = problem.runtime
    size = identity.topo_size or "s"
    before: Any = None
    before_by_problem: dict[str, Any] = {}
    fault_pairs = problem._fault_pairs() if multi_fault else [(fault, problem)]
    sub_params = (
        parsed.sub_params
        if multi_fault and hasattr(parsed, "sub_params")
        else {fault: parsed}
    )

    def baseline() -> StageResult:
        nonlocal before
        if multi_fault:
            return _multi_baseline_path_stage(
                runtime,
                identity.scenario,
                size,
                fault_pairs,
                sub_params,
                before_by_problem,
            )
        stage, snap = _member_baseline(
            runtime, identity.scenario, size, fault, problem, parsed
        )
        before = snap
        return stage

    def observe() -> tuple[bool, dict[str, Any]]:
        ok, payload = evaluate_symptom(
            runtime,
            fault,
            parsed,
            scenario=identity.scenario,
            topo_size=size,
            before=before,
            problem=problem,
        )
        return ok, payload if isinstance(payload, dict) else {}

    def observe_member(name: str, sub_fault: Any) -> tuple[bool, dict[str, Any]]:
        ok, payload = evaluate_symptom(
            runtime,
            name,
            sub_params.get(name),
            scenario=identity.scenario,
            topo_size=size,
            before=before_by_problem.get(name),
            problem=sub_fault,
        )
        return ok, payload if isinstance(payload, dict) else {}

    stages.append(_timed("baseline_path", baseline))
    if multi_fault:
        stages.append(_multi_sham_oracle_stage(session_id, nested_inject_map(row)))
        stages.append(
            _timed(
                "sham_symptom",
                lambda: _multi_sham_symptom_stage(fault_pairs, observe_member),
            )
        )
    else:
        stages.append(_sham_oracle_stage(session_id, fault, identity.inject))
        stages.append(_timed("sham_symptom", lambda: _sham_stage(observe)))
    scan: Any = None
    scan_error = "the pre-inject snapshot did not run"
    from scripts.release_admission.agent_view import GENERIC_TOKENS, leak_scan_for

    stages.append(view("baseline_agent_view"))
    try:
        scan = leak_scan_for(net_env, problems[0])
        if multi_fault:
            from nika.audit.leaks import fault_tokens

            tokens = list(
                dict.fromkeys(
                    [
                        *GENERIC_TOKENS,
                        *(token for name in problems for token in fault_tokens(name)),
                    ]
                )
            )
            scan.pattern = "|".join(tokens)
        scan.capture_before()
    except Exception as exc:  # noqa: BLE001 - recorded by the leak stage
        scan, scan_error = None, f"{type(exc).__name__}: {exc}"

    def leak() -> dict[str, Any]:
        if scan is None:
            raise RuntimeError(scan_error)
        return scan.capture_after_and_diff()

    def inject() -> StageResult:
        expected_root_causes = row.get("root_causes")
        if (
            "root_causes" in row
            and expected_root_causes is not None
            and not expected_root_causes
        ):
            raise ValueError("Fault task declares empty root_causes")
        verify = inject_prepared_failure(
            session,
            problems,
            prepared,
            param_overrides=identity.inject,
            expected_root_causes=expected_root_causes,
        )
        verified = bool(isinstance(verify, dict) and verify.get("verified"))
        details = verify.get("details") if isinstance(verify, dict) else {}
        return _stage(
            "inject_artifact",
            "pass" if verified else "fail",
            None if verified else "verify_fault reported the artifact absent",
            details if isinstance(details, dict) else {"details": details},
        )

    stages.append(_timed("inject_artifact", inject))
    # Read right after inject, before the admission probes touch the lab.
    stages.append(_leak_stage(leak))
    stages.append(
        _timed(
            "deployed_effect",
            lambda: _deployed_effect_stage(problem, Path(session.session_dir)),
        )
    )
    symptom_payload: dict[str, Any] = {}

    if multi_fault:
        stages.append(
            _timed(
                "symptom",
                lambda: _composite_symptom_stage(
                    "symptom", fault_pairs, observe_member
                ),
            )
        )
        stages.append(
            _stage(
                "control_path",
                "unsupported",
                "no_control_path",
                {
                    "fault": fault,
                    "why": "multi-fault tasks do not declare a single-fault control path",
                },
            )
        )
    else:

        def symptom() -> StageResult:
            nonlocal symptom_payload
            ok, payload = observe()
            symptom_payload = _note_sibling_control(
                runtime, identity.scenario, parsed, size, payload, problem
            )
            return _from_observation("symptom", symptom_payload, ok=ok)

        stages.append(_timed("symptom", symptom))
        stages.append(_control_stage(fault, symptom_payload))
    stages.append(_oracle_stage(session_id, expected_faults=set(problems)))
    if not multi_fault and all(
        stage.status == "pass"
        for stage in stages
        if stage.stage
        in {"baseline_lab", "baseline_traffic", "inject_artifact", "symptom"}
    ):
        for source in reverse:
            cross_checks[identity_from_row(source).key()] = cross_observation(
                session_id, source
            )
    if not defer_neighbors:
        targets, skipped = neighbor_rows(row)
        checks = {
            identity_from_row(target).key(): fallback_check(row, target)
            for target in targets
        }
        stages.append(neighbor_stage(checks, skipped))

    for label, wait in (
        ("persistence", PERSISTENCE_WAIT_SEC),
        ("final", FINAL_WAIT_SEC),
    ):
        time.sleep(wait)
        stages.append(
            _timed(
                f"{label}_artifact",
                lambda label=label: _artifact_stage(
                    f"{label}_artifact", recheck_artifact_with_retry(problem, parsed)
                ),
            )
        )

        def again(label: str = label) -> StageResult:
            if multi_fault:
                return _composite_symptom_stage(
                    f"{label}_symptom", fault_pairs, observe_member
                )
            ok, payload = observe()
            return _from_observation(f"{label}_symptom", payload, ok=ok)

        stages.append(_timed(f"{label}_symptom", again))
    return done()


@contextmanager
def deployed(row):
    """Start the selected deployment and close the owned session on exit."""
    from nika.net_env.net_env_pool import scenario_requires_topo_size
    from nika.utils.session_id import resolve_session_tag
    from nika.workflows.env.start import start_net_env
    from nika.workflows.session.close import close_session

    scenario = str(row["scenario"])
    size = row.get("topo_size") or None
    if size and not scenario_requires_topo_size(scenario):
        size = None
    kwargs: dict[str, Any] = {}
    for key in (
        "topo",
        "igp",
        "bgp_mode",
        "rpki",
        "backend",
        "device_profile",
        "traffic",
        "telemetry",
    ):
        if key in row and row[key] is not None:
            kwargs[key] = row[key]
    session_id = start_net_env(
        scenario,
        size,
        session_tag=resolve_session_tag(context="test"),
        release=row.get("_release"),
        **kwargs,
    )
    try:
        if release := row.get("_release"):
            from nika.utils.session import Session

            session = Session().load_running_session(session_id=session_id)
            session.update_session("benchmark_version", release)
        yield session_id
    finally:
        close_session(session_id, undeploy=True, status="finished")


def check_case(row, *, reverse=(), shared=()):
    """Check one deployment, then collect any controls absent from the batch."""
    with deployed(row) as sid:
        case_result = check_open_session(
            sid, row, reverse=reverse, defer_neighbors=True
        )
    if not is_healthy_case(row["problem"]):
        targets, skipped = neighbor_rows(row, shared)
        checks = {
            actual: _stage(
                "neighbor_oracle", "no_evidence", "pending matrix observation"
            )
            for keys in dict(shared).values()
            for actual in keys
        }
        for target in targets:
            key = identity_from_row(target).key()
            checks[key] = _timed("neighbor_oracle", lambda: fallback_check(row, target))
        case_result.stages.append(neighbor_stage(checks, skipped))
    if case_result.provenance is not None:
        case_result.provenance.completed_at = datetime.now(UTC).isoformat()
    return case_result
