"""Typed scenario capability protocols and declared capability tags.

Failures depend on these protocols and capability tags instead of importing
concrete scenario packages or branching on scenario names.
"""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from nika.utils.errors import NikaContractError

if TYPE_CHECKING:
    from nika.runtime.base import LabRuntime


class ScenarioCapability(StrEnum):
    """Closed vocabulary of declared scenario capability tags."""

    ARP_ACL_HOST = "arp_acl_host"
    BGP_AFI_ACTIVATION = "bgp_afi_activation"
    BGP_CUSTOMER_MAX_PREFIX = "bgp_customer_max_prefix"
    BGP_MD5_AUTH = "bgp_md5_auth"
    BGP_ORIGIN_HIJACK = "bgp_origin_hijack"
    BGP_PREFIX_LIST = "bgp_prefix_list"
    BGP_RTBH = "bgp_rtbh"
    BGP_SESSION_POLICY = "bgp_session_policy"
    BRANCH_OVERLAY = "branch_overlay"
    FRR_RIB_FIB = "frr_rib_fib"
    HIGH_BDP_WAN_HTTP = "high_bdp_wan_http"
    INDEPENDENT_CONTROL_WEB = "independent_control_web"
    INGRESS_NGINX = "ingress_nginx"
    ISIS_AUTH = "isis_auth"
    K8S_CLUSTER = "k8s_cluster"
    K8S_IMAGE_CACHE = "k8s_image_cache"
    LINUX_PMTU = "linux_pmtu"
    NGINX_LOAD_BALANCER = "nginx_load_balancer"
    OSPF_MULTI_AREA = "ospf_multi_area"
    P4_FABRIC = "p4_fabric"
    P4_GATEWAY = "p4_gateway"
    P4_INCAST_FABRIC = "p4_incast_fabric"
    PMTU_FRAG_FILTER = "pmtu_frag_filter"
    TLS_WEB_SERVER = "tls_web_server"


# ----------------------------------------------------------------------
# Declared scenario capability tags (used on NetEnvSpec.capabilities and
# Failure.required_scenario_capabilities).
# ----------------------------------------------------------------------

CAP_ARP_ACL_HOST = ScenarioCapability.ARP_ACL_HOST
CAP_BGP_AFI_ACTIVATION = ScenarioCapability.BGP_AFI_ACTIVATION
CAP_BGP_CUSTOMER_MAX_PREFIX = ScenarioCapability.BGP_CUSTOMER_MAX_PREFIX
CAP_BGP_MD5_AUTH = ScenarioCapability.BGP_MD5_AUTH
CAP_BGP_ORIGIN_HIJACK = ScenarioCapability.BGP_ORIGIN_HIJACK
CAP_BGP_PREFIX_LIST = ScenarioCapability.BGP_PREFIX_LIST
CAP_BGP_RTBH = ScenarioCapability.BGP_RTBH
CAP_BGP_SESSION_POLICY = ScenarioCapability.BGP_SESSION_POLICY
CAP_BRANCH_OVERLAY = ScenarioCapability.BRANCH_OVERLAY
CAP_FRR_RIB_FIB = ScenarioCapability.FRR_RIB_FIB
CAP_HIGH_BDP_WAN_HTTP = ScenarioCapability.HIGH_BDP_WAN_HTTP
CAP_INDEPENDENT_CONTROL_WEB = ScenarioCapability.INDEPENDENT_CONTROL_WEB
CAP_INGRESS_NGINX = ScenarioCapability.INGRESS_NGINX
CAP_ISIS_AUTH = ScenarioCapability.ISIS_AUTH
CAP_K8S_CLUSTER = ScenarioCapability.K8S_CLUSTER
CAP_K8S_IMAGE_CACHE = ScenarioCapability.K8S_IMAGE_CACHE
CAP_LINUX_PMTU = ScenarioCapability.LINUX_PMTU
CAP_NGINX_LOAD_BALANCER = ScenarioCapability.NGINX_LOAD_BALANCER
CAP_OSPF_MULTI_AREA = ScenarioCapability.OSPF_MULTI_AREA
CAP_P4_FABRIC = ScenarioCapability.P4_FABRIC
CAP_P4_GATEWAY = ScenarioCapability.P4_GATEWAY
CAP_P4_INCAST_FABRIC = ScenarioCapability.P4_INCAST_FABRIC
CAP_PMTU_FRAG_FILTER = ScenarioCapability.PMTU_FRAG_FILTER
CAP_TLS_WEB_SERVER = ScenarioCapability.TLS_WEB_SERVER


# ----------------------------------------------------------------------
# Capability Protocols
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class ManagedArchiveCatalog:
    """Scenario-owned compressed download artifact and receiver archive job."""

    url: str
    output_path: str
    expected_bytes: int


@runtime_checkable
class P4GatewayCapability(Protocol):
    """Programmable P4 gateway fabric with L4 load balancer, INT, and ECN."""

    @property
    def model(self) -> Any: ...

    @property
    def connection_learning_delay_ms(self) -> int: ...

    @property
    def pool_update_interval_sec(self) -> str: ...

    def build_intent(self) -> dict[str, Any]: ...

    def read_table(
        self, runtime: LabRuntime, switch: str, table: str
    ) -> list[dict] | None: ...

    def set_icmp_frag_needed_filter(
        self, runtime: LabRuntime, switch: str, enabled: bool = True
    ) -> Any: ...

    def set_int_mtu(
        self, runtime: LabRuntime, switch: str, port: int, mtu: int
    ) -> Any: ...

    def ternary_miss_row(self, *args: Any, **kwargs: Any) -> Any: ...

    def set_ecn_threshold(self, *args: Any, **kwargs: Any) -> Any: ...

    def learner_status(self, runtime: LabRuntime, gateway: str) -> dict[str, Any]: ...

    def set_agent_config(
        self, runtime: LabRuntime, gateway: str, **kwargs: Any
    ) -> Any: ...

    def port_target(
        self, ctx: Any, *, gateways_only: bool = False
    ) -> dict[str, str]: ...

    def port_options(
        self,
        ctx: Any,
        base: dict[str, str],
        *,
        gateways_only: bool = False,
    ) -> list[dict[str, str]]: ...

    def incast_target(self, receiver: str) -> dict[str, str]: ...

    def table_entry_prefix(
        self, intent: dict[str, Any], switch: str, dst_ip: str | None = None
    ) -> str | None: ...

    def symptom_probes(self) -> Any: ...


@runtime_checkable
class P4FabricCapability(Protocol):
    """Programmable P4 Clos fabric with ActionSelector ECMP tables."""

    def build_intent(self) -> dict[str, Any]: ...

    def probe_victim_ip(self, intent: dict[str, Any]) -> str: ...

    def table_entry_options(self, ctx: Any) -> list[dict[str, str]]: ...

    def table_entry_prefix(
        self, intent: dict[str, Any], switch: str, dst_ip: str | None = None
    ) -> str | None: ...

    def misconfig_group_id(
        self, intent: dict[str, Any], switch: str, prefix: str
    ) -> int | None: ...

    def incast_target(self, receiver: str) -> dict[str, str]: ...


@runtime_checkable
class SdnFabricCapability(Protocol):
    """ONOS/OpenFlow SDN Clos fabric capability."""

    def onos_flow_snapshot(self, runtime: LabRuntime) -> dict[str, Any]: ...

    def onos_group_snapshot(self, runtime: LabRuntime) -> dict[str, Any]: ...

    def onos_batch_resilient(
        self,
        runtime: LabRuntime,
        ops: list[tuple[str, str, dict[str, Any] | None]],
        *,
        operation: str,
        retries: int = 5,
    ) -> str: ...

    def onos_get(
        self, runtime: LabRuntime, path: str, *, timeout: float = 30.0
    ) -> str: ...

    def wait_for_onos(
        self,
        runtime: LabRuntime,
        *,
        timeout_sec: float = 180.0,
        stable_checks: int = 3,
    ) -> bool: ...

    def wait_for_of_sessions(
        self, runtime: LabRuntime, model: Any, *, timeout_sec: float = 180.0
    ) -> bool: ...

    def get_openflow_listen_ports(self, runtime: LabRuntime) -> list[int] | None: ...

    def set_openflow_listen_ports(
        self, runtime: LabRuntime, ports: list[int]
    ) -> str: ...

    def device_id_for_switch(self, switch: str) -> str: ...

    def onos_post_flow(
        self, runtime: LabRuntime, device: str, body: dict[str, Any]
    ) -> None: ...

    def switch_controller_state(
        self, runtime: LabRuntime
    ) -> dict[str, dict[str, str]]: ...

    def symptom_probes(self) -> Any: ...


@runtime_checkable
class BranchOverlayCapability(Protocol):
    """Multi-site enterprise branch overlay (WireGuard, VRF, QoS, SNAT)."""

    @property
    def topo_size(self) -> str: ...

    @property
    def spec(self) -> Any: ...

    @property
    def overlay_roles(self) -> frozenset[str]: ...

    @property
    def public_service_ip(self) -> str: ...

    @property
    def dscp_cs0(self) -> int: ...

    @property
    def dscp_ef(self) -> int: ...

    @property
    def built_tunnels(self) -> list[Any]: ...

    @property
    def edges(self) -> Mapping[str, Any]: ...

    def primary_wan_interface(self) -> str: ...

    def edge_name_for(self, site_name: str) -> str: ...

    def lan_edge_ip(self, site_id: int, role: str) -> Any: ...

    def lan_host_ip(self, site_id: int, role: str, host_index: int = 0) -> Any: ...

    def vrf_name(self, role: str) -> str: ...

    def nat_public_ip(self, site_id: int) -> str: ...

    def site_lan(self, site_name: str, role: str) -> Any: ...

    def dscp_remark_targets(self) -> list[Any]: ...

    def wireguard_hq_peer_targets(self) -> list[tuple[str, str]]: ...

    def wireguard_failover_targets(self) -> list[tuple[str, str, str, str]]: ...

    def remote_prefixes_for_spoke(self, spoke: str) -> list[str]: ...

    def corp_prefix_for(self, host_name: str, intf_name: str) -> str: ...

    def overlay_qos(self, rate_cap_kbps: int | None) -> Any: ...

    def tc_rate(self, kbit: int) -> str: ...

    def routeros_rate(self, kbit: int) -> str: ...

    def snat_pool_target(self, rng: random.Random) -> dict[str, str]: ...

    def nat_drain_target(self) -> dict[str, str]: ...

    def symptom_probes(self) -> Any: ...


@runtime_checkable
class IspBgpCapability(Protocol):
    """Inventory-backed ISP routing and BGP capability."""

    @property
    def inventory(self) -> Mapping[str, Any]: ...

    @property
    def bgp_inventory(self) -> Mapping[str, Any] | None: ...

    def business_originated(self) -> list[Mapping[str, Any]]: ...

    def router_target(self, rng: random.Random) -> str: ...

    def originator_target(self, rng: random.Random) -> str: ...

    def originated_prefix_for(self, router_device: str) -> str | None: ...

    def hijack_speaker_and_prefix(self) -> tuple[str, str]: ...

    def rtbh_symptom_targets(self, router_device: str) -> dict[str, str]: ...

    def bgp_prefix_symptom_targets(
        self, router_device: str, prefix: str
    ) -> dict[str, str]: ...

    def advertisement_target(
        self,
        ctx: Any,
        required_protocols: Mapping[str, Any] | None = None,
    ) -> dict[str, str]: ...

    def advertisement_options(
        self,
        ctx: Any,
        base: dict[str, str],
        required_protocols: Mapping[str, Any] | None = None,
    ) -> list[dict[str, str]]: ...

    def advertising_routers(self) -> list[str]: ...

    def blackhole_target(self, ctx: Any) -> dict[str, str]: ...

    def invalid_route_target(
        self,
        ctx: Any,
        required_protocols: Mapping[str, Any] | None = None,
    ) -> dict[str, str]: ...

    def customer_session_target(
        self,
        ctx: Any,
        required_protocols: Mapping[str, Any] | None = None,
    ) -> dict[str, str]: ...


@runtime_checkable
class WebTierCapability(Protocol):
    """HTTP / web service tier capability for transport, TLS, RWND, and DoS faults."""

    @property
    def managed_archive_catalog(self) -> ManagedArchiveCatalog | None: ...

    def server_dns_name(self, host_name: str) -> str: ...

    def sender_contention_target(
        self, ctx: Any, web_pool: list[str]
    ) -> dict[str, str] | None: ...

    def fill_sender_endpoints(self, params: Any) -> Any: ...

    def receiver_contention_target(
        self, ctx: Any, params: dict[str, str]
    ) -> dict[str, str]: ...

    def dos_target(self, ctx: Any) -> dict[str, str] | None: ...

    def rwnd_target(self, ctx: Any) -> dict[str, str] | None: ...

    def tls_ca_pem(self) -> tuple[bytes, bytes] | None: ...


@runtime_checkable
class KubernetesClusterCapability(Protocol):
    """Kubernetes cluster workload/policy capability."""

    def network_policy_target(self) -> dict[str, str]: ...

    def default_arp_target_ip(self) -> str | None: ...


@runtime_checkable
class DhcpClientCapability(Protocol):
    """DHCP client subnet capability."""

    def spoofed_subnet_target(self) -> dict[str, str] | None: ...


# ----------------------------------------------------------------------
# Typed capability accessors
# ----------------------------------------------------------------------


def _get_capability[CapT](
    net_env: Any, method: str, protocol: type[CapT]
) -> CapT | None:
    accessor = getattr(net_env, method, None)
    cap = accessor() if callable(accessor) else None
    if cap is None:
        return None
    if not isinstance(cap, protocol):
        raise NikaContractError(
            f"{type(net_env).__name__}.{method}() returned {type(cap).__name__}, "
            f"which does not satisfy {protocol.__name__}"
        )
    return cap


def _require_capability[CapT](net_env: Any, method: str, protocol: type[CapT]) -> CapT:
    cap = _get_capability(net_env, method, protocol)
    if cap is None:
        raise NikaContractError(
            f"{type(net_env).__name__} does not provide {protocol.__name__}"
        )
    return cap


def require_p4_gateway(net_env: Any) -> P4GatewayCapability:
    return _require_capability(net_env, "p4_gateway_capability", P4GatewayCapability)


def require_p4_fabric(net_env: Any) -> P4FabricCapability:
    return _require_capability(net_env, "p4_fabric_capability", P4FabricCapability)


def require_sdn_fabric(net_env: Any) -> SdnFabricCapability:
    return _require_capability(net_env, "sdn_fabric_capability", SdnFabricCapability)


def require_branch_overlay(net_env: Any) -> BranchOverlayCapability:
    return _require_capability(
        net_env, "branch_overlay_capability", BranchOverlayCapability
    )


def require_isp_bgp(net_env: Any) -> IspBgpCapability:
    return _require_capability(net_env, "isp_bgp_capability", IspBgpCapability)


def optional_web_tier(net_env: Any) -> WebTierCapability | None:
    return _get_capability(net_env, "web_tier_capability", WebTierCapability)


def require_web_tier(net_env: Any) -> WebTierCapability:
    return _require_capability(net_env, "web_tier_capability", WebTierCapability)


def require_k8s_cluster(net_env: Any) -> KubernetesClusterCapability:
    return _require_capability(
        net_env, "k8s_cluster_capability", KubernetesClusterCapability
    )
