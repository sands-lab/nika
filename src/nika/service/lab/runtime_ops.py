"""Capability-aware semantic operations composed onto :class:`LabRuntime`.

This adapter delegates to ``service.lab`` APIs so failures and callers can keep
calling ``runtime.<op>()`` without creating a ``runtime -> service`` inheritance
cycle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from docker.models.containers import Container

    from nika.service.containerlab.srl_api import SRLAPIMixin
    from nika.service.lab.adapters import LabRuntimeLabAPI


class _RuntimeHost(Protocol):
    @property
    def lab_api(self) -> LabRuntimeLabAPI: ...
    def require_capabilities(self, *capabilities: str) -> None: ...
    def list_nodes(self) -> list[str]: ...
    def get_container(self, node: str) -> Container: ...


class RuntimeSemanticOps:
    """Composed facade delegating semantic operations to ``service.lab`` APIs."""

    def __init__(self, runtime: _RuntimeHost) -> None:
        self._runtime = runtime

    def _require_api(self, *capabilities: str) -> LabRuntimeLabAPI:
        self._runtime.require_capabilities(*capabilities)
        return self._runtime.lab_api

    def node_status(self, node: str) -> str:
        from nika.service.lab.adapters import node_status_from_container

        self._runtime.require_capabilities("node_status")
        try:
            return node_status_from_container(self._runtime.get_container(node))
        except ValueError:
            return "not_found"

    def set_interface_state(
        self, node: str, intf: str, state: Literal["up", "down"]
    ) -> str:
        return self._require_api("interface").set_interface_state(node, intf, state)

    def get_interface_operstate(self, node: str, intf: str) -> str:
        return self._require_api("interface").get_interface_operstate(node, intf)

    def get_host_ip(
        self, node: str, iface: str = "eth0", *, with_prefix: bool = False
    ) -> str | None:
        return self._require_api("ip").get_host_ip(node, iface, with_prefix=with_prefix)

    def get_data_plane_host_ip(
        self, node: str, *, with_prefix: bool = False
    ) -> str | None:
        return self._require_api("ip").get_data_plane_host_ip(
            node, with_prefix=with_prefix
        )

    def get_default_gateway(self, node: str) -> str | None:
        return self._require_api("route").get_default_gateway(node)

    def get_host_interfaces(
        self, node: str, *, include_loopback: bool = False
    ) -> list[str]:
        return self._require_api("interface").get_host_interfaces(
            node, include_loopback=include_loopback
        )

    def get_host_mac_address(self, node: str, iface: str = "eth0") -> str | None:
        return self._require_api("interface").get_host_mac_address(node, iface)

    def list_nft_ruleset(self, node: str) -> str:
        return self._require_api("nft").list_nft_ruleset(node)

    def add_nft_drop_rule(
        self,
        node: str,
        rule: str,
        *,
        table: str = "filter",
        family: str = "inet",
    ) -> None:
        self._require_api("nft").add_nft_drop_rule(
            node, rule, table=table, family=family
        )

    def delete_nft_table(
        self, node: str, *, table: str = "filter", family: str = "inet"
    ) -> None:
        self._require_api("nft").delete_nft_table(node, table=table, family=family)

    def tc_set_netem(
        self,
        node: str | None = None,
        intf_name: str = "",
        *,
        host_name: str | None = None,
        loss: int | None = None,
        delay_ms: int | None = None,
        jitter_ms: int | None = None,
        duplicate: int | None = None,
        corrupt: int | None = None,
        reorder: int | None = None,
        limit: int | None = None,
        handle: str | None = None,
        parent: str | None = None,
    ) -> str:
        target_node = node if node is not None else host_name
        if target_node is None:
            raise TypeError("tc_set_netem requires node or host_name.")
        return self._require_api("tc").tc_set_netem(
            target_node,
            intf_name,
            loss=loss,
            delay_ms=delay_ms,
            jitter_ms=jitter_ms,
            duplicate=duplicate,
            corrupt=corrupt,
            reorder=reorder,
            limit=limit,
            handle=handle,
            parent=parent,
        )

    def tc_set_tbf(
        self,
        node: str | None = None,
        intf_name: str = "",
        *,
        host_name: str | None = None,
        rate: str,
        burst: str,
        limit: str,
        handle: str | None = None,
        parent: str | None = None,
    ) -> str:
        target_node = node if node is not None else host_name
        if target_node is None:
            raise TypeError("tc_set_tbf requires node or host_name.")
        return self._require_api("tc").tc_set_tbf(
            target_node,
            intf_name,
            rate=rate,
            burst=burst,
            limit=limit,
            handle=handle,
            parent=parent,
        )

    def tc_clear_intf(self, node: str, intf_name: str) -> str:
        return self._require_api("tc").tc_clear_intf(node, intf_name)

    def tc_show_intf(self, node: str, intf_name: str) -> str:
        return self._require_api("tc").tc_show_intf(node, intf_name)

    def systemctl(
        self, node: str, service: str, operation: Literal["start", "stop", "restart"]
    ) -> str:
        return self._require_api("service").systemctl(node, service, operation)

    def frr_get_bgp_asn_number(self, node: str) -> int:
        return self._require_api("frr").frr_get_bgp_asn_number(node)

    def uses_srl_router(self, node: str) -> bool:
        return self._runtime.lab_api.uses_srl_router(node)

    def iosxr_get_bgp_asn_number(self, node: str) -> int:
        return self._runtime.lab_api.iosxr_get_bgp_asn_number(node)

    def iosxr_set_bgp_asn(self, node: str, asn: int) -> None:
        self._runtime.lab_api.iosxr_set_bgp_asn(node, asn)

    def iosxr_list_bgp_networks(self, node: str) -> list[str]:
        return self._runtime.lab_api.iosxr_list_bgp_networks(node)

    def iosxr_withdraw_bgp_prefix(self, node: str, prefix: str) -> None:
        self._runtime.lab_api.iosxr_withdraw_bgp_prefix(node, prefix)

    def iosxr_apply_config(self, node: str, config_lines: list[str]) -> str:
        return self._runtime.lab_api.iosxr_apply_config(node, config_lines)

    def iosxr_get_bgp_conf(self, node: str) -> str:
        return self._runtime.lab_api.iosxr_get_bgp_conf(node)

    def _srl_api(self) -> SRLAPIMixin:
        from nika.service.containerlab.srl_api import SRLAPIMixin

        api = self._runtime.lab_api
        if not isinstance(api, SRLAPIMixin):
            raise AttributeError(
                "The current lab backend does not provide SR Linux operations"
            )
        return api

    def srl_get_bgp_as(self, node: str) -> int:
        return self._srl_api().srl_get_bgp_as(node)

    def srl_run_script(
        self, node: str, commands: tuple[str, ...] | list[str], *, timeout: float = 30
    ) -> str:
        return self._srl_api()._srl_run_script(node, list(commands), timeout=timeout)

    def srl_set_bgp_as(self, node: str, asn: int) -> None:
        self._srl_api().srl_set_bgp_as(node, asn)

    def srl_bgp_acl_drop_179_entries(self, node: str) -> dict[int, str]:
        return self._srl_api().srl_bgp_acl_drop_179_entries(node)

    def srl_add_bgp_acl_drop_179(self, node: str, entries: dict[int, str]) -> None:
        self._srl_api().srl_add_bgp_acl_drop_179(node, entries)

    def srl_bgp_acl_drop_179_present(
        self, node: str, drop_entries: dict[int, str]
    ) -> bool:
        return self._srl_api().srl_bgp_acl_drop_179_present(node, drop_entries)

    def srl_withdraw_client_prefix(
        self, node: str, *, subinterface: str = "ethernet-1/2.0"
    ) -> None:
        self._srl_api().srl_withdraw_client_prefix(node, subinterface=subinterface)

    def srl_client_subinterface_disabled(self, node: str, *, subinterface: str) -> bool:
        return self._srl_api().srl_client_subinterface_disabled(
            node, subinterface=subinterface
        )

    def srl_add_blackhole_static(self, node: str, prefix: str) -> None:
        self._srl_api().srl_add_blackhole_static(node, prefix)

    def srl_blackhole_static_present(self, node: str, prefix: str) -> bool:
        return self._srl_api().srl_blackhole_static_present(node, prefix)

    def srl_add_blackhole_route_leak(self, node: str, prefix: str) -> None:
        self._srl_api().srl_add_blackhole_route_leak(node, prefix)

    def srl_withdraw_bgp_prefix(self, node: str, prefix: str) -> None:
        self._srl_api().srl_withdraw_bgp_prefix(node, prefix)

    def srl_bgp_prefix_withdrawn(self, node: str, prefix: str) -> bool:
        return self._srl_api().srl_bgp_prefix_withdrawn(node, prefix)

    def srl_ospf_acl_drop_entry(self, node: str) -> int:
        return self._srl_api().srl_ospf_acl_drop_entry(node)

    def srl_add_ospf_acl_drop(self, node: str, sequence: int) -> None:
        self._srl_api().srl_add_ospf_acl_drop(node, sequence)

    def srl_ospf_acl_drop_present(self, node: str, sequences: list[int]) -> bool:
        return self._srl_api().srl_ospf_acl_drop_present(node, sequences)

    def srl_ospf_interfaces(self, node: str) -> list[str]:
        return self._srl_api().srl_ospf_interfaces(node)

    def srl_ospf_neighbor_interfaces(self, node: str) -> list[str]:
        return self._srl_api().srl_ospf_neighbor_interfaces(node)

    def srl_remove_ospf_interface(self, node: str, interface: str) -> None:
        self._srl_api().srl_remove_ospf_interface(node, interface)

    def kill_process(self, node: str, process_name: str) -> str:
        return self._require_api("process").kill_process(node, process_name)

    def write_file(self, node: str, path: str, content: str) -> str:
        return self._require_api("file").write_file(node, path, content)

    def renew_dhcp_leases(self, nodes: list[str], intf: str = "eth0") -> None:
        self._require_api("dns").renew_dhcp_leases(nodes, intf)

    def dhcp_set_option_routers(
        self, dhcp_server: str, subnet: str, gateway: str
    ) -> None:
        self._require_api("dns").dhcp_set_option_routers(dhcp_server, subnet, gateway)

    def dhcp_set_option_dns(self, dhcp_server: str, subnet: str, dns: str) -> None:
        self._require_api("dns").dhcp_set_option_dns(dhcp_server, subnet, dns)

    def dhcp_delete_subnet(self, dhcp_server: str, subnet: str) -> None:
        self._require_api("dns").dhcp_delete_subnet(dhcp_server, subnet)

    def list_dhcp_client_nodes(self) -> list[str]:
        self._runtime.require_capabilities("dns")
        return [
            node
            for node in self._runtime.list_nodes()
            if any(key in node for key in ("pc", "client"))
        ]

    def process_running(self, node: str, process_name: str) -> bool:
        return self._require_api("process").process_running(node, process_name)

    def process_not_running(self, node: str, process_name: str) -> bool:
        return self._require_api("process").process_not_running(node, process_name)

    def pidfile_running(self, node: str, pidfile: str) -> bool:
        return self._require_api("pidfile").pidfile_running(node, pidfile)

    def interface_exists(self, node: str, intf: str) -> bool:
        return self._require_api("interface").interface_exists(node, intf)

    def tc_qdisc_contains(self, node: str, intf: str, keyword: str) -> bool:
        return self._require_api("tc").tc_qdisc_contains(node, intf, keyword)

    def iptables_rule_present(self, node: str, chain: str, rule_args: str) -> bool:
        return self._require_api("iptables").iptables_rule_present(
            node, chain, rule_args
        )

    def nft_ruleset_contains(self, node: str, pattern: str) -> bool:
        return self._require_api("nft").nft_ruleset_contains(node, pattern)

    def nft_rule_present(
        self,
        node: str,
        rule: str,
        *,
        table: str = "filter",
        chain: str = "input",
        family: str = "inet",
    ) -> bool:
        return self._require_api("nft").nft_rule_present(
            node,
            rule,
            table=table,
            chain=chain,
            family=family,
        )

    def nft_drop_rule_present(
        self,
        node: str,
        rule: str,
        *,
        table: str = "filter",
        family: str = "inet",
    ) -> bool:
        return self._require_api("nft").nft_drop_rule_present(
            node, rule, table=table, family=family
        )

    def ping_ok(self, node: str, target: str, *, count: int = 1) -> bool:
        return self._require_api("exec").ping_ok(node, target, count=count)

    def dig_query(
        self, node: str, domain: str, *, nameserver: str | None = None
    ) -> str:
        return self._require_api("dns").dig_query(node, domain, nameserver=nameserver)

    def file_contains(self, node: str, path: str, pattern: str) -> bool:
        return self._require_api("file").file_contains(node, path, pattern)

    def start_background_od_traffic(
        self,
        od_dicts: dict[str, dict[str, int]],
        *,
        interval: int = 5,
        unit: str = "M",
        udp: bool = True,
        server_args: str = "",
        client_args: str = "",
        host_ips: dict[str, str] | None = None,
    ) -> list[str]:
        return self._require_api("traffic", "ip").start_background_od_traffic(
            od_dicts,
            interval=interval,
            unit=unit,
            udp=udp,
            server_args=server_args,
            client_args=client_args,
            host_ips=host_ips,
        )
