import re
import shlex
from statistics import median

from pydantic import BaseModel, Field

from nika.failures.addressing_neighbor_naming.dns import (
    _parse_web_url,
    answer_ip,
    fast_answer,
)
from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.support.benchmark_targets import choice_interface
from nika.failures.support.dns import dns_host_for_domain
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    numbers_after,
    shell,
)
from nika.failures.support.recovery import checked_exec
from nika.utils.polling import wait_until

_VIEW_CONFIG = "/etc/bind/named-views.conf"
_UNIT_DIR = "/etc/systemd/system/named.service.d"
_UNIT_OVERRIDE = f"{_UNIT_DIR}/views.conf"


def _resolver_config(config: str, retry_ms: int) -> str:
    """Serve recursive requests and their iterative fallback in separate BIND views."""
    zones = list(re.finditer(r'^\s*zone\s+("[^"]+")', config, flags=re.MULTILINE))
    if not zones:
        raise ValueError("Expected authoritative zones in the DNS configuration")
    start = zones[0].start()
    forward_zones = "\n".join(
        f"    zone {zone[1]} {{ type forward; forward first; forwarders {{ 192.0.2.53; }}; }};"
        for zone in zones
    )
    return f"""{config[:start]}
view "resolver" {{
    match-recursive-only yes;
    recursion yes;
    allow-recursion {{ any; }};
    dnssec-validation no;
    max-cache-ttl 0;
    max-ncache-ttl 0;
    resolver-retry-interval {retry_ms};
    zone "." {{ type static-stub; server-addresses {{ 127.0.0.1; }}; }};
{forward_zones}
}};
view "authority" {{
{config[start:]}
}};
"""


class DNSLookupLatencyParams(BaseModel):
    """Parameters for injecting a DNS lookup latency fault."""

    host_name: str = Field(description="Target DNS server host name.")
    intf_name: str = Field(
        default="eth0",
        description="Resolver interface used in the task ID. Response delay applies to the DNS service.",
    )
    delay_ms: int = Field(
        default=1000,
        gt=0,
        le=2000,
        description="BIND base retry interval in milliseconds.",
    )

    @property
    def slow_threshold_ms(self) -> float:
        return max(500.0, self.delay_ms / 2)


class DNSLookupLatency(HostFailure):
    failure_domain = FailureDomain.ADDRESSING_NEIGHBOR_NAMING
    symptom_probe = "custom"
    symptom_class = "latency"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.support import dns_probes as probes

        return CustomProbes(
            baseline=probes.dns_baseline, symptom=probes.dns_lookup_slow
        )

    root_cause_name = "dns_lookup_latency"
    description = "DNS lookups are abnormally slow."
    symptom_desc = "Users experience high latency when accessing web services."
    TAGS = ["dns", "http"]

    Params = DNSLookupLatencyParams

    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        # The service inventory names the authoritative resolver.
        dns_target = ctx.dns0
        return {
            "host_name": dns_target,
            "intf_name": choice_interface(
                ctx.rng, ctx.net_env, dns_target, ctx.backend
            ),
            "delay_ms": "1000",
        }

    def __init__(self, scenario_name: str | None = None, **kwargs):
        super().__init__(scenario_name, **kwargs)

    def inject_fault(self, params: DNSLookupLatencyParams):
        host = params.host_name
        config = checked_exec(self.runtime, host, "cat /etc/bind/named.conf")
        resolver_config = _resolver_config(config, params.delay_ms)
        try:
            self.runtime.write_file(host, _VIEW_CONFIG, resolver_config)
            checked_exec(
                self.runtime,
                host,
                f"named-checkconf -z {_VIEW_CONFIG} && mkdir -p {_UNIT_DIR}",
            )
            self.runtime.write_file(
                host,
                _UNIT_OVERRIDE,
                f"[Service]\nExecStart=\nExecStart=/usr/sbin/named -f $OPTIONS -c {_VIEW_CONFIG}\n",
            )
            checked_exec(
                self.runtime, host, "systemctl daemon-reload && systemctl restart named"
            )
        except Exception:
            self.recover_fault(params)
            raise

    def _measure(self, params, *, slow):
        name = self._query_name(params.host_name)
        query = f"dig +time=5 +tries=1 @127.0.0.1 {shlex.quote(name)}"
        authority = answer_ip(
            self.runtime.exec(params.host_name, query + " +norecurse"), name
        )
        # Concurrent clients can share a pending recursive lookup.
        samples = [
            self.runtime.exec(params.host_name, query, timeout=7)
            for _ in range(3 if slow else 1)
        ]
        times = [t for output in samples for t in numbers_after("Query time:", output)]
        latency = median(times) if len(times) == len(samples) else None
        ok = bool(
            authority
            and all(answer_ip(output, name) == authority for output in samples)
            and latency is not None
            and ((latency >= params.slow_threshold_ms) == slow)
        )
        return build_verify_result(
            self,
            ok,
            {
                "host": params.host_name,
                "query": name,
                "answer": authority,
                "latency_ms": latency,
                "samples_ms": times,
            },
        )

    def verify_fault(self, params: DNSLookupLatencyParams) -> dict:
        return self._measure(params, slow=True)

    def recover_fault(self, params: DNSLookupLatencyParams) -> dict:
        host = params.host_name
        checked_exec(
            self.runtime,
            host,
            f"rm -f {_UNIT_OVERRIDE} {_VIEW_CONFIG} && "
            "systemctl daemon-reload && systemctl restart named",
        )
        last: dict = {}

        def fast_again() -> bool:
            last["result"] = self._measure(params, slow=False)
            return bool(last["result"].get("verified"))

        # A restarted named answers slowly until it has loaded its zones.
        wait_until(fast_again, 30, interval_s=2)
        return last.get("result") or self._measure(params, slow=False)

    def _query_name(self, dns: str) -> str:
        for name in getattr(self.net_env, "dns_records", {}):
            if dns_host_for_domain(self.net_env, name.partition(".")[2]) == dns:
                return name
        return next(
            (
                f"{site}.{domain}"
                for site, domain in map(
                    _parse_web_url, getattr(self.net_env, "web_urls", None) or []
                )
                if dns_host_for_domain(self.net_env, domain) == dns
            ),
            "web0.local",
        )

    def oracle_playbook(self, params: DNSLookupLatencyParams) -> OraclePlaybook:
        dns = params.host_name
        name = self._query_name(dns)
        client = next((host for host in self.net_env.hosts or [] if host != dns), dns)
        slow_ms = params.slow_threshold_ms

        def probes(server: str = "") -> str:
            query = f"dig +time=5 +tries=1 {server} {shlex.quote(name)}"
            return (
                f"{{ {query} +norecurse; for probe in 1 2 3; do {query}; done; }} "
                "| grep -E 'status:|IN\\s+A|Query time|SERVER'"
            )

        def slow_answer(output: str) -> bool:
            replies = output.split(";; ->>HEADER<<-")[1:]
            if len(replies) != 4 or not fast_answer(name, slow_ms)(replies[0]):
                return False
            authority = answer_ip(replies[0], name)
            times = numbers_after("Query time:", "".join(replies[1:]))
            return (
                len(times) == 3
                and all(answer_ip(reply, name) == authority for reply in replies[1:])
                and median(times) >= slow_ms
            )

        return OraclePlaybook(
            finding=(
                f"The resolver on {dns} waits for an unavailable forwarder before "
                "obtaining the correct record from its local authoritative zone."
            ),
            steps=[
                shell(
                    client,
                    "grep -E '^nameserver' /etc/resolv.conf; " + probes(),
                    f"Time three lookups of {name} from {client} through its resolver.",
                    Check(
                        "Recursive lookups match the fast authoritative answer "
                        f"and their median takes at least {slow_ms:.0f} ms.",
                        slow_answer,
                    ),
                    evidence=True,
                    attempts=2,
                ),
                shell(
                    dns,
                    probes("@127.0.0.1"),
                    f"Time three lookups on {dns} over loopback.",
                    Check(
                        "The DNS service returns the correct answer slowly over loopback.",
                        slow_answer,
                    ),
                    evidence=True,
                    attempts=3,
                ),
                shell(
                    client,
                    """ping -n -c 3 -W 1 "$(awk '/^nameserver / {print $2; exit}' /etc/resolv.conf)" """,
                    "Compare direct-IP round-trip time to the DNS response time.",
                    Check(
                        "ICMP to the resolver returns faster than the DNS lookup.",
                        lambda output: any(
                            float(ms) < slow_ms
                            for ms in re.findall(r"time=([\d.]+) ms", output)
                        ),
                    ),
                    evidence=True,
                ),
                shell(
                    dns,
                    f"dig +norecurse +time=3 +tries=1 @127.0.0.1 {shlex.quote(name)}",
                    "Compare the recursive lookup with a direct authoritative query.",
                    fast_answer(name, slow_ms),
                    evidence=True,
                ),
                shell(
                    dns,
                    f"named-checkconf -p {_VIEW_CONFIG}",
                    "Inspect the resolver's forwarding policy and local authority.",
                ),
            ],
        )
