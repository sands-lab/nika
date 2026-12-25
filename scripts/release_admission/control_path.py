"""Control-path selection and observation for live release admission checks."""

from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlparse

from nika.failures.rca.inventory import (
    canonical_link_name,
    iter_link_termination_points,
    parse_endpoint,
)
from nika.probes.network import http_ok, ping_ok
from nika.validation.symptom.probe import resolve_probe_path
from scripts.release_admission.environment import StageResult


def _stage(
    stage: str, status: str, reason: str | None = None, evidence: dict | None = None
) -> StageResult:
    return StageResult(
        stage=stage,
        status=status,  # type: ignore[arg-type]
        reason=reason,
        evidence=evidence or {},
    )


def _node(endpoint: str) -> str:
    return parse_endpoint(endpoint)[0] or ""


def _independent_control_ip(
    failure: Any, parsed: Any, runtime: Any, source: str, dst_ip: str
) -> tuple[str, str] | None:
    """Return a control ``(source, destination)`` that does not depend on the root cause."""
    if getattr(failure, "net_env", None) is None:
        return source, dst_ip
    try:
        resources = failure.root_cause_resources(parsed)
    except Exception:  # noqa: BLE001 - faults without resolvable resources
        resources = []
    kinds = [(str(getattr(r.kind, "value", r.kind)), r.node, r.name) for r in resources]
    dead_nodes = {n for kind, n, _ in kinds if kind == "node" and n}
    links = [
        [str(ep) for ep in tps]
        for _key, tps in iter_link_termination_points(failure.net_env)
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
    endpoints |= set(getattr(failure.net_env, "hosts", None) or [])
    for members in (getattr(failure.net_env, "servers", None) or {}).values():
        endpoints |= set(members or [])

    behind = {ep for ep in faulted if _node(ep) in endpoints}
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
        """Whether the live forwarding walk from ``start`` to ``ip`` uses the root cause."""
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
    intent = getattr(failure.net_env, "probe_intent", lambda: None)()
    isolated = intent.isolation_matcher() if intent else lambda _a, _b: False
    if source in behind_nodes or source in dead_nodes:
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
    if faulted and not in_fault_prefix:
        adjacent: dict[str, set[str]] = {}
        for eps in links:
            nodes = {_node(ep) for ep in eps if ep not in faulted} - dead_nodes
            for node in nodes:
                adjacent.setdefault(node, set()).update(nodes - {node})

        def component(start: str) -> set[str]:
            reached = {start}
            pending = [start]
            while pending:
                new = adjacent.get(pending.pop(), set()) - reached
                reached.update(new)
                pending.extend(new)
            return reached

        def peer_in(nodes: set[str], owner: str) -> tuple[str, str] | None:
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
            far = peer_in(component(owner) - behind_nodes, owner)
            if far:
                return far[0], dst_ip
            near = peer_in(reachable, source)
            return (source, near[1]) if near else None
    attached = {_node(ep) for eps in links if source in map(_node, eps) for ep in eps}
    peer_candidates = [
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
            peer_candidates += [
                ep for eps in links if set(own) & set(eps) for ep in eps
            ]
    peer_candidates += unaffected
    for endpoint in dict.fromkeys(peer_candidates):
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
    failure: Any,
) -> dict[str, Any]:
    """Record a declared control's outcome, including a failed observation."""
    after_raw = payload.get("after")
    after: dict[str, Any] = after_raw if isinstance(after_raw, dict) else {}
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
    path = resolve_probe_path(
        scenario, parsed, topo_size=topo_size, net_env=failure.net_env
    )
    if path is None or not path.peer_host or path.peer_host == path.src_host:
        return {**payload, "control_unavailable": "scenario declares no peer host"}
    ok: bool | None = None
    source = path.peer_host
    dst_ip = path.dst_ip
    if dst_ip:
        control = _independent_control_ip(failure, parsed, runtime, source, dst_ip)
        if control is None:
            return {
                **payload,
                "control_unavailable": "every peer path crosses the root cause",
            }
        source, dst_ip = control
    url = None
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
    after_raw = body.get("after")
    after: dict[str, Any] = after_raw if isinstance(after_raw, dict) else {}
    details_raw = body.get("details")
    details: dict[str, Any] = details_raw if isinstance(details_raw, dict) else {}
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
