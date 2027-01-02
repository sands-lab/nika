"""Shared IPv4 boot-vs-running oracle, mutation, recovery, and prefix helpers."""

from __future__ import annotations

import ipaddress
import re
import shlex
from urllib.parse import urlsplit

from nika.failures.addressing_neighbor_naming.dns import _parse_web_url
from nika.failures.base import build_verify_result
from nika.failures.rca.inventory import iter_link_termination_points
from nika.failures.support.dhcp import (
    DHCP_LEASE_CMD,
    dhcp_client_step,
    first_nameserver,
    host_ipv4,
    lease_option,
)
from nika.failures.support.dns import dns_host_for_domain
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    all_of,
    compare,
    contains,
    lacks,
    router_cli,
    shell,
    vtysh,
)
from nika.failures.support.recovery import FileSnapshot, route_lines
from nika.platforms.fault_ops import native_router_profile

# Kathara runs each node's startup script under ``set -x`` into this log, so
# it records the addresses and routes the node was provisioned with.
BOOT_LOG = "/var/log/startup.log"
_BOOT_MARK = "--- boot config"


def running_vs_boot_cmd(intf: str = "eth0") -> str:
    """Print the live IPv4 address and default route, then the boot config and lease."""
    return (
        f"ip -br link show dev {intf}; "
        f"ip -4 -o addr show dev {intf} scope global; ip -4 route show default; "
        f"echo '{_BOOT_MARK}'; "
        f"grep -E '^\\++ *ip .*(addr|address|route) (add|replace) ' {BOOT_LOG} "
        f"2>/dev/null | head -20; {DHCP_LEASE_CMD}"
    )


def _split(output: str) -> tuple[str, str]:
    live, _, boot = output.partition(_BOOT_MARK)
    return live, boot


def live_ipv4(output: str) -> ipaddress.IPv4Interface | None:
    return host_ipv4(_split(output)[0])


def boot_ipv4(output: str, intf: str = "eth0") -> ipaddress.IPv4Interface | None:
    """Address from the boot config, or from the DHCP lease when boot sets none."""
    boot = _split(output)[1]
    m = re.search(
        rf"ip (?:-4 )?addr(?:ess)? (?:add|replace) (\d+\.\d+\.\d+\.\d+/\d+)"
        rf"(?: \S+ \S+)* dev {re.escape(intf)}\b",
        boot,
    )
    if m:
        return ipaddress.IPv4Interface(m.group(1))
    leased = re.search(r"fixed-address ([\d.]+);", boot)
    mask = lease_option(boot, "subnet-mask")
    return ipaddress.IPv4Interface(f"{leased[1]}/{mask}") if leased and mask else None


def boot_gateway(output: str) -> str | None:
    m = re.search(
        r"ip (?:-4 )?route (?:add|replace) (?:default|0\.0\.0\.0/0) via (\S+)",
        _split(output)[1],
    )
    return m.group(1) if m else None


def running_vs_boot(
    node: str, purpose: str, expect: Check, *, intf: str = "eth0", **kw
) -> OracleStep:
    return shell(node, running_vs_boot_cmd(intf), purpose, expect, evidence=True, **kw)


def segment_peer(net_env, host: str, intf: str = "eth0") -> tuple[str, str] | None:
    """A non-host node (the gateway) on the same link as *host*:*intf*."""
    needle = f"{host}:{intf}"
    hosts = set(getattr(net_env, "hosts", None) or [])
    for _key, tps in iter_link_termination_points(net_env):
        endpoints = [str(ep) for ep in tps]
        if needle not in endpoints:
            continue
        peers = [ep.split(":", 1) for ep in endpoints if ep != needle]
        peers.sort(key=lambda p: p[0] in hosts)
        return (peers[0][0], peers[0][1]) if peers else None
    return None


def _read_host_ipv4(
    runtime,
    host_name: str,
    intf_name: str = "eth0",
    *,
    fallback_any_intf: bool = False,
) -> str | None:
    """Return the global IPv4 CIDR on ``host_name:intf_name``.

    Reads ``ip -4 -o addr show`` for the exact interface so verification never
    silently falls back to another interface; ``fallback_any_intf=True`` also
    consults ``runtime.get_host_ip`` when reading an initial address to mutate.
    """
    line = runtime.exec(
        host_name,
        f"ip -4 -o addr show dev {intf_name} scope global 2>/dev/null | head -1",
    ).strip()
    match = re.search(r"inet\s+(\S+)", line)
    if match:
        return match.group(1)
    if fallback_any_intf:
        return runtime.get_host_ip(host_name, intf_name, with_prefix=True)
    return None


def _inject_ip_change(
    runtime,
    *,
    host_name: str,
    old_ip: str | None,
    new_ip: str | None,
    intf_name: str,
    new_gateway: str | None = None,
) -> None:
    if not old_ip or not new_ip:
        raise ValueError(f"Missing IPv4 address for {host_name}:{intf_name}")
    # Deleting the last IPv4 address also flushes the interface's static routes
    # and permanent neighbours (the on-link gateway of a /32 host). Re-apply
    # them, as a config-managed host would, so only the address changes.
    routes = runtime.exec(host_name, f"ip -4 route show dev {intf_name}")
    neighs = runtime.exec(host_name, f"ip -4 neigh show dev {intf_name} nud permanent")
    runtime.exec(host_name, f"ip addr del {old_ip} dev {intf_name}")
    runtime.exec(host_name, f"ip addr add {new_ip} dev {intf_name}")
    for line in neighs.splitlines():
        match = re.match(r"(\S+) lladdr (\S+)", line.strip())
        if match:
            runtime.exec(
                host_name,
                f"ip neigh replace {match[1]} lladdr {match[2]} "
                f"dev {intf_name} nud permanent",
            )
    old_addr, new_addr = old_ip.split("/")[0], new_ip.split("/")[0]
    # On-link routes first, so the gateways of the ``via`` routes resolve.
    for route in sorted(route_lines(routes), key=lambda r: " via " in r):
        if "proto kernel" in route:
            continue
        words = route.split()
        words = [
            new_addr if w == old_addr and i and words[i - 1] == "src" else w
            for i, w in enumerate(words)
        ]
        if "dev" not in words:
            words += ["dev", intf_name]
        runtime.exec(host_name, f"ip route replace {' '.join(words)}")
    if new_gateway:
        onlink = " onlink" if new_ip.endswith("/32") else ""
        runtime.exec(
            host_name,
            f"ip route replace default via {new_gateway} dev {intf_name}{onlink}",
        )


_RENEWAL_HOOKS = "/etc/dhcp/dhclient-enter-hooks.d"


def _keep_on_renewal(failure, host: str, **values: str) -> None:
    """Make later DHCP lease renewals on ``host`` apply ``values`` to eth0.

    ``dhclient`` writes the leased address, mask and gateway again at every
    renewal, which would remove the fault. Does nothing without ``dhclient``.
    Call it before changing the live state; :func:`_recover_ipv4` undoes it.
    """
    ready = failure.runtime.exec(host, f"test -d {_RENEWAL_HOOKS} && echo ready")
    if ready.strip() != "ready":
        return
    hook = f"{_RENEWAL_HOOKS}/address"
    snapshot = FileSnapshot.capture(failure.runtime, host, hook)
    failure._renewal_snapshot = snapshot
    lines = "".join(f'    new_{name}="{value}"\n' for name, value in values.items())
    failure.runtime.write_file(
        host,
        hook,
        (snapshot.content or "")
        + '\nif [ "$interface" = eth0 ]; then\n'
        + '  case "$reason" in BOUND|RENEW|REBIND|REBOOT|TIMEOUT)\n'
        + f"{lines}    ;; esac\nfi\n",
    )


def _renewal_address(address: str) -> dict[str, str]:
    """DHCP values that give a host the CIDR ``address``."""
    interface = ipaddress.IPv4Interface(address)
    return {
        "ip_address": str(interface.ip),
        "subnet_mask": str(interface.network.netmask),
        "broadcast_address": str(interface.network.broadcast_address),
    }


def _recover_ipv4(failure, host: str) -> dict:
    snapshot = getattr(failure, "_ipv4_snapshot", None)
    if snapshot is None:
        return build_verify_result(
            failure, False, {"error": "Pre-injection IPv4 state is unavailable."}
        )
    renewal = getattr(failure, "_renewal_snapshot", None)
    if renewal is not None:
        renewal.restore(failure.runtime, host)
    snapshot.restore(
        failure.runtime,
        host,
        injected_ip=getattr(failure, "_recovery_injected_ip", None),
        injected_gateway=getattr(failure, "_recovery_injected_gateway", None),
    )
    return build_verify_result(failure, True, {"host": host})


def widened_prefix_neighbors(
    net_env, host: str, prefix_length: int
) -> list[str] | None:
    """Nodes outside ``host``'s subnet whose startup address lies in its widened prefix.

    Returns ``None`` when the host's address is not known offline.
    """
    lab = getattr(net_env, "lab", None)
    machines = getattr(lab, "machines", None)
    if lab is None or not machines:
        return None
    sources = dict(getattr(net_env, "native_sources", {}) or {})
    addresses: dict[str, list] = {}
    for name in machines:
        path = f"{name}.startup"
        if name in sources:
            text = sources[name][1]
        elif lab.fs.exists(path):
            text = lab.fs.readtext(path)
        else:
            text = ""
        addresses[name] = [
            ipaddress.ip_interface(value)
            for value in re.findall(r"ip (?:addr|address) add (\S+/\d+)", text)
        ]
    if not addresses.get(host):
        return None
    real = addresses[host][0]
    wide = ipaddress.ip_interface(f"{real.ip}/{prefix_length}").network
    return sorted(
        name
        for name, values in addresses.items()
        if name != host
        and not any(value.ip in real.network for value in values)
        and any(value.ip in wide for value in values)
    )


def netmask_oracle_playbook(net_env, host: str, prefix: int) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for an incorrect host netmask."""

    def wrong_prefix(o: str) -> bool:
        live, boot = live_ipv4(o), boot_ipv4(o)
        return (
            live is not None
            and boot is not None
            and live.ip == boot.ip
            and live.network.prefixlen == prefix != boot.network.prefixlen
            and lease_option(o, "subnet-mask") is None
        )

    steps = [
        shell(
            host,
            running_vs_boot_cmd(),
            f"Compare the running prefix of {host}:eth0 with its boot config.",
            Check(
                f"eth0 runs /{prefix} instead of its provisioned prefix, "
                "not from a DHCP lease",
                wrong_prefix,
            ),
            evidence=True,
            save_as="host_prefix",
        )
    ]
    peer = segment_peer(net_env, host)
    if peer and native_router_profile(net_env, peer[0]) == "sonic":
        # A bridged access port gets its gateway address from the VLAN interface.
        def provisioned_subnet(output, saved):
            boot = boot_ipv4(saved.get("host_prefix", ""))
            if boot is None:
                return False
            return bool(
                re.search(
                    rf"^C[>*]*\s+{re.escape(str(boot.network))}\s+is directly connected,",
                    output,
                    re.MULTILINE,
                )
            )

        steps.append(
            router_cli(
                net_env,
                peer[0],
                f"Read the connected routes on {peer[0]}.",
                compare(
                    f"{host}'s provisioned subnet is directly connected",
                    provisioned_subnet,
                ),
                frr=vtysh("show ip route connected"),
                evidence=True,
            )
        )
    elif peer is not None:
        node, intf = peer
        steps.append(
            shell(
                node,
                f"ip -4 -o addr show dev {shlex.quote(intf)} scope global",
                f"Read the prefix that {node}:{intf} uses on the same segment.",
                all_of(
                    contains(r"inet \d+\.\d+\.\d+\.\d+/\d+", "it has an address"),
                    lacks(rf"inet \S+/{prefix}\b", f"its prefix is not /{prefix}"),
                ),
                evidence=True,
            )
        )
    return OraclePlaybook(
        finding=(
            f"{host}:eth0 is configured with a /{prefix} netmask, so it treats "
            "off-subnet destinations as on-link and never routes them."
        ),
        steps=steps,
    )


def _dns_query_target(net_env) -> tuple[str, str]:
    records = getattr(net_env, "dns_records", None) or {}
    for record in sorted(records):
        if "." in record:
            site, domain = record.split(".", 1)
            return site, domain
    for url in getattr(net_env, "web_urls", None) or []:
        hostname = urlsplit(url if "://" in url else f"//{url}").hostname or ""
        if not hostname:
            continue
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            return _parse_web_url(url)
    return "web0", "local"


def dns_oracle_playbook(net_env, host: str) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for an incorrect host DNS resolver."""
    site, domain = _dns_query_target(net_env)
    name = f"{site}.{domain}"
    dns = dns_host_for_domain(net_env, domain)

    def local_resolver(o: str) -> bool:
        ns = first_nameserver(o)
        return bool(ns) and ns != lease_option(o, "domain-name-servers")

    def lookup(out):
        ns = first_nameserver(out.get("cfg", "")) or "0.0.0.0"
        return {
            "host_name": host,
            "command": f"dig +time=2 +tries=1 @{ns} {name} 2>&1 | head -12",
            "timeout": 15,
        }

    steps = [
        dhcp_client_step(
            host,
            "grep -E '^(nameserver|search)' /etc/resolv.conf",
            f"Compare the resolver configured on {host} with any DHCP lease.",
            Check(
                "the resolver is set locally, not learned from DHCP",
                local_resolver,
            ),
            evidence=True,
            save_as="cfg",
        ),
        OracleStep(
            f"Query the configured resolver for {name}.",
            "exec_shell",
            lookup,
            contains(
                r"timed out|no servers could be reached|connection refused",
                "the configured resolver does not answer",
            ),
            evidence=True,
        ),
    ]
    if dns:
        steps.append(
            shell(
                dns,
                f"dig +time=2 +tries=1 @127.0.0.1 {name} 2>&1 "
                "| grep -E 'status:|IN\\s+A'",
                f"Check that the lab DNS server {dns} answers for {name}.",
                contains(r"status: NOERROR", "the real DNS server answers"),
                evidence=True,
            )
        )
    return OraclePlaybook(
        finding=(
            f"{host} is configured locally with a resolver address that runs "
            "no DNS service, so its name lookups fail while DNS itself works."
        ),
        steps=steps,
    )
