"""Shared L4 learner status checks and NAT oracle playbook builders for gateway faults."""

from __future__ import annotations

import json
import re

from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    contains,
    router_cli,
    shell,
)
from nika.failures.support.router_ops import native_router_profile
from nika.net_env.utils.routeros.common import routeros_port
from nika.net_env.utils.routeros.parse import (
    routeros_connection_address_match,
    routeros_terse_rows,
)

# Gateway L4 agent files, as an operator finds them on the gateway.
_LB_STATUS = "/var/lib/lb-agent/status.json"
_LB_CONFIG = "/etc/lb-agent/config.json"
_LB_LOG = "/tmp/lb-agent.log"


def _json_field(output: str, key: str) -> float | None:
    """Numeric *key* of the first JSON object in *output*."""
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line).get(key)
        except (ValueError, AttributeError):
            continue
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _json_check(description: str, predicate) -> Check:
    """Check over the learner status JSON fields."""

    def check(output: str) -> bool:
        fields = {
            key: _json_field(output, key)
            for key in (
                "learning_delay_ms",
                "max_connections",
                "learned",
                "pending",
                "insert_failures",
                "last_learn_ms",
            )
        }
        try:
            return bool(predicate(fields))
        except TypeError:
            return False

    return Check(description, check)


def _peer_gateway(net_env, gateway: str) -> str | None:
    model = getattr(net_env, "model", None)
    gateways = list(getattr(model, "gateways", None) or [])
    return next((name for name in gateways if name != gateway), None)


def _public_service_node(net_env) -> str | None:
    """Node hosting the public web service the NAT-ed sessions reach."""
    server = net_env.nat_probe_server()
    return server[0] if server else None


def _lb_agent_steps(
    gateway: str, peer: str | None, *, status_check: Check, config_check: Check
) -> list[OracleStep]:
    steps = [
        shell(
            gateway,
            f"cat {_LB_STATUS}; echo",
            f"Read the L4 connection learner's live status on {gateway}.",
            status_check,
            evidence=True,
            # A client opens its next connection within 30 s; learning it can
            # take another 8 s.
            attempts=9,
            interval_sec=5,
        ),
    ]
    if peer:
        steps.append(
            shell(
                peer,
                f"cat {_LB_STATUS}; echo",
                f"Compare with the learner on {peer}, a healthy gateway.",
            )
        )
    steps.append(
        shell(
            gateway,
            f"cat {_LB_CONFIG}",
            f"Read the learner configuration on {gateway}.",
            config_check,
            evidence=True,
        )
    )
    return steps


def snat_port_pool_oracle_playbook(net_env, params) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for SNAT port-pool exhaustion."""
    edge, public = params.host_name, params.public_ip
    first, last = params.port_start, params.port_end
    size = last - first + 1
    on_routeros = native_router_profile(net_env, edge) == "routeros"
    ports_in_use = (
        f"conntrack -L -p tcp --reply-dst {public} 2>/dev/null "
        f"| grep -oE 'dst={re.escape(public)} sport=[0-9]+ dport=[0-9]+' "
        f"| sed 's/.*dport=//' | awk '$1>={first} && $1<={last}' | sort -u "
        "| wc -l | sed 's/^/ports_in_use /'"
    )

    def pool_full(output: str) -> bool:
        if not on_routeros:
            match = re.search(r"^ports_in_use (\d+)$", output, re.M)
            return bool(match) and int(match.group(1)) >= 0.9 * size
        ports = {
            int(match[1])
            for row in routeros_terse_rows(output)
            if (
                match := re.fullmatch(
                    rf"{re.escape(public)}:(\d+)",
                    ":".join(
                        filter(
                            None,
                            (
                                row.get("reply-dst-address"),
                                row.get("reply-dst-port"),
                            ),
                        )
                    ),
                )
            )
            and first <= int(match[1]) <= last
        }
        return len(ports) >= 0.9 * size

    rule = (
        Check(
            f"{params.source_prefix} translates to the configured port pool",
            lambda output: any(
                row.get("src-address") == params.source_prefix
                and row.get("action") == "src-nat"
                and row.get("to-addresses") == public
                and row.get("to-ports") == f"{first}-{last}"
                for row in routeros_terse_rows(output)
            ),
        )
        if on_routeros
        else contains(
            rf"ip saddr {re.escape(params.source_prefix)} .*snat to "
            rf"{re.escape(public)}:{first}-{last}\b",
            f"{params.source_prefix} is translated to {public}:{first}-{last}",
        )
    )

    return OraclePlaybook(
        finding=(
            f"A source NAT rule on {edge} translates {params.source_prefix} to "
            f"{public} with only ports {first}-{last}, and the site's concurrent "
            "sessions hold every port, so new outbound connections cannot be "
            "translated."
        ),
        steps=[
            router_cli(
                net_env,
                edge,
                f"Read the source NAT rules on {edge}.",
                rule,
                frr="nft -a list chain ip nat POSTROUTING 2>&1 | head -40",
                routeros_command="/ip/firewall/nat/print terse where chain=srcnat",
                evidence=True,
            ),
            router_cli(
                net_env,
                edge,
                f"Count the translated source ports in use on {public}.",
                Check(f"at least 90% of the {size} pool ports are mapped", pool_full),
                frr=f"echo pool_size {size}; {ports_in_use}; "
                "conntrack -C 2>/dev/null | sed 's/^/conntrack_entries /'",
                routeros_command=(
                    "/ip/firewall/connection/print terse where protocol=tcp and "
                    f"({routeros_connection_address_match('reply-dst-address', public)})"
                ),
                evidence=True,
                # Guests open connections in bursts up to 15 s apart.
                attempts=6,
                interval_sec=10,
            ),
        ],
    )


def nat_mapping_removed_oracle_playbook(net_env, params) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for removing a NAT mapping without drain."""
    edge, wan = params.host_name, params.wan_interface
    old, new = params.nat_ip_a, params.nat_ip_b
    prefix = params.source_prefix
    server = _public_service_node(net_env)
    on_routeros = native_router_profile(net_env, edge) == "routeros"
    wan_port = routeros_port(net_env, edge, wan) if on_routeros else wan
    rule = (
        Check(
            f"{prefix} now translates to {new}",
            lambda output: any(
                row.get("src-address") == prefix
                and row.get("action") == "src-nat"
                and row.get("to-addresses") == new
                for row in routeros_terse_rows(output)
            ),
        )
        if on_routeros
        else contains(
            rf"ip saddr {re.escape(prefix)} .*snat to {re.escape(new)}\b",
            f"{prefix} now translates to {new}",
        )
    )
    return OraclePlaybook(
        finding=(
            f"{edge} renumbered {prefix}'s source NAT from {old} to {new} and "
            f"removed {old} from {wan} without draining, so the sessions "
            f"translated to {old} lost their mappings."
        ),
        steps=[
            router_cli(
                net_env,
                edge,
                f"Read the WAN addresses on {edge}:{wan}.",
                Check(
                    f"{new} is configured and {old} is gone",
                    lambda o: (
                        bool(re.search(rf"\b{re.escape(new)}/", o))
                        and not re.search(rf"\b{re.escape(old)}/", o)
                    ),
                ),
                frr=f"ip -4 -br addr show dev {wan}",
                routeros_command=f"/ip/address/print terse where interface={wan_port}",
                evidence=True,
            ),
            router_cli(
                net_env,
                edge,
                f"Read the source NAT rules on {edge}.",
                rule,
                frr="nft -a list chain ip nat POSTROUTING 2>&1 | head -40",
                routeros_command="/ip/firewall/nat/print terse where chain=srcnat",
                evidence=True,
            ),
            *[
                router_cli(
                    net_env,
                    edge,
                    f"Count TCP mappings translated to {address}.",
                    contains(
                        rf"^(?:conntrack \S+ \(conntrack-tools\): )?{count}(?: flow entries have been shown\.)?$",
                        description,
                    ),
                    # conntrack reports its count on stderr, so a missing tool
                    # or a rejected filter cannot read as "0 mappings".
                    frr=f"conntrack -L -p tcp -s {prefix} --reply-dst {address} "
                    "2>&1 >/dev/null",
                    routeros_command=(
                        "/ip/firewall/connection/print count-only where protocol=tcp and "
                        f"({routeros_connection_address_match('reply-dst-address', address)})"
                    ),
                    evidence=True,
                    # The next burst of guest connections creates the new mappings.
                    attempts=6,
                    interval_sec=5,
                )
                for address, count, description in (
                    (old, "0", f"no mapping remains on {old}"),
                    (new, r"[1-9]\d*", f"TCP mappings use {new}"),
                )
            ],
            *(
                [
                    shell(
                        server,
                        "echo sessions_from_old $(ss -Htn state established "
                        f"'( dst {old} )' | wc -l); ss -Htn state established "
                        "| awk '{print $4}' | sed 's/:[0-9]*$//' | sort | uniq -c",
                        f"On the public service {server}, count sessions still "
                        f"open toward {old}.",
                        Check(
                            f"the server still holds sessions from {old}, which "
                            "were cut rather than drained",
                            lambda o: (
                                bool(
                                    m := re.search(
                                        r"^sessions_from_old (\d+)$", o, re.M
                                    )
                                )
                                and int(m.group(1)) > 0
                            ),
                        ),
                        evidence=True,
                    )
                ]
                if server
                else []
            ),
        ],
    )
