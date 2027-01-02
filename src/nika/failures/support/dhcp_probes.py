"""DHCP client symptom probes (test-path only).

Spoofed-option faults read the configuration the client applied from its
lease and the reachability it implies. Missing-subnet and service-down faults
also send a one-shot DHCPDISCOVER that never applies the offered lease; both
renew client leases at inject, so the client is left without an address.
"""

from __future__ import annotations

import re
import time
from typing import Any

from nika.failures.support import audit_state
from nika.probes.results import build_verify_result
from nika.runtime.base import LabRuntime

_NAME = "web0.local"
_RENEWAL_REREADS = 2
_RENEWAL_REREAD_SEC = 3.0
_CLIENT_STATE = (
    "ip -4 -o addr show dev eth0 scope global; echo @route; "
    "ip -4 route show default; echo @dns; cat /etc/resolv.conf"
)
_DISCOVER = (
    "d=$(mktemp -d); printf 'timeout 4;\\n' > $d/c; "
    "timeout 8 dhclient -1 -d -v -cf $d/c -sf /bin/true -lf $d/l -pf $d/p eth0 2>&1; "
    "rm -rf $d"
)


def _client(failure: Any, params: Any) -> str:
    named = getattr(params, "host_name_2", None)
    return named or failure.net_env.default_probe_path().src_host


def _client_state(runtime: LabRuntime, host: str) -> dict[str, Any] | None:
    out = runtime.exec(host, _CLIENT_STATE, timeout=10)
    if "@route" not in out or "@dns" not in out:
        return None
    addr, rest = out.split("@route", 1)
    route, dns = rest.split("@dns", 1)
    inet = re.search(r"inet (\S+)", addr)
    via = re.search(r"default via (\S+)", route)
    return {
        "address": inet.group(1) if inet else None,
        "gateway": via.group(1) if via else None,
        "dns": re.findall(r"^nameserver\s+(\S+)", dns, re.M),
    }


def _ping(runtime: LabRuntime, host: str, ip: str) -> int | None:
    """Echo replies received out of 2, or ``None`` when ping did not report."""
    out = runtime.exec(host, f"ping -c 2 -W 2 {ip}", timeout=15)
    match = re.search(r"(\d+) received", out)
    if match:
        return int(match.group(1))
    return 0 if "Network is unreachable" in out else None


def _resolve(runtime: LabRuntime, host: str, server: str = "") -> list[str] | None:
    """A answers for ``_NAME``; ``[]`` when resolution failed, ``None`` if unparsed."""
    at = f"@{server} " if server else ""
    out = runtime.exec(host, f"dig {at}+time=2 +tries=1 {_NAME}", timeout=10)
    if "no servers could be reached" in out:
        return []
    if "status: " not in out:
        return None
    return re.findall(rf"^{re.escape(_NAME)}\.\s+\d+\s+IN\s+A\s+(\S+)", out, re.M)


def _discover(runtime: LabRuntime, host: str) -> dict[str, Any] | None:
    """Send one DHCPDISCOVER whose lease is never applied to the interface."""
    out = runtime.exec(host, _DISCOVER, timeout=20)
    offer = re.search(r"DHCPOFFER of (\S+) from (\S+)", out)
    if "DHCPDISCOVER on" not in out or (
        offer is None and "No DHCPOFFERS received" not in out
    ):
        return None
    return {
        "offer": offer.group(1) if offer else None,
        "offer_from": offer.group(2) if offer else None,
    }


def _lease_complete(state: dict[str, Any] | None) -> bool:
    return bool(state and state["address"] and state["gateway"] and state["dns"])


def _healthy(failure: Any, params: Any, *, discover: bool) -> tuple[bool, dict]:
    runtime = failure.runtime
    client = _client(failure, params)
    evidence: dict[str, Any] = {"client": client}
    state = _client_state(runtime, client)
    # A lease renewal briefly removes the route and rewrites resolv.conf.
    for _ in range(_RENEWAL_REREADS):
        if _lease_complete(state):
            break
        evidence.setdefault("first_state", state)
        time.sleep(_RENEWAL_REREAD_SEC)
        state = _client_state(runtime, client)
    evidence["state"] = state
    if state is None or not _lease_complete(state):
        return False, {**evidence, "error": "client_lease_unreadable"}
    evidence["gateway_replies"] = _ping(runtime, client, state["gateway"])
    evidence["dns_server_replies"] = _ping(runtime, client, state["dns"][0])
    evidence["resolved"] = _resolve(runtime, client)
    # One lost query must not become the reference answer for every later
    # check. Only the baseline retries; the injected symptom is read once.
    for _ in range(_RENEWAL_REREADS):
        if evidence["resolved"] != []:
            break
        evidence.setdefault("first_resolved", [])
        time.sleep(_RENEWAL_REREAD_SEC)
        evidence["resolved"] = _resolve(runtime, client)
    ok = bool(
        evidence["gateway_replies"]
        and evidence["dns_server_replies"]
        and evidence["resolved"]
    )
    if discover:
        observed = _discover(runtime, client)
        # Retry a completed but unanswered baseline exchange once. Never
        # infer an offer from an existing lease or retry the injected symptom.
        if observed is not None and not observed["offer"]:
            evidence["first_discover"] = observed
            observed = _discover(runtime, client)
        evidence["discover"] = observed
        ok = ok and bool(observed and observed["offer"])
    audit_state(failure)["dhcp_baseline"] = evidence
    return ok, evidence


def dhcp_client_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    return _healthy(failure, params, discover=False)


def dhcp_offer_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    return _healthy(failure, params, discover=True)


def _result(
    failure: Any, verified: bool, details: dict[str, Any]
) -> tuple[bool, dict[str, Any]]:
    return verified, build_verify_result(failure, verified, details)


def _observe(failure: Any, params: Any) -> tuple[dict | None, dict]:
    base = audit_state(failure).get("dhcp_baseline") or {}
    if not base.get("state"):
        return None, {"error": "no_baseline_lease"}
    client = _client(failure, params)
    state = _client_state(failure.runtime, client)
    # Campus leases last 30 s, so dhclient renews every ~15 s and briefly
    # removes the route while it reapplies the lease. Re-read before trusting
    # a missing route; a client that really lost its lease stays without one.
    for _ in range(_RENEWAL_REREADS):
        if state is None or state["gateway"] is not None:
            break
        time.sleep(_RENEWAL_REREAD_SEC)
        state = _client_state(failure.runtime, client)
    if state is None:
        return None, {"error": "client_lease_unreadable", "client": client}
    return base, {"client": client, "baseline_state": base["state"], "state": state}


_GATEWAY_REBIND_RETRIES = 3


def _unleased(state: dict[str, Any] | None) -> bool:
    return state is not None and (state["address"] is None or state["gateway"] is None)


def dhcp_spoofed_gateway(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The client routes via the leased gateway and loses off-subnet hosts."""
    for attempt in range(_GATEWAY_REBIND_RETRIES + 1):
        base, details = _observe(failure, params)
        if base is None:
            return False, details
        if _unleased(details["state"]) and attempt < _GATEWAY_REBIND_RETRIES:
            time.sleep(_RENEWAL_REREAD_SEC)
            continue
        runtime, client = failure.runtime, details["client"]
        # Probe the on-link gateway before the blackholed remote address so a
        # 3 to 4 s remote timeout does not push the control check into lease expiry.
        control = _ping(runtime, client, base["state"]["gateway"])
        if control == 0 and attempt < _GATEWAY_REBIND_RETRIES:
            if _unleased(_client_state(runtime, client)):
                time.sleep(_RENEWAL_REREAD_SEC)
                continue
        remote = _ping(runtime, client, base["state"]["dns"][0])
        if remote is None or control is None:
            return False, {**details, "error": "ping_unparsed"}
        gateway = details["state"]["gateway"]
        changed = gateway is not None and gateway != base["state"]["gateway"]
        control_ok = control > 0
        return _result(
            failure,
            changed and remote == 0 and control_ok,
            {
                **details,
                "attempt": attempt + 1,
                "gateway_changed": changed,
                "remote_replies": remote,
                "baseline_gateway_replies": control,
                "control_ok": control_ok,
            },
        )
    raise AssertionError("unreachable")


def dhcp_spoofed_dns(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The client queries the leased resolver and names stop resolving."""
    base, details = _observe(failure, params)
    if base is None:
        return False, details
    runtime, client = failure.runtime, details["client"]
    resolved = _resolve(runtime, client)
    control = _resolve(runtime, client, base["state"]["dns"][0])
    if resolved is None or control is None:
        return False, {**details, "error": "dig_unparsed"}
    changed = details["state"]["dns"] != base["state"]["dns"]
    control_ok = bool(base["resolved"]) and control == base["resolved"]
    return _result(
        failure,
        changed and not resolved and control_ok,
        {
            **details,
            "resolver_changed": changed,
            "resolved": resolved,
            "baseline_resolver_answers": control,
            "control_ok": control_ok,
        },
    )


def dhcp_spoofed_subnet(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The leased prefix no longer covers the gateway, so it is unreachable."""
    for attempt in range(_GATEWAY_REBIND_RETRIES + 1):
        base, details = _observe(failure, params)
        if base is None:
            return False, details
        address = details["state"]["address"]
        if address is None and attempt < _GATEWAY_REBIND_RETRIES:
            time.sleep(_RENEWAL_REREAD_SEC)
            continue
        gateway = _ping(failure.runtime, details["client"], base["state"]["gateway"])
        if gateway is None:
            return False, {**details, "error": "ping_unparsed"}
        changed = address is not None and address != base["state"]["address"]
        return _result(
            failure,
            changed and gateway == 0,
            {**details, "address_changed": changed, "gateway_replies": gateway},
        )
    raise AssertionError("unreachable")


def _no_offer(failure: Any, params: Any, details: dict) -> tuple[bool, dict]:
    baseline = audit_state(failure).get("dhcp_baseline") or {}
    relay_ip = (baseline.get("discover") or {}).get("offer_from")
    if not relay_ip:
        return False, {**details, "error": "no_baseline_offer"}
    discover = _discover(failure.runtime, details["client"])
    relay = _ping(failure.runtime, params.host_name, relay_ip)
    if discover is None or relay is None:
        return False, {**details, "error": "discover_or_ping_unparsed"}
    control_ok = relay > 0
    return discover["offer"] is None and control_ok, {
        **details,
        "discover": discover,
        "server_to_relay_replies": relay,
        "control_ok": control_ok,
    }


def dhcp_unleased(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The client segment gets no offer, holds no address and loses its gateway."""
    base, details = _observe(failure, params)
    if base is None:
        return False, details
    no_offer, details = _no_offer(failure, params, details)
    if "error" in details:
        return False, details
    gateway = _ping(failure.runtime, details["client"], base["state"]["gateway"])
    if gateway is None:
        return False, {**details, "error": "ping_unparsed"}
    unleased = details["state"]["address"] is None
    return _result(
        failure,
        no_offer and unleased and gateway == 0,
        {**details, "unleased": unleased, "gateway_replies": gateway},
    )
