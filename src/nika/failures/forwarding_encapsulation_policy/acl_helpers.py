"""Shared base classes and oracle/filter checks for ACL blocking faults."""

from __future__ import annotations

import re

from nika.failures.base import Failure, build_verify_result
from nika.failures.support.nft_recovery import NftDropRecovery
from nika.failures.support.oracle import (
    FILTER_DUMP,
    Check,
    OracleStep,
    contains,
    http_probe,
    shell,
)
from nika.net_env.net_env_pool import get_probe_path
from nika.net_env.utils.routeros.parse import routeros_filter_rules


class _NftAcl(Failure):
    """Use the same ordered drop rules for injection and readback."""

    _family = "inet"
    _rules: tuple[str, ...]
    _acl_host: str | None = None
    _nft_recovery: NftDropRecovery | None = None

    def inject_fault(self, params) -> None:
        self._acl_host = params.host_name
        self._nft_recovery = None
        self._install(params.host_name)

    def _install(self, host: str) -> None:
        self._install_nft(host)

    def _install_nft(self, host: str) -> None:
        self._nft_recovery = NftDropRecovery()
        for rule in self._rules:
            self._nft_recovery.add(self.runtime, host, rule, family=self._family)

    def verify_fault(self, params) -> dict:
        return self._verify_nft(params.host_name)

    def _verify_nft(self, host: str) -> dict:
        present = {
            rule: self.runtime.nft_drop_rule_present(host, rule, family=self._family)
            for rule in self._rules
        }
        return build_verify_result(
            self,
            all(present.values()),
            {"host": host, "family": self._family, "rules_present": present},
        )

    def recover_fault(self, params) -> dict:
        host = params.host_name
        ok = self._acl_host == host and self._restore(host)
        return build_verify_result(self, ok, {"host": host})

    def _restore(self, host: str) -> bool:
        return self._nft_recovery is not None and self._nft_recovery.restore(
            self.runtime
        )


# Default IPv4 gateway of the node the command runs on.
_GW = "gw=$(ip -4 route show default | awk '{print $3; exit}')"


def _nft_drops(node: str, expect: Check, purpose: str, *, sonic=False) -> OracleStep:
    """Evidence: the node's packet filter rules (nftables and iptables)."""
    return shell(
        node, "iptables -S" if sonic else FILTER_DUMP, purpose, expect, evidence=True
    )


def _nft_table_rule(family: str, rule: str, description: str) -> Check:
    """A rule matching *rule* sits in an nftables table of *family*."""
    rule_rx = re.compile(rule)

    def predicate(output: str) -> bool:
        current = None
        for line in output.splitlines():
            table = re.search(r"\btable (\S+) \S+", line)
            if table:
                current = table.group(1)
            elif current == family and rule_rx.search(line):
                return True
        return False

    return Check(f"{description} (nftables {family} table)", predicate)


def _gateway_probe(node: str, purpose: str, expect: Check, *, evidence: bool):
    """Ping the node's default gateway, then show its neighbor entry."""
    return shell(
        node,
        f"{_GW}; echo gateway=$gw; ping -c 2 -W 1 $gw 2>&1 | tail -2; "
        "ip neigh show $gw",
        purpose,
        expect,
        evidence=evidence,
        timeout=20,
    )


def _probe_path(failure: Failure):
    topo_size = getattr(failure.net_env, "topo_size", None) or "s"
    return get_probe_path(
        failure.scenario_name or "", topo_size=topo_size, net_env=failure.net_env
    )


def _tcp_still_works(failure: Failure, host: str) -> OracleStep:
    """Evidence: non-ICMP traffic from *host* still crosses the network.

    Uses the scenario's HTTP service when it has one, else a TCP connection to
    the default gateway, where a refusal (RST) also proves reachability.
    """
    path = _probe_path(failure)
    if path is not None and path.http_url:
        return http_probe(
            host,
            path.http_url,
            f"Fetch the service URL from {host} over TCP.",
            contains(r"http_code:[1-5]\d\d", "HTTP over TCP still gets responses"),
            evidence=True,
            times=2,
        )
    return shell(
        host,
        f'{_GW}; timeout 3 bash -c "exec 3<>/dev/tcp/$gw/179" 2>&1 '
        "&& echo TCP_CONNECTED || echo TCP_RC=$?",
        f"Open a TCP connection from {host} to its gateway.",
        contains(
            r"TCP_CONNECTED|Connection refused",
            "the gateway answers TCP (connect or RST)",
        ),
        evidence=True,
    )


_FRR_PEER_RE = re.compile(
    r"^\S+\s+4\s+\d+\s+\d+\s+\d+\s+\d+\s+\d+\s+\d+\s+\S+\s+(\S+)", re.MULTILINE
)


def _frr_bgp_all_down(output: str) -> bool:
    """``show bgp summary`` lists peers and none is Established."""
    states = _FRR_PEER_RE.findall(output)
    return bool(states) and not any(state.isdigit() for state in states)


def _srl_bgp_all_down(output: str) -> bool:
    """SR Linux ``show ... bgp neighbor`` lists peers and none is established."""
    states = []
    for line in output.splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) > 6 and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", cells[2]):
            states.append(cells[6].lower())
    return bool(states) and "established" not in states


def _srl_cpm_drop_179(output: str) -> bool:
    return _srl_cpm_drop(output, r"match transport \S+ value 179")


def _srl_cpm_drop(output: str, match: str) -> bool:
    """An SR Linux CPM IPv4 filter entry drops the matching protocol."""
    entries: dict[str, set[str]] = {}
    for seq, rest in re.findall(
        r"acl-filter cpm type ipv4 entry (\d+) (.+)$", output, re.MULTILINE
    ):
        entries.setdefault(seq, set()).add(rest.strip())
    return any(
        any(re.fullmatch(match, rule) for rule in rules) and "action drop" in rules
        for rules in entries.values()
    )


def _xr_ospf_drop_applied(output: str) -> bool:
    """The running ACL drops OSPF on every configured OSPF data interface."""
    ospf_interfaces = set(
        re.findall(r"^  interface (GigabitEthernet\S+)$", output, re.M)
    )
    filters = {
        interface: re.search(r"^ ipv4 access-group (\S+) ingress$", body, re.M)
        for interface, body in re.findall(
            r"^interface (\S+)\n(.*?)(?=^!|\Z)", output, re.M | re.S
        )
    }
    acls = dict(
        re.findall(r"^ipv4 access-list (\S+)\n(.*?)(?=^!|\Z)", output, re.M | re.S)
    )

    def drops_ospf(acl: str) -> bool:
        entries = sorted(
            (int(seq), rule)
            for seq, rule in re.findall(r"^ (\d+) (.+)$", acl, re.M)
            if not rule.startswith("remark ")
        )
        return bool(entries) and entries[0][1] in {
            "deny ospf any any",
            "deny 89 any any",
        }

    return bool(ospf_interfaces) and all(
        (applied := filters.get(interface)) is not None
        and drops_ospf(acls.get(applied[1], ""))
        for interface in ospf_interfaces
    )


def _xr_ospf_no_adjacencies(output: str) -> bool:
    counts = re.findall(r"Adjacent neighbor count is (\d+)", output, re.I)
    return bool(counts) and all(int(count) == 0 for count in counts)


def _routeros_ospf_drop_applied(output: str) -> bool:
    chains = {
        rule.get("chain")
        for rule in routeros_filter_rules(output)
        if rule.get("protocol") in {"ospf", "89"} and rule.get("action") == "drop"
    }
    return {"input", "output"} <= chains
