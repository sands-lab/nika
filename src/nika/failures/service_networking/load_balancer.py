"""Software load-balancer overload via legitimate HTTP traffic surge."""

from __future__ import annotations

import re
import shlex
import statistics
import time
from typing import Any

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.support.ab_helpers import (
    AB_BINARY,
    AbSummary,
    ab_summary_to_dict,
    ab_worker_log_tail,
    count_ab_workers,
    ensure_ab,
    parse_ab_output,
    start_ab_workers,
    stop_ab_workers,
)
from nika.failures.support.benchmark_targets import choice, prefer_named
from nika.failures.support.cpu_quota_helpers import (
    NANOCPUS_PER_CPU,
    container_commands,
    cpu_quota_to_nano_cpus,
    read_nano_cpus,
    set_nano_cpus,
)
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    contains,
    shell,
)
from nika.probes.network import http_download_stats, median_float, ping_stats
from nika.utils.logger import system_logger
from nika.utils.polling import wait_until

_VIP_PING_HOST = "web99.local"

# Behavioral gates (fixed workload; not adaptive at runtime).
# Pinned LB under ab flood typically lands ~0.7 to 0.9 of quota; 0.80 was flaky.
_NGINX_CPU_MIN_RATIO = 0.65
# Bound LB capacity so the surge queues at the LB while the parallel web
# path remains responsive on small hosts. At 0.01 CPU the healthy VIP already
# queued one probe for a second, so the quota is not itself the fault.
_APPLIED_QUOTA_CAP = 0.03
# NGINX's own on-CPU time in nanoseconds (``/proc/<pid>/schedstat`` field 1).
# The container's CPU also counts telemetry exporters that fork per scrape.
_NGINX_CPU_NS = (
    "for p in $(pgrep -x nginx); do read run _ < /proc/$p/schedstat && echo $run; done"
)
_BASELINE_CPU_SAMPLES = 3
_BASELINE_CPU_GAP_SEC = 2.0
_BASELINE_DRAIN_SEC = 15.0
_BACKEND_LOCAL_URL = "http://127.0.0.1/small"
_MAX_LOSS_PERCENT = 5.0
# Recovery compares median latency through the VIP with the parallel web path
# probed in the same attempt. The backends serve one request at a time and
# business traffic fetches pages that take about a second, so a few probe
# requests can wait that long behind one on a healthy LB, and a short probe's
# p95 swings between milliseconds and a second. An overloaded LB queues every
# request and raises the median.
_RECOVER_VIP_MEDIAN_MAX_RATIO = 3.0
_RECOVER_VIP_MEDIAN_SLACK_MS = 100.0
_RECOVER_VIP_ATTEMPTS = 3


# Oracle gates: the VIP must be clearly slower than the parallel web path, and
# the LB must hold far more client connections than a browsing client opens.
_ORACLE_VIP_SLOWDOWN = 3.0
_ORACLE_LB_CONNECTIONS = 100
# A command inside the CPU-limited LB takes 15 to 60 s even on an idle host.
# Stay below the agents' default MCP read timeout of 120 s.
_ORACLE_LB_TIMEOUT_SEC = 110


def _timed_curl(label: str, url: str) -> str:
    return (
        "curl -s -o /dev/null -m 10 "
        f"-w '{label} %{{http_code}} %{{time_total}}\\n' {shlex.quote(url)}"
    )


def _vip_slower_than_control(output: str) -> bool:
    times: dict[str, list[float]] = {"vip": [], "control": []}
    for label, code, seconds in re.findall(
        r"^(vip|control) (\d{3}) ([0-9.]+)$", output, re.M
    ):
        # Count failed requests on either path at the client's 10 s timeout.
        times[label].append(float(seconds) if code == "200" else 10.0)
    if not times["vip"] or not times["control"]:
        return False
    vip = statistics.median(times["vip"])
    control = statistics.median(times["control"])
    return vip >= _ORACLE_VIP_SLOWDOWN * max(control, 0.01)


def _vip_recovered(vip: AbSummary, control: AbSummary) -> bool:
    """The VIP answers without errors and its median is close to the control's."""
    if vip.error_count or vip.p50_ms is None or control.p50_ms is None:
        return False
    limit = max(
        _RECOVER_VIP_MEDIAN_MAX_RATIO * control.p50_ms,
        control.p50_ms + _RECOVER_VIP_MEDIAN_SLACK_MS,
    )
    return vip.p50_ms <= limit


def _read_counters(path: str) -> str:
    """Print a kernel counter file with shell builtins, from one snapshot.

    Under the CPU quota, even spawning utilities competes with NGINX. A
    line-by-line ``read`` loop seeks back after every line, and procfs and
    cgroupfs regenerate the file on each seek, so later lines come from newer
    snapshots and start at the wrong byte once an earlier counter changes
    width. A single unbuffered ``read -d ''`` never seeks.
    """
    return f"IFS= read -r -d '' s < {path}; printf '%s' \"$s\""


def _cpu_throttled(output: str) -> bool:
    counts = [int(n) for n in re.findall(r"^nr_throttled (\d+)$", output, re.M)]
    periods = [int(n) for n in re.findall(r"^nr_periods (\d+)$", output, re.M)]
    if len(counts) < 2 or len(periods) < 2:
        return False
    # Most scheduling periods in the sample window hit the CPU limit.
    window = periods[-1] - periods[0]
    return window > 0 and (counts[-1] - counts[0]) >= 0.5 * window


class LoadBalancerOverloadParams(BaseModel):
    """Parameters for software LB capacity overload via HTTP surge."""

    host_name: str = Field(description="NGINX load balancer host name.")
    client_host: str = Field(
        description="Probe client host for VIP/control measurements."
    )
    vip_url: str = Field(
        default="http://web99.local/small",
        description="HTTP URL through the NGINX VIP (lightweight endpoint).",
    )
    control_url: str = Field(
        default="http://web0.local/small",
        description="Parallel farm web URL (not a VIP upstream).",
    )
    backend_url: str = Field(
        default="http://20.200.0.2/small",
        description="VIP upstream backend URL probed from the LB container.",
    )
    backend_probe_host: str = Field(
        default="load_balancer",
        description="Host that executes the direct-backend HTTP probe.",
    )
    backend_cpu_host: str = Field(
        default="backend_web_0",
        description="Backend host used for CPU saturation control checks.",
    )
    load_client_hosts: str = Field(
        default="pc_2_1_1_1",
        description="Comma-separated hosts that generate background VIP load.",
    )
    cpu_quota: float = Field(
        default=0.2,
        description="Fixed LB CPU capacity (fractional CPUs) for the whole experiment.",
    )
    concurrency: int = Field(
        default=200,
        description="ApacheBench concurrency per background load worker.",
    )
    load_workers: int = Field(
        default=4,
        description="Background ab worker processes per load client host.",
    )
    warmup_sec: float = Field(
        default=5.0,
        description="Seconds to wait after starting background load before probes.",
    )
    probe_requests: int = Field(
        default=60,
        description="Request count for independent ab probe runs.",
    )
    probe_concurrency: int = Field(
        default=4,
        description="Concurrency for independent ab probe runs.",
    )
    probe_timeout_sec: int = Field(
        default=60,
        description="Max wall time for a single ab probe invocation.",
    )
    cpu_sample_sec: float = Field(
        default=1.5,
        description="Interval for Docker container CPU sampling.",
    )
    duration_sec: int = Field(
        default=300,
        description="Reserved for future timed load; workers run until recover.",
    )


class LoadBalancerOverload(HostFailure):
    failure_domain = FailureDomain.SERVICE_NETWORKING
    symptom_probe = "custom"
    symptom_class = "degradation"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.service_networking import load_balancer_probes as probes

        return CustomProbes(baseline=probes.lb_baseline, symptom=probes.lb_overload)

    dynamic_artifact = True
    root_cause_name = "load_balancer_overload"
    description = "Software load balancer is overloaded by offered HTTP load."
    TAGS = ["load_balancer", "http"]
    required_scenario_capabilities = frozenset({"nginx_load_balancer"})
    Params = LoadBalancerOverloadParams
    symptom_desc = (
        "Legitimate HTTP traffic exceeds the software load balancer's processing "
        "capacity. Requests through the VIP show elevated tail latency or limited "
        "errors while NGINX CPU saturates; direct backend and parallel web paths, "
        "and the underlying network, remain healthy."
    )

    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        # Fixed capacity + HTTP surge on campus_lan NGINX VIP (web99.local).
        # Workload knobs are fixed for reproducibility (not searched at runtime).
        pc_pool = [h for h in ctx.host_pool if h.startswith("pc_")] or list(
            ctx.host_pool
        )
        probe_client = prefer_named(
            pc_pool, "pc_1_1_1_1", choice(ctx.rng, pc_pool, ctx.host0)
        )
        load_candidates = [h for h in pc_pool if h != probe_client]
        if not load_candidates:
            load_candidates = [probe_client]
        # One load client, distinct from the probe PC when possible.
        load_hosts = []
        for preferred in ("pc_2_1_1_1", "pc_3_1_1_1", "pc_1_2_1_1"):
            if preferred in load_candidates:
                load_hosts.append(preferred)
                break
        if not load_hosts and load_candidates:
            load_hosts = [load_candidates[0]]
        if not load_hosts:
            load_hosts = [probe_client]
        return {
            "host_name": ctx.lb0 if ctx.lb0 else "load_balancer",
            "client_host": probe_client,
            "load_client_hosts": ",".join(load_hosts),
            "vip_url": "http://web99.local/small",
            "control_url": "http://web0.local/small",
            "backend_url": "http://20.200.0.2/small",
            "backend_probe_host": "load_balancer",
            "backend_cpu_host": "backend_web_0",
            "cpu_quota": "0.2",
            "concurrency": "200",
            "load_workers": "4",
            "warmup_sec": "5",
            "probe_requests": "60",
            "probe_concurrency": "4",
            "duration_sec": "300",
        }

    def __init__(self, scenario_name: str | None = None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._original_nano_cpus: int | None = None
        self._pinned_nano_cpus: int | None = None
        self._baseline: dict[str, Any] | None = None
        self._load_hosts: list[str] = []

    def oracle_playbook(self, params: LoadBalancerOverloadParams) -> OraclePlaybook:
        lb, client = params.host_name, params.client_host
        cpu_stat = _read_counters("/sys/fs/cgroup/cpu.stat")
        return OraclePlaybook(
            finding=(
                f"The NGINX load balancer on {lb} is overloaded: a surge of client "
                "connections keeps it at its CPU limit, so requests through the VIP "
                "slow down while the backends and the parallel web path stay fast."
            ),
            steps=[
                shell(
                    client,
                    "for i in $(seq 5); do "
                    f"({_timed_curl('vip', params.vip_url)}) & "
                    f"({_timed_curl('control', params.control_url)}) & wait; done",
                    f"From {client}, time requests through the VIP ({params.vip_url}) "
                    f"and to the parallel web server ({params.control_url}).",
                    Check(
                        f"the VIP median is at least {_ORACLE_VIP_SLOWDOWN:g}x the "
                        "parallel web path's, counting a failed request at the "
                        "10 s timeout",
                        _vip_slower_than_control,
                    ),
                    evidence=True,
                    timeout=120,
                    attempts=3,
                ),
                shell(
                    params.backend_probe_host,
                    _timed_curl("backend", params.backend_url),
                    f"From {params.backend_probe_host}, request the VIP backend "
                    f"directly ({params.backend_url}).",
                    contains(r"^backend 200 ", "the backend answers 200"),
                    evidence=True,
                    timeout=_ORACLE_LB_TIMEOUT_SEC,
                    attempts=3,
                ),
                shell(
                    lb,
                    _read_counters("/proc/net/sockstat"),
                    f"Read the socket counters on {lb}; a CPU-starved LB cannot afford "
                    "a full connection listing.",
                    Check(
                        f"NGINX holds at least {_ORACLE_LB_CONNECTIONS} TCP sockets",
                        lambda o: (
                            bool(m := re.search(r"^TCP: inuse (\d+)", o, re.M))
                            and int(m.group(1)) >= _ORACLE_LB_CONNECTIONS
                        ),
                    ),
                    evidence=True,
                    timeout=_ORACLE_LB_TIMEOUT_SEC,
                    # Even a shell exec in the throttled LB can outlast one timeout.
                    attempts=6,
                    interval_sec=5,
                ),
                shell(
                    lb,
                    f"{cpu_stat}; sleep 3; {cpu_stat}",
                    f"Sample CPU use and throttling of {lb}.",
                    Check(
                        "the LB hits its CPU limit in most scheduling periods",
                        _cpu_throttled,
                    ),
                    evidence=True,
                    timeout=_ORACLE_LB_TIMEOUT_SEC,
                    attempts=6,
                    interval_sec=5,
                ),
            ],
        )

    def _parse_load_hosts(self, params: LoadBalancerOverloadParams) -> list[str]:
        hosts = [
            h.strip() for h in (params.load_client_hosts or "").split(",") if h.strip()
        ]
        if not hosts:
            hosts = [params.client_host]
        # One load client saturates the pinned LB; extra buildings also flood
        # the campus core and break the control-path isolation gate.
        return hosts[:1]

    def _run_ab(
        self,
        host: str,
        url: str,
        *,
        requests: int,
        concurrency: int,
        timeout_sec: int,
    ) -> AbSummary:
        quoted = shlex.quote(url)
        # No -k: short-lived HTTP/1.0 connections (Connection: close). Uses
        # the neutral `cache-warmer` hardlink (see ab_helpers.AB_BINARY) so
        # a `ps` snapshot during this probe reads the same as the
        # background workers, not the raw `ab` binary name.
        cmd = (
            f"{AB_BINARY} -n {int(requests)} -c {int(concurrency)} "
            f"-s {int(timeout_sec)} {quoted} 2>&1 || true"
        )
        raw = self.runtime.exec(host, cmd, timeout=timeout_sec + 30)
        return parse_ab_output(raw)

    def _sample_container_cpu_percent(
        self, host: str, *, sample_sec: float
    ) -> float | None:
        """Return container CPU usage as percent of one host CPU (Docker formula)."""
        try:
            container = self.runtime.get_container(host)
            s1 = container.stats(stream=False)
            time.sleep(max(0.2, sample_sec))
            s2 = container.stats(stream=False)
        except Exception as exc:  # noqa: BLE001 - CPU sampling is best effort
            self.logger.debug(f"Cannot sample CPU usage for {host}: {exc}")
            return None
        if not isinstance(s1, dict) or not isinstance(s2, dict):
            return None

        def _total(stats: dict) -> int:
            return int(
                (stats.get("cpu_stats") or {}).get("cpu_usage", {}).get("total_usage")
                or 0
            )

        def _system(stats: dict) -> int:
            return int((stats.get("cpu_stats") or {}).get("system_cpu_usage") or 0)

        def _online(stats: dict) -> int:
            cpu = stats.get("cpu_stats") or {}
            online = cpu.get("online_cpus")
            if online:
                return int(online)
            percpu = (cpu.get("cpu_usage") or {}).get("percpu_usage") or []
            return max(1, len(percpu))

        cpu_delta = _total(s2) - _total(s1)
        system_delta = _system(s2) - _system(s1)
        if cpu_delta <= 0 or system_delta <= 0:
            return 0.0
        return (cpu_delta / system_delta) * _online(s2) * 100.0

    def _applied_quota(self, params: LoadBalancerOverloadParams) -> float:
        return min(float(params.cpu_quota), _APPLIED_QUOTA_CAP)

    def _cpu_ratio_of_quota(
        self, host: str, *, quota_cpus: float, sample_sec: float
    ) -> float | None:
        """Fraction of the container's CPU quota currently used (1.0 = saturated)."""
        if quota_cpus <= 0:
            return None
        pct = self._sample_container_cpu_percent(host, sample_sec=sample_sec)
        if pct is None:
            return None
        return (pct / 100.0) / float(quota_cpus)

    def _nginx_cpu_ns(self, host: str) -> int | None:
        try:
            output = self.runtime.exec(host, _NGINX_CPU_NS, timeout=30)
        except Exception:  # noqa: BLE001 - an unread sample is not a measured zero
            return None
        values = [int(v) for v in (output or "").split() if v.isdigit()]
        return sum(values) if values else None

    def _nginx_ratio_of_quota(
        self, host: str, *, quota_cpus: float, sample_sec: float
    ) -> float | None:
        """Fraction of the quota NGINX's own processes used (1.0 = saturated)."""
        start, t0 = self._nginx_cpu_ns(host), time.monotonic()
        time.sleep(max(0.2, sample_sec))
        end, t1 = self._nginx_cpu_ns(host), time.monotonic()
        if start is None or end is None or end < start or quota_cpus <= 0:
            return None  # A worker restart between reads is not a measurement.
        return (end - start) / 1e9 / (t1 - t0) / quota_cpus

    def _baseline_nginx_ratio(self, params: LoadBalancerOverloadParams) -> float | None:
        """Median NGINX CPU share once the client's baseline probes have drained."""
        wait_until(
            lambda: self._worker_counts([params.client_host])[1] == 0,
            _BASELINE_DRAIN_SEC,
            interval_s=0.5,
        )
        samples = []
        for index in range(_BASELINE_CPU_SAMPLES):
            if index:
                time.sleep(_BASELINE_CPU_GAP_SEC)
            ratio = self._nginx_ratio_of_quota(
                params.host_name,
                quota_cpus=self._applied_quota(params),
                sample_sec=params.cpu_sample_sec,
            )
            if ratio is not None:
                samples.append(ratio)
        return median_float(samples)

    def _nginx_running(self, host: str) -> bool:
        # Read the process list from the host; it costs no CPU in the LB.
        return any(
            re.match(r"(\S*/)?nginx(:|\s|$)", cmd)
            for cmd in container_commands(self.runtime, host)
        )

    def _active_connections(self, host: str) -> int | None:
        # The VIP listens on IPv4 only. Read its table in the LB namespace
        # and parse it here so the throttled LB need not run ss or wc.
        try:
            output = self.runtime.exec(
                host, _read_counters("/proc/net/tcp"), timeout=30
            )
        except Exception:  # noqa: BLE001 - an unavailable sample is not a measured zero
            return None
        lines = (output or "").splitlines()
        if not lines or lines[0].split()[:4] != [
            "sl",
            "local_address",
            "rem_address",
            "st",
        ]:
            return None
        count = 0
        for line in lines[1:]:
            match = re.match(
                r"^\s*\d+:\s+[0-9A-F]{8}:([0-9A-F]{4})\s+"
                r"[0-9A-F]{8}:[0-9A-F]{4}\s+([0-9A-F]{2})\b",
                line,
                re.I,
            )
            if not match:
                return None
            if match.groups() == ("0050", "01"):
                count += 1
        return count

    def _worker_counts(self, load_hosts: list[str]) -> tuple[int, int]:
        workers = 0
        ab_procs = 0
        for host in load_hosts:
            host_workers, host_ab, _ = count_ab_workers(self.runtime, host)
            workers += host_workers
            ab_procs += host_ab
        return workers, ab_procs

    def _stop_background_load(self, load_hosts: list[str]) -> None:
        for host in load_hosts:
            stop_ab_workers(self.runtime, host)

    def _start_background_load(
        self, params: LoadBalancerOverloadParams, load_hosts: list[str]
    ) -> None:
        for host in load_hosts:
            ensure_ab(self.runtime, host)
            start_ab_workers(
                self.runtime,
                host,
                params.vip_url,
                workers=params.load_workers,
                concurrency=params.concurrency,
            )

        expected_workers = len(load_hosts) * params.load_workers
        deadline = time.monotonic() + 15.0
        workers = ab_procs = 0
        while time.monotonic() < deadline:
            time.sleep(0.5)
            workers, ab_procs = self._worker_counts(load_hosts)
            if workers >= expected_workers and ab_procs >= 1:
                break
        if workers < expected_workers or ab_procs < 1:
            logs = [ab_worker_log_tail(self.runtime, host) for host in load_hosts]
            raise RuntimeError(
                "load_balancer_overload background traffic did not become ready: "
                f"workers={workers}/{expected_workers} ab={ab_procs} logs={logs!r}"
            )

    def _collect_baseline(self, params: LoadBalancerOverloadParams) -> dict[str, Any]:
        # Sample steady-state CPU first, before baseline probes touch the LB.
        lb_cpu = self._cpu_ratio_of_quota(
            params.host_name,
            quota_cpus=self._applied_quota(params),
            sample_sec=params.cpu_sample_sec,
        )
        backend_cpu = self._cpu_ratio_of_quota(
            params.backend_cpu_host,
            quota_cpus=0.5,
            sample_sec=params.cpu_sample_sec,
        )
        ensure_ab(self.runtime, params.client_host)

        vip = self._run_ab(
            params.client_host,
            params.vip_url,
            requests=params.probe_requests,
            concurrency=params.probe_concurrency,
            timeout_sec=params.probe_timeout_sec,
        )
        control = self._run_ab(
            params.client_host,
            params.control_url,
            requests=params.probe_requests,
            concurrency=params.probe_concurrency,
            timeout_sec=params.probe_timeout_sec,
        )
        backend_from_lb = http_download_stats(
            self.runtime,
            params.backend_probe_host,
            params.backend_url,
            max_time_sec=min(30, params.probe_timeout_sec),
            connect_timeout_sec=5,
        )
        # Latency control must not run on the saturated LB; probe the backend
        # application locally so we isolate LB CPU from backend service time.
        backend_local = http_download_stats(
            self.runtime,
            params.backend_cpu_host,
            _BACKEND_LOCAL_URL,
            max_time_sec=min(30, params.probe_timeout_sec),
            connect_timeout_sec=5,
        )
        ping = ping_stats(
            self.runtime,
            params.client_host,
            _VIP_PING_HOST,
            count=10,
            interval_sec=0.2,
        )

        if (
            vip.p95_ms is None
            or vip.complete_requests is None
            or vip.complete_requests < 1
        ):
            raise RuntimeError(
                f"load_balancer_overload VIP baseline probe failed: {vip.raw[-800:]!r}"
            )
        if control.p95_ms is None:
            raise RuntimeError(
                f"load_balancer_overload control baseline probe failed: {control.raw[-800:]!r}"
            )
        if not backend_from_lb.ok:
            raise RuntimeError(
                "load_balancer_overload backend-from-LB baseline probe failed: "
                f"{backend_from_lb.raw!r}"
            )
        if not backend_local.ok:
            raise RuntimeError(
                "load_balancer_overload backend-local baseline probe failed: "
                f"{backend_local.raw!r}"
            )
        nginx_cpu = self._baseline_nginx_ratio(params)
        if nginx_cpu is not None and nginx_cpu >= _NGINX_CPU_MIN_RATIO:
            raise RuntimeError(
                "load_balancer_overload baseline NGINX already saturated: "
                f"nginx_cpu_ratio={nginx_cpu}, container_cpu_ratio={lb_cpu}"
            )

        return {
            "vip": ab_summary_to_dict(vip),
            "control": ab_summary_to_dict(control),
            "backend_from_lb_ok": backend_from_lb.ok,
            "backend_from_lb_time_s": backend_from_lb.time_total_s,
            "backend_local_ok": backend_local.ok,
            "backend_local_time_s": backend_local.time_total_s,
            "ping_rtt_ms": ping.rtt_avg_ms,
            "ping_loss_percent": ping.loss_percent,
            "lb_cpu_ratio": lb_cpu,
            "nginx_cpu_ratio": nginx_cpu,
            "backend_cpu_ratio": backend_cpu,
            "nginx_running": self._nginx_running(params.host_name),
            "active_connections": self._active_connections(params.host_name),
        }

    def inject_fault(self, params: LoadBalancerOverloadParams):
        load_hosts = self._parse_load_hosts(params)
        self._load_hosts = load_hosts

        if not self._nginx_running(params.host_name):
            raise RuntimeError(f"nginx is not running on {params.host_name}")

        original = read_nano_cpus(self.runtime, params.host_name)
        self._original_nano_cpus = original

        pinned = cpu_quota_to_nano_cpus(self._applied_quota(params))
        set_nano_cpus(self.runtime, params.host_name, pinned)
        self._pinned_nano_cpus = pinned

        # Capacity pin must settle before baseline (quota is not the fault).
        time.sleep(0.5)
        self._baseline = self._collect_baseline(params)

        self._start_background_load(params, load_hosts)
        time.sleep(max(0.5, params.warmup_sec))

        system_logger.info(
            "Injected load_balancer_overload on %s: cpu_quota=%.2f nano=%d "
            "concurrency=%d workers=%d hosts=%s vip_baseline_p95=%s",
            params.host_name,
            params.cpu_quota,
            pinned,
            params.concurrency,
            params.load_workers,
            load_hosts,
            (self._baseline.get("vip") or {}).get("p95_ms"),
        )

    def verify_fault(self, params: LoadBalancerOverloadParams) -> dict:
        """Verify load generators and CPU pin are injected (artifact gate)."""
        load_hosts = self._load_hosts or self._parse_load_hosts(params)
        expected_workers = len(load_hosts) * params.load_workers
        workers, ab_procs = self._worker_counts(load_hosts)
        load_running = workers >= max(1, expected_workers // 2) and ab_procs >= 1

        nginx_running = self._nginx_running(params.host_name)
        current_nano = read_nano_cpus(self.runtime, params.host_name)
        expected_nano = self._pinned_nano_cpus or cpu_quota_to_nano_cpus(
            params.cpu_quota
        )
        capacity_ok = current_nano == expected_nano
        verified = bool(load_running and capacity_ok and nginx_running)
        return build_verify_result(
            self,
            verified,
            {
                "host": params.host_name,
                "client_host": params.client_host,
                "load_hosts": load_hosts,
                "load_running": load_running,
                "workers": workers,
                "ab_processes": ab_procs,
                "nano_cpus": current_nano,
                "expected_nano_cpus": expected_nano,
                "capacity_ok": capacity_ok,
                "nginx_running": nginx_running,
                "active_connections": self._active_connections(params.host_name),
            },
        )

    def recover_fault(self, params: LoadBalancerOverloadParams) -> dict:
        load_hosts = self._load_hosts or self._parse_load_hosts(params)
        self._stop_background_load(load_hosts)

        # Restore capacity before checking workers so queued requests can drain
        # while the load generators finish exiting.
        original = self._original_nano_cpus
        quota_restored = True
        restored_nano = read_nano_cpus(self.runtime, params.host_name)
        if original is not None:
            set_nano_cpus(self.runtime, params.host_name, original)
            restored_nano = read_nano_cpus(self.runtime, params.host_name)
            quota_restored = restored_nano == original

        # pkill only signals; a throttled client reaps its workers later.
        counts = {"workers": -1, "ab": -1}

        def load_stopped() -> bool:
            counts["workers"], counts["ab"] = self._worker_counts(load_hosts)
            return counts["workers"] == 0 and counts["ab"] == 0

        load_gone = wait_until(load_stopped, 15, interval_s=0.5)
        workers, ab_procs = counts["workers"], counts["ab"]

        attempts: list[dict[str, Any]] = []
        vip: AbSummary | None = None
        control: AbSummary | None = None
        vip_recovered = False
        # Requests queued during the surge can still be draining at first.
        for _ in range(_RECOVER_VIP_ATTEMPTS):
            if attempts:
                time.sleep(2.0)
            vip = self._run_ab(
                params.client_host,
                params.vip_url,
                requests=params.probe_requests,
                concurrency=params.probe_concurrency,
                timeout_sec=params.probe_timeout_sec,
            )
            control = self._run_ab(
                params.client_host,
                params.control_url,
                requests=params.probe_requests,
                concurrency=params.probe_concurrency,
                timeout_sec=params.probe_timeout_sec,
            )
            vip_recovered = _vip_recovered(vip, control)
            attempts.append(
                {
                    "vip_p50_ms": vip.p50_ms,
                    "vip_p95_ms": vip.p95_ms,
                    "vip_errors": vip.error_count,
                    "control_p50_ms": control.p50_ms,
                    "recovered": vip_recovered,
                }
            )
            if vip_recovered:
                break

        if vip is None or control is None:
            raise RuntimeError("LoadBalancerOverload recovery ran no VIP probes.")

        recover_quota = params.cpu_quota
        if original and original > 0:
            recover_quota = original / NANOCPUS_PER_CPU
        lb_cpu = self._cpu_ratio_of_quota(
            params.host_name,
            quota_cpus=recover_quota,
            sample_sec=params.cpu_sample_sec,
        )

        cpu_recovered = lb_cpu is None or lb_cpu < _NGINX_CPU_MIN_RATIO
        nginx_running = self._nginx_running(params.host_name)
        control_ok = control.p95_ms is not None and control.error_count == 0

        ok = bool(
            load_gone
            and quota_restored
            and vip_recovered
            and cpu_recovered
            and nginx_running
            and control_ok
        )
        system_logger.info(
            "recover_fault load_balancer_overload on %s: ok=%s vip_attempts=%s "
            "lb_cpu=%s load_gone=%s",
            params.host_name,
            ok,
            attempts,
            lb_cpu,
            load_gone,
        )
        return {
            "verified": ok,
            "details": {
                "host": params.host_name,
                "load_gone": load_gone,
                "workers": workers,
                "ab_processes": ab_procs,
                "restored_nano_cpus": restored_nano,
                "expected_nano_cpus": original,
                "quota_restored": quota_restored,
                "nginx_running": nginx_running,
                "vip": ab_summary_to_dict(vip),
                "control": ab_summary_to_dict(control),
                "vip_attempts": attempts,
                "vip_recovered": vip_recovered,
                "lb_cpu_ratio": lb_cpu,
                "cpu_recovered": cpu_recovered,
                "control_ok": control_ok,
            },
        }
