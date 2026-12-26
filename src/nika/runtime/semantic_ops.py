"""Static protocol and typed delegation mixin for :class:`LabRuntime` semantic ops."""

from __future__ import annotations

from typing import Literal, Protocol


class SemanticOpsProtocol(Protocol):
    """Typed contract implemented by :class:`nika.service.lab.RuntimeSemanticOps`."""

    def node_status(self, node: str) -> str: ...

    def set_interface_state(
        self, node: str, intf: str, state: Literal["up", "down"]
    ) -> str: ...

    def get_interface_operstate(self, node: str, intf: str) -> str: ...

    def get_host_ip(
        self, node: str, iface: str = "eth0", *, with_prefix: bool = False
    ) -> str | None: ...

    def get_data_plane_host_ip(
        self, node: str, *, with_prefix: bool = False
    ) -> str | None: ...

    def get_default_gateway(self, node: str) -> str | None: ...

    def get_host_interfaces(
        self, node: str, *, include_loopback: bool = False
    ) -> list[str]: ...

    def get_host_mac_address(self, node: str, iface: str = "eth0") -> str | None: ...

    def list_nft_ruleset(self, node: str) -> str: ...

    def add_nft_drop_rule(
        self,
        node: str,
        rule: str,
        *,
        table: str = "filter",
        family: str = "inet",
    ) -> None: ...

    def delete_nft_table(
        self, node: str, *, table: str = "filter", family: str = "inet"
    ) -> None: ...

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
    ) -> str: ...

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
    ) -> str: ...

    def tc_clear_intf(self, node: str, intf_name: str) -> str: ...

    def tc_show_intf(self, node: str, intf_name: str) -> str: ...

    def systemctl(
        self, node: str, service: str, operation: Literal["start", "stop", "restart"]
    ) -> str: ...

    def frr_get_bgp_asn_number(self, node: str) -> int: ...

    def uses_srl_router(self, node: str) -> bool: ...

    def iosxr_get_bgp_asn_number(self, node: str) -> int: ...

    def iosxr_set_bgp_asn(self, node: str, asn: int) -> None: ...

    def iosxr_list_bgp_networks(self, node: str) -> list[str]: ...

    def iosxr_withdraw_bgp_prefix(self, node: str, prefix: str) -> None: ...

    def iosxr_apply_config(self, node: str, config_lines: list[str]) -> str: ...

    def iosxr_get_bgp_conf(self, node: str) -> str: ...

    def srl_get_bgp_as(self, node: str) -> int: ...

    def srl_run_script(
        self, node: str, commands: tuple[str, ...] | list[str], *, timeout: float = 30
    ) -> str: ...

    def srl_set_bgp_as(self, node: str, asn: int) -> None: ...

    def srl_bgp_acl_drop_179_entries(self, node: str) -> dict[int, str]: ...

    def srl_add_bgp_acl_drop_179(self, node: str, entries: dict[int, str]) -> None: ...

    def srl_bgp_acl_drop_179_present(
        self, node: str, drop_entries: dict[int, str]
    ) -> bool: ...

    def srl_withdraw_client_prefix(
        self, node: str, *, subinterface: str = "ethernet-1/2.0"
    ) -> None: ...

    def srl_client_subinterface_disabled(
        self, node: str, *, subinterface: str
    ) -> bool: ...

    def srl_add_blackhole_static(self, node: str, prefix: str) -> None: ...

    def srl_blackhole_static_present(self, node: str, prefix: str) -> bool: ...

    def srl_add_blackhole_route_leak(self, node: str, prefix: str) -> None: ...

    def srl_withdraw_bgp_prefix(self, node: str, prefix: str) -> None: ...

    def srl_bgp_prefix_withdrawn(self, node: str, prefix: str) -> bool: ...

    def srl_ospf_acl_drop_entry(self, node: str) -> int: ...

    def srl_add_ospf_acl_drop(self, node: str, sequence: int) -> None: ...

    def srl_ospf_acl_drop_present(self, node: str, sequences: list[int]) -> bool: ...

    def srl_ospf_interfaces(self, node: str) -> list[str]: ...

    def srl_ospf_neighbor_interfaces(self, node: str) -> list[str]: ...

    def srl_remove_ospf_interface(self, node: str, interface: str) -> None: ...

    def kill_process(self, node: str, process_name: str) -> str: ...

    def write_file(self, node: str, path: str, content: str) -> str: ...

    def renew_dhcp_leases(self, nodes: list[str], intf: str = "eth0") -> None: ...

    def dhcp_set_option_routers(
        self, dhcp_server: str, subnet: str, gateway: str
    ) -> None: ...

    def dhcp_set_option_dns(self, dhcp_server: str, subnet: str, dns: str) -> None: ...

    def dhcp_delete_subnet(self, dhcp_server: str, subnet: str) -> None: ...

    def list_dhcp_client_nodes(self) -> list[str]: ...

    def process_running(self, node: str, process_name: str) -> bool: ...

    def process_not_running(self, node: str, process_name: str) -> bool: ...

    def pidfile_running(self, node: str, pidfile: str) -> bool: ...

    def interface_exists(self, node: str, intf: str) -> bool: ...

    def tc_qdisc_contains(self, node: str, intf: str, keyword: str) -> bool: ...

    def iptables_rule_present(self, node: str, chain: str, rule_args: str) -> bool: ...

    def nft_ruleset_contains(self, node: str, pattern: str) -> bool: ...

    def nft_rule_present(
        self,
        node: str,
        rule: str,
        *,
        table: str = "filter",
        chain: str = "input",
        family: str = "inet",
    ) -> bool: ...

    def nft_drop_rule_present(
        self,
        node: str,
        rule: str,
        *,
        table: str = "filter",
        family: str = "inet",
    ) -> bool: ...

    def ping_ok(self, node: str, target: str, *, count: int = 1) -> bool: ...

    def dig_query(
        self, node: str, domain: str, *, nameserver: str | None = None
    ) -> str: ...

    def file_contains(self, node: str, path: str, pattern: str) -> bool: ...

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
    ) -> list[str]: ...


class LabRuntimeSemanticMixin:
    """Statically typed semantic operations delegating to ``self.semantic_ops``."""

    @property
    def semantic_ops(self) -> SemanticOpsProtocol:
        raise NotImplementedError

    def node_status(self, node: str) -> str:
        return self.semantic_ops.node_status(node)

    def set_interface_state(
        self, node: str, intf: str, state: Literal["up", "down"]
    ) -> str:
        return self.semantic_ops.set_interface_state(node, intf, state)

    def get_interface_operstate(self, node: str, intf: str) -> str:
        return self.semantic_ops.get_interface_operstate(node, intf)

    def get_host_ip(
        self, node: str, iface: str = "eth0", *, with_prefix: bool = False
    ) -> str | None:
        return self.semantic_ops.get_host_ip(node, iface, with_prefix=with_prefix)

    def get_data_plane_host_ip(
        self, node: str, *, with_prefix: bool = False
    ) -> str | None:
        return self.semantic_ops.get_data_plane_host_ip(node, with_prefix=with_prefix)

    def get_default_gateway(self, node: str) -> str | None:
        return self.semantic_ops.get_default_gateway(node)

    def get_host_interfaces(
        self, node: str, *, include_loopback: bool = False
    ) -> list[str]:
        return self.semantic_ops.get_host_interfaces(
            node, include_loopback=include_loopback
        )

    def get_host_mac_address(self, node: str, iface: str = "eth0") -> str | None:
        return self.semantic_ops.get_host_mac_address(node, iface)

    def list_nft_ruleset(self, node: str) -> str:
        return self.semantic_ops.list_nft_ruleset(node)

    def add_nft_drop_rule(
        self,
        node: str,
        rule: str,
        *,
        table: str = "filter",
        family: str = "inet",
    ) -> None:
        self.semantic_ops.add_nft_drop_rule(node, rule, table=table, family=family)

    def delete_nft_table(
        self, node: str, *, table: str = "filter", family: str = "inet"
    ) -> None:
        self.semantic_ops.delete_nft_table(node, table=table, family=family)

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
        return self.semantic_ops.tc_set_netem(
            node,
            intf_name,
            host_name=host_name,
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
        return self.semantic_ops.tc_set_tbf(
            node,
            intf_name,
            host_name=host_name,
            rate=rate,
            burst=burst,
            limit=limit,
            handle=handle,
            parent=parent,
        )

    def tc_clear_intf(self, node: str, intf_name: str) -> str:
        return self.semantic_ops.tc_clear_intf(node, intf_name)

    def tc_show_intf(self, node: str, intf_name: str) -> str:
        return self.semantic_ops.tc_show_intf(node, intf_name)

    def systemctl(
        self, node: str, service: str, operation: Literal["start", "stop", "restart"]
    ) -> str:
        return self.semantic_ops.systemctl(node, service, operation)

    def frr_get_bgp_asn_number(self, node: str) -> int:
        return self.semantic_ops.frr_get_bgp_asn_number(node)

    def uses_srl_router(self, node: str) -> bool:
        return self.semantic_ops.uses_srl_router(node)

    def iosxr_get_bgp_asn_number(self, node: str) -> int:
        return self.semantic_ops.iosxr_get_bgp_asn_number(node)

    def iosxr_set_bgp_asn(self, node: str, asn: int) -> None:
        self.semantic_ops.iosxr_set_bgp_asn(node, asn)

    def iosxr_list_bgp_networks(self, node: str) -> list[str]:
        return self.semantic_ops.iosxr_list_bgp_networks(node)

    def iosxr_withdraw_bgp_prefix(self, node: str, prefix: str) -> None:
        self.semantic_ops.iosxr_withdraw_bgp_prefix(node, prefix)

    def iosxr_apply_config(self, node: str, config_lines: list[str]) -> str:
        return self.semantic_ops.iosxr_apply_config(node, config_lines)

    def iosxr_get_bgp_conf(self, node: str) -> str:
        return self.semantic_ops.iosxr_get_bgp_conf(node)

    def srl_get_bgp_as(self, node: str) -> int:
        return self.semantic_ops.srl_get_bgp_as(node)

    def srl_run_script(
        self, node: str, commands: tuple[str, ...] | list[str], *, timeout: float = 30
    ) -> str:
        return self.semantic_ops.srl_run_script(node, commands, timeout=timeout)

    def srl_set_bgp_as(self, node: str, asn: int) -> None:
        self.semantic_ops.srl_set_bgp_as(node, asn)

    def srl_bgp_acl_drop_179_entries(self, node: str) -> dict[int, str]:
        return self.semantic_ops.srl_bgp_acl_drop_179_entries(node)

    def srl_add_bgp_acl_drop_179(self, node: str, entries: dict[int, str]) -> None:
        self.semantic_ops.srl_add_bgp_acl_drop_179(node, entries)

    def srl_bgp_acl_drop_179_present(
        self, node: str, drop_entries: dict[int, str]
    ) -> bool:
        return self.semantic_ops.srl_bgp_acl_drop_179_present(node, drop_entries)

    def srl_withdraw_client_prefix(
        self, node: str, *, subinterface: str = "ethernet-1/2.0"
    ) -> None:
        self.semantic_ops.srl_withdraw_client_prefix(node, subinterface=subinterface)

    def srl_client_subinterface_disabled(self, node: str, *, subinterface: str) -> bool:
        return self.semantic_ops.srl_client_subinterface_disabled(
            node, subinterface=subinterface
        )

    def srl_add_blackhole_static(self, node: str, prefix: str) -> None:
        self.semantic_ops.srl_add_blackhole_static(node, prefix)

    def srl_blackhole_static_present(self, node: str, prefix: str) -> bool:
        return self.semantic_ops.srl_blackhole_static_present(node, prefix)

    def srl_add_blackhole_route_leak(self, node: str, prefix: str) -> None:
        self.semantic_ops.srl_add_blackhole_route_leak(node, prefix)

    def srl_withdraw_bgp_prefix(self, node: str, prefix: str) -> None:
        self.semantic_ops.srl_withdraw_bgp_prefix(node, prefix)

    def srl_bgp_prefix_withdrawn(self, node: str, prefix: str) -> bool:
        return self.semantic_ops.srl_bgp_prefix_withdrawn(node, prefix)

    def srl_ospf_acl_drop_entry(self, node: str) -> int:
        return self.semantic_ops.srl_ospf_acl_drop_entry(node)

    def srl_add_ospf_acl_drop(self, node: str, sequence: int) -> None:
        self.semantic_ops.srl_add_ospf_acl_drop(node, sequence)

    def srl_ospf_acl_drop_present(self, node: str, sequences: list[int]) -> bool:
        return self.semantic_ops.srl_ospf_acl_drop_present(node, sequences)

    def srl_ospf_interfaces(self, node: str) -> list[str]:
        return self.semantic_ops.srl_ospf_interfaces(node)

    def srl_ospf_neighbor_interfaces(self, node: str) -> list[str]:
        return self.semantic_ops.srl_ospf_neighbor_interfaces(node)

    def srl_remove_ospf_interface(self, node: str, interface: str) -> None:
        self.semantic_ops.srl_remove_ospf_interface(node, interface)

    def kill_process(self, node: str, process_name: str) -> str:
        return self.semantic_ops.kill_process(node, process_name)

    def write_file(self, node: str, path: str, content: str) -> str:
        return self.semantic_ops.write_file(node, path, content)

    def renew_dhcp_leases(self, nodes: list[str], intf: str = "eth0") -> None:
        self.semantic_ops.renew_dhcp_leases(nodes, intf)

    def dhcp_set_option_routers(
        self, dhcp_server: str, subnet: str, gateway: str
    ) -> None:
        self.semantic_ops.dhcp_set_option_routers(dhcp_server, subnet, gateway)

    def dhcp_set_option_dns(self, dhcp_server: str, subnet: str, dns: str) -> None:
        self.semantic_ops.dhcp_set_option_dns(dhcp_server, subnet, dns)

    def dhcp_delete_subnet(self, dhcp_server: str, subnet: str) -> None:
        self.semantic_ops.dhcp_delete_subnet(dhcp_server, subnet)

    def list_dhcp_client_nodes(self) -> list[str]:
        return self.semantic_ops.list_dhcp_client_nodes()

    def process_running(self, node: str, process_name: str) -> bool:
        return self.semantic_ops.process_running(node, process_name)

    def process_not_running(self, node: str, process_name: str) -> bool:
        return self.semantic_ops.process_not_running(node, process_name)

    def pidfile_running(self, node: str, pidfile: str) -> bool:
        return self.semantic_ops.pidfile_running(node, pidfile)

    def interface_exists(self, node: str, intf: str) -> bool:
        return self.semantic_ops.interface_exists(node, intf)

    def tc_qdisc_contains(self, node: str, intf: str, keyword: str) -> bool:
        return self.semantic_ops.tc_qdisc_contains(node, intf, keyword)

    def iptables_rule_present(self, node: str, chain: str, rule_args: str) -> bool:
        return self.semantic_ops.iptables_rule_present(node, chain, rule_args)

    def nft_ruleset_contains(self, node: str, pattern: str) -> bool:
        return self.semantic_ops.nft_ruleset_contains(node, pattern)

    def nft_rule_present(
        self,
        node: str,
        rule: str,
        *,
        table: str = "filter",
        chain: str = "input",
        family: str = "inet",
    ) -> bool:
        return self.semantic_ops.nft_rule_present(
            node, rule, table=table, chain=chain, family=family
        )

    def nft_drop_rule_present(
        self,
        node: str,
        rule: str,
        *,
        table: str = "filter",
        family: str = "inet",
    ) -> bool:
        return self.semantic_ops.nft_drop_rule_present(
            node, rule, table=table, family=family
        )

    def ping_ok(self, node: str, target: str, *, count: int = 1) -> bool:
        return self.semantic_ops.ping_ok(node, target, count=count)

    def dig_query(
        self, node: str, domain: str, *, nameserver: str | None = None
    ) -> str:
        return self.semantic_ops.dig_query(node, domain, nameserver=nameserver)

    def file_contains(self, node: str, path: str, pattern: str) -> bool:
        return self.semantic_ops.file_contains(node, path, pattern)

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
        return self.semantic_ops.start_background_od_traffic(
            od_dicts,
            interval=interval,
            unit=unit,
            udp=udp,
            server_args=server_args,
            client_args=client_args,
            host_ips=host_ips,
        )
