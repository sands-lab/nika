"""BranchOverlayCapability and WebTierCapability for enterprise_branch."""

from __future__ import annotations

import random
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from nika.net_env.capabilities import ManagedArchiveCatalog
from nika.net_env.enterprise_branch import symptom_probes as _symptom_probes
from nika.net_env.enterprise_branch.addressing import (
    edge_name_for as _edge_name_for,
)
from nika.net_env.enterprise_branch.addressing import (
    lan_edge_ip as _lan_edge_ip,
)
from nika.net_env.enterprise_branch.addressing import (
    lan_host_ip as _lan_host_ip,
)
from nika.net_env.enterprise_branch.addressing import (
    nat_public_ip as _nat_public_ip,
)
from nika.net_env.enterprise_branch.addressing import (
    vrf_name as _vrf_name,
)
from nika.net_env.enterprise_branch.targets import site_lan as _site_lan
from nika.net_env.enterprise_branch.topology import (
    DSCP_CS0,
    DSCP_EF,
    OVERLAY_ROLES,
    PUBLIC_SERVICE_IP,
    TopoSize,
    build_topo_spec,
    dscp_remark_inject_targets,
    overlay_qos_for,
    routeros_rate,
    tc_rate,
)
from nika.net_env.targets import NoValidTargetError, prefer_named
from nika.traffic.workload import BULK_DOWNLOAD

if TYPE_CHECKING:
    from nika.net_env.targets import InjectTargetContext


class EnterpriseBranchOverlayAdapter:
    """Capability adapter exposing enterprise branch overlay operations to failures."""

    def __init__(self, env: Any) -> None:
        self._env = env

    @property
    def topo_size(self) -> str:
        size = getattr(self._env, "topo_size", None) or "s"
        return size if size in ("s", "m", "l") else "s"

    @property
    def spec(self) -> Any:
        return self._env.spec

    @property
    def overlay_roles(self) -> frozenset[str]:
        return OVERLAY_ROLES

    @property
    def public_service_ip(self) -> str:
        return PUBLIC_SERVICE_IP

    @property
    def dscp_cs0(self) -> int:
        return DSCP_CS0

    @property
    def dscp_ef(self) -> int:
        return DSCP_EF

    @property
    def built_tunnels(self) -> list[Any]:
        return list(self._env.built_tunnels)

    @property
    def edges(self) -> Mapping[str, Any]:
        return self._env._edges

    def primary_wan_interface(self) -> str:
        return self._env.primary_wan_interface()

    def edge_name_for(self, site_name: str) -> str:
        return _edge_name_for(site_name)

    def lan_edge_ip(self, site_id: int, role: str) -> Any:
        return _lan_edge_ip(site_id, role)

    def lan_host_ip(self, site_id: int, role: str, host_index: int = 0) -> Any:
        return _lan_host_ip(site_id, role, host_index)

    def vrf_name(self, role: str) -> str:
        return _vrf_name(role)

    def nat_public_ip(self, site_id: int) -> str:
        return _nat_public_ip(site_id)

    def site_lan(self, site_name: str, role: str) -> Any:
        return _site_lan(self._env, site_name, role)

    def dscp_remark_targets(self) -> list[Any]:
        return self._env.dscp_remark_targets()

    def wireguard_hq_peer_targets(self) -> list[tuple[str, str]]:
        return self._env.wireguard_hq_peer_targets()

    def wireguard_failover_targets(self) -> list[tuple[str, str, str, str]]:
        return self._env.wireguard_failover_targets()

    def remote_prefixes_for_spoke(self, spoke: str) -> list[str]:
        return self._env.remote_prefixes_for_spoke(spoke)

    def corp_prefix_for(self, host_name: str, intf_name: str) -> str:
        size = cast(TopoSize, self.topo_size)
        for target in dscp_remark_inject_targets(size):
            if target.edge == host_name and target.intf_name == intf_name:
                return target.corp_prefix
        site = host_name.removesuffix("_edge")
        spec = build_topo_spec(size)
        lan = next(lan for lan in spec.sites[site].lans if lan.role == "corp")
        return lan.prefix

    def overlay_qos(self, rate_cap_kbps: int | None) -> Any:
        size = cast(TopoSize, self.topo_size)
        return overlay_qos_for(size, rate_cap_kbps)

    def tc_rate(self, kbit: int) -> str:
        return tc_rate(kbit)

    def routeros_rate(self, kbit: int) -> str:
        return routeros_rate(kbit)

    def snat_pool_target(self, rng: random.Random) -> dict[str, str]:
        site, guest = rng.choice(
            [
                (site, lan)
                for site in self._env.spec.sites.values()
                for lan in site.lans
                if lan.role == "guest"
            ]
        )
        return {
            "host_name": _edge_name_for(site.name),
            "source_prefix": guest.prefix,
            "public_ip": _nat_public_ip(site.site_id),
        }

    def nat_drain_target(self) -> dict[str, str]:
        # Only br1 owns two routed public aliases for the address transition.
        return {
            "host_name": "br1_edge",
            "source_prefix": "10.1.40.0/24",
            "nat_ip_a": "198.18.1.10",
            "nat_ip_b": "198.18.1.11",
            "wan_interface": self._env.primary_wan_interface(),
        }

    def symptom_probes(self) -> Any:
        return _symptom_probes


class EnterpriseBranchWebTierAdapter:
    """WebTierCapability adapter for enterprise_branch."""

    def __init__(self, env: Any) -> None:
        self._env = env

    @property
    def managed_archive_catalog(self) -> ManagedArchiveCatalog | None:
        return None

    def server_dns_name(self, host_name: str) -> str:
        return host_name

    def _bulk_download_client(self, ctx: InjectTargetContext) -> str:
        workload = ctx.net_env.business_workload()
        targets = workload.targets(BULK_DOWNLOAD) if workload else []
        if not targets:
            raise NoValidTargetError(
                f"{ctx.scenario} declares no {BULK_DOWNLOAD} clients."
            )
        return ctx.rng.choice(targets)[0]

    def sender_contention_target(
        self, ctx: InjectTargetContext, web_pool: list[str]
    ) -> dict[str, str] | None:
        host = (
            "hq_srv"
            if "hq_srv" in web_pool
            else prefer_named(web_pool, ctx.web0, ctx.host0)
        )
        client = self._bulk_download_client(ctx)
        address = "10.0.20.2"
        return {
            "host_name": host,
            "client_host": client,
            "dst_ip": address,
            "small_url": f"http://{address}/small.bin",
            "large_url": f"http://{address}/large.bin",
            "cpu_quota": "0.05",
            "stress_cpus": "16",
            "duration": "3600",
        }

    def fill_sender_endpoints(self, params: Any) -> Any:
        return params

    def receiver_contention_target(
        self, ctx: InjectTargetContext, params: dict[str, str]
    ) -> dict[str, str]:
        return params

    def dos_target(self, ctx: InjectTargetContext) -> dict[str, str] | None:
        return None

    def rwnd_target(self, ctx: InjectTargetContext) -> dict[str, str] | None:
        return {
            "host_name": self._bulk_download_client(ctx),
            "sender_host": "hq_srv",
            "sender_ip": "10.0.20.2",
            "small_url": "http://10.0.20.2/small.bin",
            "large_url": "http://10.0.20.2/large.bin",
        }

    def tls_ca_pem(self) -> tuple[bytes, bytes] | None:
        return None
