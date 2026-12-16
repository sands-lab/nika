"""Live contract for link faults on Kathara bridges."""

from __future__ import annotations

import json
import statistics
import time
from uuid import uuid4

import pytest

from nika.failures.link_interface.link import _link_peer
from nika.net_env.net_env_pool import get_net_env_instance
from nika.runtime.kathara.runtime import KatharaRuntime
from nika.runtime.shared.host_tc import HostTcController
from tests.support.prerequisites import docker_available

pytestmark = pytest.mark.integration


def _wait_for_dhcp_host(runtime: KatharaRuntime, host: str, intf: str = "eth0") -> None:
    """Wait until a DHCP client has a global address and default route."""
    for _ in range(60):
        addr = runtime.exec(
            host, f"ip -4 -o addr show dev {intf} scope global 2>/dev/null || true"
        ).strip()
        route = runtime.exec(host, "ip route show default 2>/dev/null || true").strip()
        if addr and route:
            return
        time.sleep(2)
    raise AssertionError(f"{host}:{intf} did not obtain DHCP configuration")


def _throughput(runtime: KatharaRuntime, *, reverse: bool) -> float:
    rates = []
    for _ in range(2):
        runtime.exec("router2", "timeout 15 iperf3 -s -1 -p 42001 >/dev/null 2>&1 &")
        command = "iperf3 -c 193.10.11.2 -p 42001 -t 2 -J" + (" -R" if reverse else "")
        for _attempt in range(5):
            result = json.loads(runtime.exec("router1", command, timeout=10))
            if "error" not in result:
                break
            time.sleep(0.2)
        assert "error" not in result, result
        rates.append(result["end"]["sum_received"]["bits_per_second"])
    return statistics.median(rates)


@pytest.mark.skipif(not docker_available(), reason="Docker required for Kathara")
def test_link_faults_preserve_interfaces_and_recover() -> None:
    env = get_net_env_instance("simple_bgp", lab_name=f"test_bridge_{uuid4().hex[:10]}")
    runtime = KatharaRuntime(env)
    try:
        assert runtime.deploy()
        controller = HostTcController(runtime)
        near = controller.peer_name("router1", "eth0")
        far = controller.egress_dev("router1", "eth0")
        assert near != far == controller.peer_name("router2", "eth0")
        redirects = (
            controller.ingress_redirect(near),
            controller.ingress_redirect(far),
        )
        assert redirects in ((far, near), (None, None))
        before = json.loads(runtime.exec("router1", "ip -j -s link show dev eth0"))[0]
        assert "tx-checksumming: off" in runtime.exec("router1", "ethtool -k eth0")
        native_rates = [
            _throughput(runtime, reverse=reverse) for reverse in (False, True)
        ]
        assert ", 0% packet loss" in runtime.exec(
            "router1", "ping -c 2 -W 2 193.10.11.2"
        )
        assert "lladdr" in runtime.exec("router1", "ip neigh show 193.10.11.2")

        controller.start_link_flap(near, 1, 1)
        assert controller.link_flap_running(near)
        for node in ("router1", "router2"):
            assert (
                runtime.exec(node, "test -e /tmp/link_flap_eth0.pid; echo $?").strip()
                == "1"
            )
            seen = runtime.exec(
                node,
                "for i in $(seq 1 16); do cat /sys/class/net/eth0/operstate; sleep 0.25; done | sort -u",
                timeout=15,
            )
            assert set(seen.split()) == {"up", "down"}, (node, seen)
        controller.stop_link_flap(near)
        for node in ("router1", "router2"):
            link = json.loads(runtime.exec(node, "ip -j link show dev eth0"))[0]
            assert "LOWER_UP" in link["flags"], (node, link["flags"])

        assert controller.set_corrupt("router1", "eth0", 5) == far
        assert controller.corrupt_configured(far)
        assert not controller.corrupt_configured(near)
        reverse_rate = _throughput(runtime, reverse=True)
        assert 0.5 < reverse_rate / native_rates[1] < 2
        assert "netem" not in runtime.exec("router1", "tc qdisc show dev eth0")
        controller.clear(far)
        assert ", 0% packet loss" in runtime.exec(
            "router1", "ping -c 2 -W 2 193.10.11.2"
        )

        assert (
            controller.set_tbf(
                "router1", "eth0", rate="30kbit", burst="64kb", limit="500kb"
            )
            == far
        )
        assert "tbf" in controller.qdisc(far)
        assert "tbf" not in runtime.exec("router1", "tc qdisc show dev eth0").lower()
        assert ", 0% packet loss" in runtime.exec(
            "router1", "ping -c 2 -W 2 193.10.11.2"
        )
        controller.clear(far)
        assert ", 0% packet loss" in runtime.exec(
            "router1", "ping -c 2 -W 2 193.10.11.2"
        )
        for reverse, baseline in zip((False, True), native_rates, strict=True):
            rate = _throughput(runtime, reverse=reverse)
            assert 0.5 < rate / baseline < 2, (reverse, baseline, rate)
        final = json.loads(runtime.exec("router1", "ip -j -s link show dev eth0"))[0]
        assert (
            controller.ingress_redirect(near),
            controller.ingress_redirect(far),
        ) == redirects
        for field in ("ifindex", "address", "mtu", "ifalias"):
            assert final.get(field) == before.get(field), field
        assert (
            final["stats64"]["tx"]["packets"] >= before["stats64"]["tx"]["packets"] + 8
        )
    finally:
        runtime.destroy()


@pytest.mark.skipif(not docker_available(), reason="Docker required for Kathara")
def test_bridge_slave_access_link() -> None:
    """Bridge-slave access ports stay on br0 while the host shapes traffic."""
    env = get_net_env_instance(
        "campus_lan", lab_name=f"test_access_{uuid4().hex[:10]}", topo_size="s"
    )
    runtime = KatharaRuntime(env)
    host, intf = "pc_1_1_1_1", "eth0"
    try:
        assert runtime.deploy()
        _wait_for_dhcp_host(runtime, host, intf)
        assert ", 0% packet loss" in runtime.exec(host, "ping -c 2 -W 2 10.200.0.3")
        controller = HostTcController(runtime)
        shared = controller.attachment_dev("backend_web_0", "eth0")
        assert controller.ingress_redirect(shared) is None
        dev = controller.set_corrupt(host, intf, 5)
        assert controller.corrupt_configured(dev)
        peer = _link_peer(env, host, intf)
        assert peer is not None
        peer_host, peer_intf = peer
        peer_link = json.loads(
            runtime.exec(peer_host, f"ip -j link show dev {peer_intf}")
        )[0]
        assert peer_link.get("master") == "br0"
        controller.clear(dev)
        assert ", 0% packet loss" in runtime.exec(host, "ping -c 2 -W 2 10.200.0.3")
    finally:
        runtime.destroy()
