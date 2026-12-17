"""Sync client /etc/hosts with the k8s_lab ingress-nginx MetalLB VIP."""

from __future__ import annotations

from nika.probes.exec import exec_or_empty
from nika.runtime.base import LabRuntime


def word_app_http_url(ingress_ip: str) -> str:
    # Ingress rules match host datacenter.com; curl by VIP IP alone returns 404.
    del ingress_ip  # VIP is synced into client /etc/hosts before probing.
    return "http://datacenter.com/word"


def weather_app_http_url(ingress_ip: str) -> str:
    del ingress_ip
    # App returns non-200 without a location query (see k8s_lab verify E2E).
    return "http://datacenter.com/weather?location=London"


def sync_k8s_client_hosts(
    runtime: LabRuntime, *, ingress_ip: str | None = None
) -> str | None:
    """Point client ``datacenter.com`` at the ingress VIP; return the VIP when updated."""
    ingress_ip = (
        ingress_ip
        if ingress_ip is not None
        else exec_or_empty(
            runtime,
            "controller",
            "kubectl get svc -n ingress-nginx ingress-nginx-controller "
            "-o jsonpath={.status.loadBalancer.ingress[0].ip}",
            timeout=60,
        ).strip()
    )
    if not ingress_ip.startswith("101."):
        return None
    runtime.exec(
        "client",
        "grep -v datacenter.com /etc/hosts > /tmp/hosts.new "
        f"&& echo '{ingress_ip} datacenter.com' >> /tmp/hosts.new "
        "&& cat /tmp/hosts.new > /etc/hosts",
        timeout=15.0,
    )
    return ingress_ip
