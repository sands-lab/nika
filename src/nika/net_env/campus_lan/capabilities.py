"""WebTierCapability and DhcpClientCapability for campus_lan."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nika.config import pkg_path
from nika.net_env.campus_lan.verify import web_server_dns_name
from nika.net_env.capabilities import ManagedArchiveCatalog
from nika.net_env.targets import NoValidTargetError, prefer_named
from nika.traffic.workload import BULK_DOWNLOAD

if TYPE_CHECKING:
    from nika.net_env.targets import InjectTargetContext

_CAMPUS_ARCHIVE_CATALOG = ManagedArchiveCatalog(
    url="https://web0.local/packages/catalog.txt",
    output_path="/tmp/catalog.txt",
    expected_bytes=64 * 1024 * 1024,
)


class CampusWebTierAdapter:
    """WebTierCapability adapter for campus_lan."""

    @property
    def managed_archive_catalog(self) -> ManagedArchiveCatalog | None:
        return _CAMPUS_ARCHIVE_CATALOG

    def server_dns_name(self, host_name: str) -> str:
        return web_server_dns_name(host_name)

    def sender_contention_target(
        self, ctx: InjectTargetContext, web_pool: list[str]
    ) -> dict[str, str] | None:
        # The campus server already runs its ordinary web service on :80.
        host = (
            "web_server_0"
            if "web_server_0" in web_pool
            else prefer_named(web_pool, ctx.web0, ctx.host0)
        )
        workload = ctx.net_env.business_workload()
        targets = workload.targets(BULK_DOWNLOAD) if workload else []
        if not targets:
            raise NoValidTargetError(
                f"{ctx.scenario} declares no {BULK_DOWNLOAD} clients."
            )
        client = ctx.rng.choice(targets)[0]
        address = "10.200.0.3"
        return {
            "host_name": host,
            "client_host": client,
            "dst_ip": address,
            "small_url": f"http://{address}:8080/small.bin",
            "large_url": f"http://{address}:8080/large.bin",
            "cpu_quota": "0.05",
            "stress_cpus": "16",
            "duration": "3600",
        }

    def fill_sender_endpoints(self, params: Any) -> Any:
        return params

    def receiver_contention_target(
        self, ctx: InjectTargetContext, params: dict[str, str]
    ) -> dict[str, str]:
        return {
            **params,
            "peer_host": "web_server_0",
            "large_url": _CAMPUS_ARCHIVE_CATALOG.url,
        }

    def dos_target(self, ctx: InjectTargetContext) -> dict[str, str] | None:
        return {
            "host_name": "web_server_0",
            "attacker_device": "pc_1_1_1_1",
            "observer_device": "pc_2_1_1_1",
            "probe_url": "http://10.200.0.3/",
        }

    def rwnd_target(self, ctx: InjectTargetContext) -> dict[str, str] | None:
        return None

    def tls_ca_pem(self) -> tuple[bytes, bytes] | None:
        return (
            pkg_path("net_env/campus_lan/campus-ca.crt").read_bytes(),
            pkg_path("net_env/campus_lan/campus-ca.key").read_bytes(),
        )


class CampusDhcpAdapter:
    """DhcpClientCapability adapter for campus_lan."""

    def spoofed_subnet_target(self) -> dict[str, str] | None:
        # The configured subnet belongs to this client LAN.
        return {"host_name_2": "pc_1_1_1_1", "subnet": "10.1.1.0"}
