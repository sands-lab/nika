"""Sync client /etc/hosts with the llmd_lab Gateway MetalLB VIP."""

from __future__ import annotations

from nika.probes.exec import exec_or_empty
from nika.runtime.base import LabRuntime


def models_http_url(gateway_addr: str) -> str:
    if gateway_addr.startswith("200.0.0."):
        return f"http://{gateway_addr}/v1/models"
    return "http://llmd/v1/models"


def sync_llmd_client_hosts(
    runtime: LabRuntime, *, gateway_addr: str | None = None
) -> str | None:
    """Point client ``llmd`` at the live Gateway VIP; return the VIP when updated."""
    gateway_addr = (
        gateway_addr
        if gateway_addr is not None
        else exec_or_empty(
            runtime,
            "controller",
            "kubectl get gateway -n llm-d llm-d-gateway "
            "-o jsonpath={.status.addresses[0].value}",
            timeout=60,
        ).strip()
    )
    if not gateway_addr.startswith("200.0.0."):
        return None
    runtime.exec(
        "client",
        "grep -v '[[:space:]]llmd$' /etc/hosts > /tmp/hosts.new "
        f"&& echo '{gateway_addr} llmd' >> /tmp/hosts.new "
        "&& cat /tmp/hosts.new > /etc/hosts",
        timeout=15.0,
    )
    return gateway_addr
