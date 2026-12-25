from __future__ import annotations

import json
import time
from dataclasses import asdict
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.endpoint_application.transport_helpers import (
    _CPU_HTTP_SERVER,
    _RECEIVER_CPU_QUOTA,
    _RECOVER_THROUGHPUT_MIN_RATIO,
    _SENDER_MAX_ARCHIVE_WORKERS,
    _TIME_MIN_RATIO,
    _archive_driver_running,
    _archive_job_running,
    _cpu_contention_steps,
    _download_probe,
    _launch_archive_job,
    _remove_archive_job,
    _stage_archive_job,
    stage_http_objects,
)
from nika.failures.support.benchmark_targets import (
    endpoint_target,
    prefer_named,
)
from nika.failures.support.cpu_quota_helpers import (
    container_commands,
    cpu_quota_to_nano_cpus,
    read_nano_cpus,
    set_nano_cpus,
)
from nika.failures.support.oracle import (
    OraclePlaybook,
    ping,
    shell,
)
from nika.failures.support.perf_constants import (
    SENDER_THROUGHPUT_MAX_RATIO as _THROUGHPUT_MAX_RATIO,
)
from nika.net_env.capabilities import ManagedArchiveCatalog, optional_web_tier
from nika.probes.network import (
    http_download_stats,
    median_float,
    median_throughput_bps,
    ping_stats,
)
from nika.traffic.workload import BULK_DOWNLOAD
from nika.utils.logger import system_logger
from nika.utils.polling import wait_until

__all__ = [
    "ReceiverResourceContention",
    "ReceiverResourceContentionParams",
    "SenderResourceContention",
    "SenderResourceContentionParams",
    "_RECOVER_THROUGHPUT_MIN_RATIO",
]


# ==================================================================
# Failure: sender resource contention. Ref. Dapper: Data Plane Performance Diagnosis of TCP
# ==================================================================


class SenderResourceContentionParams(BaseModel):
    """Parameters for injecting HTTP-server CPU resource contention."""

    host_name: str = Field(description="Target HTTP server host name.")
    duration: int = Field(
        default=3600,
        description="Task duration used in the catalog ID. Recovery ends contention.",
    )
    cpu_quota: float = Field(
        default=0.05,
        description="Docker CPU quota applied to the HTTP server (fractional CPUs).",
    )
    stress_cpus: int = Field(
        default=16,
        description="Number of CPU-bound archive workers competing inside the quota.",
    )
    client_host: str = Field(
        default="client_0",
        description="HTTP client used for baseline and injected probes.",
    )
    dst_ip: str = Field(
        default="10.0.1.2",
        description="IPv4 address of the HTTP server (ping target).",
    )
    small_url: str = Field(
        default="http://web0.pod0/small.bin",
        description="Small-object URL (should remain roughly healthy).",
    )
    large_url: str = Field(
        default="http://web0.pod0/large.bin",
        description="Large-object URL used for bulk-transfer measurement.",
    )
    baseline_trials: int = Field(
        default=3,
        description="Number of large-object trials for median throughput/time.",
    )


class SenderResourceContention(HostFailure):
    failure_domain = FailureDomain.ENDPOINT_APPLICATION
    symptom_probe = "custom"
    symptom_class = "degradation"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.endpoint_application import transport_probes as probes

        return CustomProbes(
            baseline=probes.sender_baseline, symptom=probes.sender_contention
        )

    dynamic_artifact = True
    root_cause_name = "sender_resource_contention"
    # A sender held to a 5% CPU quota still sends 50-70 kbit/s, so the path
    # must carry well above that for the transfer to fall to a fifth of it.
    minimum_path_rate_kbps = 1_000
    description = (
        "The host that sends the data (the serving end of a transfer) is "
        "CPU-starved, so it produces data slowly."
    )
    TAGS = ["http"]
    Params = SenderResourceContentionParams
    symptom_desc = (
        "The HTTP server has insufficient CPU capacity under competing workload. "
        "Large or sustained HTTP transfers become slower while the network path, "
        "routing, packet loss, and basic TCP connectivity remain healthy."
    )
    BENCHMARK_TARGETS = "canonical"
    # The slowdown shows in the downloads the starved server sends to its client.
    SYMPTOM_WORKLOAD = BULK_DOWNLOAD

    @classmethod
    def symptom_workload_target(cls, inject):
        return (inject.get("client_host") or "",)

    @classmethod
    def benchmark_inject_params(cls, ctx):
        # Prefer real HTTP servers over client pools that some scenarios label "web".
        web_pool = list(ctx.servers.get("web") or ctx.roles.get("web") or [])
        web_tier = ctx.net_env.web_tier_capability()
        target = (
            web_tier.sender_contention_target(ctx, web_pool)
            if web_tier is not None
            else None
        )
        if target is not None:
            return target
        host = prefer_named(web_pool, ctx.web0, ctx.host0)
        return {"host_name": host, "duration": "3600"}

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._original_nano_cpus: int | None = None
        self._injected_nano_cpus: int | None = None
        self._baseline_throughput_bps: float | None = None
        self._baseline_time_s: float | None = None
        self._baseline_rtt_ms: float | None = None
        self._baseline_loss_percent: float | None = None
        self._archive: dict[str, Any] | None = None

    def parse_params(
        self, params: BaseModel | dict[str, Any] | None = None, **overrides: Any
    ) -> SenderResourceContentionParams:
        parsed = super().parse_params(params, **overrides)
        assert isinstance(parsed, SenderResourceContentionParams)
        self._resolved_params = self._with_scenario_endpoints(parsed)
        return self._resolved_params

    def _with_scenario_endpoints(
        self, params: SenderResourceContentionParams
    ) -> SenderResourceContentionParams:
        """Fill client/URL defaults via the scenario's web tier when cases omit them."""
        web_tier = optional_web_tier(getattr(self, "net_env", None))
        if web_tier is None:
            return params
        return web_tier.fill_sender_endpoints(params)

    def _ensure_http_objects(self, params: SenderResourceContentionParams) -> None:
        """Create objects and run a CPU-sensitive HTTP server on the URL port."""
        host = params.host_name
        port = urlsplit(params.large_url).port or 80
        stage_http_objects(self.runtime, host, port)

    def _median_large_stats(
        self,
        params: SenderResourceContentionParams,
        *,
        max_time_sec: int,
    ) -> tuple[float | None, float | None]:
        throughputs: list[float] = []
        times: list[float] = []
        for _ in range(params.baseline_trials):
            stats = http_download_stats(
                self.runtime,
                params.client_host,
                params.large_url,
                max_time_sec=max_time_sec,
            )
            if stats.ok and stats.throughput_bps is not None and stats.time_total_s:
                throughputs.append(stats.throughput_bps)
                times.append(stats.time_total_s)
        return median_float(throughputs), median_float(times)

    def measure_fault_degradation(
        self, params: SenderResourceContentionParams
    ) -> tuple[float | None, float | None, int]:
        """Measure enough faulted traffic to prove the configured slowdown."""
        baseline_bps = self._baseline_throughput_bps
        baseline_time = self._baseline_time_s
        if not baseline_bps or not baseline_time:
            return None, None, 0

        max_time_sec = max(20, min(180, int(baseline_time * (_TIME_MIN_RATIO + 1)) + 1))
        throughputs: list[float] = []
        times: list[float] = []
        # A starved sender host can also drop the exec that runs curl; such an
        # attempt yields no measurement, so allow one more.
        for attempt in range(3):
            if attempt == 2 and throughputs:
                break
            stats = http_download_stats(
                self.runtime,
                params.client_host,
                params.large_url,
                max_time_sec=max_time_sec,
            )
            # A starved server may not send headers before the deadline; that
            # timeout is itself a measured slowdown.
            if stats.time_total_s is None:
                continue
            timed_out = stats.time_total_s >= max_time_sec
            if stats.throughput_bps is None and not timed_out:
                continue
            bps = stats.throughput_bps or (stats.size_bytes or 0) * 8.0 / max_time_sec
            throughputs.append(bps)
            times.append(stats.time_total_s)
            if (
                bps / baseline_bps <= _THROUGHPUT_MAX_RATIO
                or stats.time_total_s / baseline_time >= _TIME_MIN_RATIO
            ):
                break
        return median_float(throughputs), median_float(times), max_time_sec

    def inject_fault(self, params: SenderResourceContentionParams):
        if self._baseline_throughput_bps is None or self._baseline_time_s is None:
            self._ensure_http_objects(params)

            ping = ping_stats(
                self.runtime,
                params.client_host,
                params.dst_ip,
                count=10,
                interval_sec=0.2,
            )
            self._baseline_rtt_ms = ping.rtt_avg_ms
            self._baseline_loss_percent = ping.loss_percent

            bps, time_s = self._median_large_stats(params, max_time_sec=300)
            if bps is None or time_s is None:
                raise RuntimeError(
                    "sender_resource_contention baseline large HTTP measurement failed "
                    f"on {params.client_host} -> {params.large_url}"
                )
            self._baseline_throughput_bps = bps
            self._baseline_time_s = time_s
        else:
            bps = self._baseline_throughput_bps
            time_s = self._baseline_time_s

        # Stage the batch and verify the HTTP server while the node still has
        # CPU to spare; Docker updates the cgroup CPU quota in-place.
        if not any(
            cmd.startswith("python3") and _CPU_HTTP_SERVER in cmd
            for cmd in container_commands(self.runtime, params.host_name)
        ):
            self._ensure_http_objects(params)
        sender_workers = (
            min(_SENDER_MAX_ARCHIVE_WORKERS, params.stress_cpus)
            if float(params.cpu_quota) <= 0.10
            else params.stress_cpus
        )
        self._archive = _stage_archive_job(
            self.runtime, params.host_name, sender_workers
        )
        original = read_nano_cpus(self.runtime, params.host_name)
        self._original_nano_cpus = original

        applied_quota = float(params.cpu_quota)
        injected = cpu_quota_to_nano_cpus(applied_quota)
        set_nano_cpus(self.runtime, params.host_name, injected)
        self._injected_nano_cpus = injected

        _launch_archive_job(self.runtime, params.host_name)
        # Let CFS + the archive workers saturate before verify/symptom samples.
        deadline = time.time() + 30.0
        while time.time() < deadline:
            if _archive_job_running(container_commands(self.runtime, params.host_name)):
                break
            time.sleep(0.5)
        time.sleep(8.0)
        system_logger.info(
            "Injected sender_resource_contention on %s: "
            "cpu_quota=%.2f applied_quota=%.2f nano=%d workers=%d "
            "baseline_bps=%.0f baseline_time_s=%.3f rtt=%.2fms",
            params.host_name,
            params.cpu_quota,
            applied_quota,
            injected,
            sender_workers,
            bps,
            time_s,
            self._baseline_rtt_ms or -1.0,
        )

    def verify_fault(self, params: SenderResourceContentionParams) -> dict:
        """Verify the archive batch and CPU quota are injected (artifact gate)."""
        commands = container_commands(self.runtime, params.host_name)
        stress_running = _archive_driver_running(commands)
        cpu_http_running = any(
            cmd.startswith("python3") and _CPU_HTTP_SERVER in cmd for cmd in commands
        )
        current_nano = read_nano_cpus(self.runtime, params.host_name)
        expected_nano = self._injected_nano_cpus or cpu_quota_to_nano_cpus(
            float(params.cpu_quota)
        )
        quota_ok = current_nano == expected_nano
        verified = bool(stress_running and quota_ok and cpu_http_running)
        return build_verify_result(
            self,
            verified,
            {
                "host": params.host_name,
                "client_host": params.client_host,
                "workload_running": stress_running,
                "cpu_http_running": cpu_http_running,
                "nano_cpus": current_nano,
                "expected_nano_cpus": expected_nano,
                "quota_ok": quota_ok,
            },
        )

    def oracle_playbook(self, params: SenderResourceContentionParams) -> OraclePlaybook:
        server, client = params.host_name, params.client_host
        steps = [
            ping(
                client,
                params.dst_ip,
                f"Ping the server {server} from {client}: the path has no loss "
                "and normal latency.",
                count=5,
            ),
            _download_probe(
                client, params.small_url, "Fetch the small object from the server."
            ),
            _download_probe(
                client,
                params.large_url,
                "Fetch the large object: the bulk transfer the server sends.",
            ),
            shell(
                client,
                "cat /sys/fs/cgroup/cpu.max 2>&1; uptime",
                f"Check that the receiving client {client} has CPU to spare.",
            ),
            *_cpu_contention_steps(server, quota_evidence=True),
        ]
        return OraclePlaybook(
            finding=(
                f"The sending server {server} is CPU-starved: CPU-bound batch "
                "workers share its small CPU allowance, so it produces the "
                "response data slowly while the network path is healthy."
            ),
            steps=steps,
        )

    def recover_fault(self, params: SenderResourceContentionParams) -> dict:
        # Restore state lives in this Failure instance, never on the node.
        original = self._original_nano_cpus
        if original is None:
            return {
                "verified": False,
                "details": {"error": "original_nano_cpus_missing"},
            }

        # Give the node its CPU back first so the batch stops promptly.
        set_nano_cpus(self.runtime, params.host_name, original)
        _remove_archive_job(self.runtime, params.host_name, self._archive or {})
        deadline = time.monotonic() + 8.0
        while (
            stress_running := _archive_driver_running(
                container_commands(self.runtime, params.host_name)
            )
        ) and time.monotonic() < deadline:
            time.sleep(0.25)
        stress_gone = not stress_running
        restored_nano = read_nano_cpus(self.runtime, params.host_name)
        quota_restored = restored_nano == original

        restored_bps = None
        baseline_bps = self._baseline_throughput_bps
        restore_ratio = None
        perf_restored = True
        # Background sync traffic (such as llmd_lab dataset-sync or Clos
        # downloaders) stalled during starvation drains once CPU is restored,
        # so retry briefly before failing recovery on a transient low reading.
        for attempt in range(6):
            if attempt:
                time.sleep(5.0)
            restored_bps = median_throughput_bps(
                self.runtime,
                params.client_host,
                params.large_url,
                trials=params.baseline_trials,
                max_time_sec=300,
            )
            if not baseline_bps or restored_bps is None:
                break
            restore_ratio = restored_bps / baseline_bps
            perf_restored = restore_ratio >= _RECOVER_THROUGHPUT_MIN_RATIO
            if perf_restored:
                break

        stress_gone = stress_gone and not _archive_driver_running(
            container_commands(self.runtime, params.host_name)
        )
        ok = bool(stress_gone and quota_restored and perf_restored)
        system_logger.info(
            "recover_fault sender_resource_contention on %s: ok=%s "
            "nano=%d restore_ratio=%s",
            params.host_name,
            ok,
            restored_nano,
            restore_ratio,
        )
        return {
            "verified": ok,
            "details": {
                "host": params.host_name,
                "workload_gone": stress_gone,
                "restored_nano_cpus": restored_nano,
                "expected_nano_cpus": original,
                "quota_restored": quota_restored,
                "restored_throughput_bps": restored_bps,
                "baseline_throughput_bps": baseline_bps,
                "restore_ratio": restore_ratio,
                "perf_restored": perf_restored,
            },
        }


# ==================================================================
# Failure: receiver resource contention
# ==================================================================


class ReceiverResourceContentionParams(BaseModel):
    """Parameters for injecting a receiver resource contention fault."""

    host_name: str = Field(description="Target receiver host name.")
    duration: int = Field(
        default=3600,
        description="Task duration used in the catalog ID. Recovery ends contention.",
    )
    stress_cpus: int = Field(
        default=8,
        description="Number of CPU-bound archive workers on the receiver.",
    )
    archive_workers: int = Field(
        default=8,
        ge=2,
        le=16,
        description="Concurrent local gzip archive workers on scenarios with a managed archive catalog.",
    )
    peer_host: str = Field(
        default="web",
        description="HTTP server that sends a large object to the receiver.",
    )
    large_url: str = Field(
        default="",
        description="Large-object URL downloaded by the contended receiver.",
    )


# Recovery polls the receiver for the archive workers to exit, and retries the
# post-recovery throughput reading while the receiver drains its backlog.
_RECOVERY_WAIT_SEC = 10.0
_RECOVERY_RATIO_ATTEMPTS = 3
_RECOVERY_MIN_RATIO = 0.70


class ReceiverResourceContention(HostFailure):
    failure_domain = FailureDomain.ENDPOINT_APPLICATION
    symptom_probe = "custom"
    symptom_class = "degradation"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.endpoint_application import transport_probes as probes

        return CustomProbes(
            baseline=probes.receiver_baseline, symptom=probes.receiver_contention
        )

    dynamic_artifact = True
    root_cause_name = "receiver_resource_contention"
    description = (
        "The host that receives the data (the consuming end of a transfer) is "
        "CPU-starved, so it reads incoming data slowly."
    )
    TAGS = ["http"]

    Params = ReceiverResourceContentionParams
    # The slowdown shows in the downloads the starved receiver reads.
    SYMPTOM_WORKLOAD = BULK_DOWNLOAD
    # A starved receiver closes its window only when the path delivers faster
    # than it reads; a 1 Mbit/s RouterOS path is slower than such a reader.
    minimum_path_rate_kbps = 10_000

    @classmethod
    def symptom_workload_target(cls, inject):
        return (inject.get("host_name") or "",)

    @classmethod
    def benchmark_inject_params(cls, ctx):
        params = endpoint_target(ctx)
        params["duration"] = "3600"
        web_tier = ctx.net_env.web_tier_capability()
        if web_tier is not None:
            params = web_tier.receiver_contention_target(ctx, params)
        return params

    def _archive_catalog(self) -> ManagedArchiveCatalog | None:
        web_tier = optional_web_tier(getattr(self, "net_env", None))
        return web_tier.managed_archive_catalog if web_tier is not None else None

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._baseline_throughput_bps: float | None = None
        self._baseline_time_s: float | None = None
        self._large_url: str | None = None
        self._last_downloads: list[dict] = []
        self._control_baseline_bps: float | None = None
        self._archive_pid: int | None = None
        self._archive_config: str | None = None
        self._archive: dict[str, Any] | None = None

    def _archive_job(self, host: str, action: str) -> dict:
        output = self.runtime.exec(
            host, f"python3 /usr/local/bin/archive-job.py {action}", timeout=20
        ).strip()
        return json.loads(output)

    def _control_host(self, params: ReceiverResourceContentionParams) -> str:
        candidates = self.net_env.target_roles().get("hosts") or self.net_env.hosts
        return next(host for host in candidates if host != params.host_name)

    def _device_in_lab(self, name: str) -> bool:
        if not name:
            return False
        if name in set(self.net_env.hosts or []):
            return True
        if name in set(self.net_env.routers or []):
            return True
        servers = self.net_env.servers or {}
        for bucket in servers.values():
            if name in (bucket or []):
                return True
        return False

    def _resolve_peer_hosts(
        self, params: ReceiverResourceContentionParams
    ) -> list[str]:
        """HTTP servers that must hold the large object."""
        if self._device_in_lab(params.peer_host):
            return [params.peer_host]
        servers = self.net_env.servers or {}
        return [
            name
            for name in servers.get("web") or []
            if name != params.host_name and self._device_in_lab(name)
        ]

    def _resolve_large_url(self, params: ReceiverResourceContentionParams) -> str:
        if params.large_url:
            return params.large_url
        catalog = self._archive_catalog()
        if catalog is not None:
            return catalog.url
        from nika.net_env.net_env_pool import get_probe_path

        path = get_probe_path(self.scenario_name or "", net_env=self.net_env)
        if path is not None and path.http_url:
            parts = urlsplit(path.http_url)
            base = parts.path.rsplit("/", 1)[0]
            return f"{parts.scheme}://{parts.netloc}{base}/large.bin"
        peers = self._resolve_peer_hosts(params)
        peer = peers[0] if peers else params.peer_host
        peer_ip = ""
        try:
            peer_ip = self.runtime.get_host_ip(peer, with_prefix=False) or ""
        except Exception:  # noqa: BLE001 - fall back to host name if IP lookup fails
            peer_ip = ""
        if not peer_ip:
            peer_ip = peer
        return f"http://{peer_ip}/large.bin"

    def _ensure_peer_large_object(
        self, params: ReceiverResourceContentionParams
    ) -> str:
        url = self._resolve_large_url(params)
        if self._archive_catalog() is not None:
            # The scenario owns its repository, certificate trust, and payload.
            self._large_url = url
            return url
        for peer in self._resolve_peer_hosts(params):
            self.runtime.exec(
                peer,
                (
                    "mkdir -p /var/www/html /usr/share/nginx/html /tmp "
                    "2>/dev/null || true; "
                    "for d in /var/www /var/www/html /usr/share/nginx/html /tmp; do "
                    "  dd if=/dev/zero of=$d/large.bin bs=1M count=16 status=none "
                    "  2>/dev/null || true; "
                    "done; "
                    "curl -s -o /dev/null -w '%{http_code}' --max-time 3 "
                    "http://127.0.0.1/large.bin 2>/dev/null | grep -qE '200|206' "
                    "|| (pkill -f '[p]ython3 -m http.server 80' 2>/dev/null || true; "
                    " cd /var/www && nohup python3 -m http.server 80 </dev/null "
                    " >/dev/null 2>&1 & sleep 0.5)"
                ),
                timeout=60,
            )
        self._large_url = url
        return url

    def _median_large_stats(
        self,
        params: ReceiverResourceContentionParams,
        url: str,
        *,
        max_time_sec: int,
        trials: int = 3,
        host: str | None = None,
    ) -> tuple[float | None, float | None]:
        throughputs: list[float] = []
        times: list[float] = []
        self._last_downloads = []
        catalog = self._archive_catalog()
        host = host or params.host_name
        for _ in range(trials):
            stats = http_download_stats(
                self.runtime,
                host,
                url,
                max_time_sec=max_time_sec,
                output_path=catalog.output_path if catalog is not None else "/dev/null",
                compressed=catalog is not None,
            )
            sample = asdict(stats)
            self._last_downloads.append(sample)
            if catalog is not None:
                decoded = self.runtime.exec(
                    host, f"stat -c %s {catalog.output_path} 2>/dev/null"
                ).strip()
                sample["decoded_bytes"] = int(decoded) if decoded.isdigit() else None
                if (
                    not stats.ok
                    or stats.exit_code != 0
                    or sample["decoded_bytes"] != catalog.expected_bytes
                ):
                    return None, None
            if stats.ok and stats.throughput_bps is not None and stats.time_total_s:
                throughputs.append(stats.throughput_bps)
                times.append(stats.time_total_s)
        return median_float(throughputs), median_float(times)

    def inject_fault(self, params: ReceiverResourceContentionParams):
        managed = self._archive_catalog() is not None
        if managed:
            status = self._archive_job(params.host_name, "status")
            if status.get("pid"):
                raise RuntimeError("Archive job is already running on the receiver")
            self._archive_config = self.runtime.exec(
                params.host_name, "cat /etc/archive-job.json"
            )
        url = self._ensure_peer_large_object(params)
        bps, time_s = self._median_large_stats(params, url, max_time_sec=120)
        if bps is None or time_s is None:
            raise RuntimeError(
                "receiver_resource_contention baseline large HTTP measurement "
                f"failed on {params.host_name} -> {url}"
            )
        self._baseline_throughput_bps = bps
        self._baseline_time_s = time_s

        if managed:
            self._control_baseline_bps, _ = self._median_large_stats(
                params, url, max_time_sec=120, host=self._control_host(params)
            )
            if not self._control_baseline_bps:
                raise RuntimeError("Repository download failed on the control receiver")
            self.runtime.write_file(
                params.host_name,
                "/etc/archive-job.json",
                json.dumps({"workers": params.archive_workers}) + "\n",
            )
            self._archive_pid = self._archive_job(
                params.host_name, "start --duration 0"
            )["pid"]
            time.sleep(3)
            if not self.verify_fault(params)["verified"]:
                raise RuntimeError("Archive workers did not start on the receiver")
            return

        # Share one small CPU slice between the archive batch and the download.
        # A multi-core container lets the batch and curl run side by side,
        # so the transfer never slows down. llmd/k3s rejects NanoCPUs updates;
        # those nodes keep the workload-only path.
        self._archive = _stage_archive_job(
            self.runtime, params.host_name, params.stress_cpus
        )
        self._receiver_quota_applied = False
        try:
            self._original_nano_cpus = read_nano_cpus(self.runtime, params.host_name)
            set_nano_cpus(
                self.runtime,
                params.host_name,
                cpu_quota_to_nano_cpus(_RECEIVER_CPU_QUOTA),
            )
            self._receiver_quota_applied = True
        except Exception as exc:  # noqa: BLE001
            self._receiver_quota_applied = False
            system_logger.warning(
                "receiver_resource_contention could not cap %s (%s); archive "
                "workers run without a CPU quota",
                params.host_name,
                exc,
            )
        _launch_archive_job(self.runtime, params.host_name)
        deadline = time.time() + 30.0
        while time.time() < deadline:
            if _archive_job_running(container_commands(self.runtime, params.host_name)):
                break
            time.sleep(0.5)
        time.sleep(5.0)
        system_logger.info(
            "Injected TCP receiver resource contention on %s: "
            "workers=%d baseline_bps=%.0f url=%s",
            params.host_name,
            params.stress_cpus,
            bps,
            url,
        )

    def verify_fault(self, params: ReceiverResourceContentionParams) -> dict:
        """Verify the archive batch is running on the receiver."""
        if self._archive_catalog() is not None:
            status = self._archive_job(params.host_name, "status")
            return build_verify_result(
                self,
                bool(status.get("pid"))
                and status.get("active_workers", 0) > 0
                and status.get("workers") == params.archive_workers,
                {"host": params.host_name, **status},
            )
        running = _archive_driver_running(
            container_commands(self.runtime, params.host_name)
        )
        return build_verify_result(
            self, running, {"host": params.host_name, "workload_running": running}
        )

    def oracle_playbook(
        self, params: ReceiverResourceContentionParams
    ) -> OraclePlaybook:
        receiver = params.host_name
        url = self._resolve_large_url(params)
        steps = [
            _download_probe(receiver, url, f"Download the large object on {receiver}."),
            *_cpu_contention_steps(receiver, quota_evidence=False),
        ]
        peers = self._resolve_peer_hosts(params)
        if peers:
            steps.append(
                shell(
                    peers[0],
                    "cat /sys/fs/cgroup/cpu.max 2>&1; uptime",
                    f"Check that the sending server {peers[0]} has CPU to spare.",
                )
            )
        return OraclePlaybook(
            finding=(
                f"The receiving host {receiver} is CPU-starved by CPU-bound "
                "batch workers, so it reads incoming data slowly and its "
                "downloads crawl while the network path is healthy."
            ),
            steps=steps,
        )

    def recover_fault(self, params: ReceiverResourceContentionParams) -> dict:
        if self._archive_catalog() is not None:
            if self._archive_pid is None:
                return {"verified": False, "details": {"error": "no_owned_archive_job"}}
            stopped = self._archive_job(
                params.host_name, f"stop --pid {self._archive_pid}"
            ).get("stopped", False)
            self.runtime.write_file(
                params.host_name,
                "/etc/archive-job.json",
                self._archive_config or '{"workers": 1}\n',
            )
            # The receiver drains its backlog after the workers stop, so a
            # single slow reading right after recovery is retried.
            bps = time_s = ratio = None
            for _ in range(_RECOVERY_RATIO_ATTEMPTS):
                bps, time_s = self._median_large_stats(
                    params, self._resolve_large_url(params), max_time_sec=120
                )
                ratio = (
                    bps / self._baseline_throughput_bps
                    if (bps and self._baseline_throughput_bps)
                    else None
                )
                if ratio is not None and ratio >= _RECOVERY_MIN_RATIO:
                    break
            return {
                "verified": bool(
                    stopped and ratio is not None and ratio >= _RECOVERY_MIN_RATIO
                ),
                "details": {
                    "archive_stopped": stopped,
                    "throughput_bps": bps,
                    "time_s": time_s,
                    "restore_ratio": ratio,
                    "downloads": self._last_downloads,
                },
            }
        quota_restored = True
        quota_error = None
        if getattr(self, "_receiver_quota_applied", False):
            try:
                set_nano_cpus(
                    self.runtime,
                    params.host_name,
                    int(getattr(self, "_original_nano_cpus", 0) or 0),
                )
                quota_restored = read_nano_cpus(self.runtime, params.host_name) == int(
                    getattr(self, "_original_nano_cpus", 0) or 0
                )
            except Exception as exc:  # noqa: BLE001
                quota_restored = False
                quota_error = str(exc)
        _remove_archive_job(self.runtime, params.host_name, self._archive or {})
        gone = wait_until(
            lambda: (
                not _archive_driver_running(
                    container_commands(self.runtime, params.host_name)
                )
            ),
            _RECOVERY_WAIT_SEC,
            interval_s=0.5,
        )
        return {
            "verified": gone and quota_restored,
            "details": {
                "host": params.host_name,
                "workload_gone": gone,
                "quota_restored": quota_restored,
                "quota_error": quota_error,
            },
        }
