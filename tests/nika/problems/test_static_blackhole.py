"""Release 0.1.0's static blackhole drops the victim host's own network."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

from nika.problems.misconfigurations.bgp import StaticBlackHole, StaticBlackHoleParams


def test_blackhole_targets_the_victim_host_network(monkeypatch) -> None:
    monkeypatch.setattr(StaticBlackHole, "init_runtime", lambda *args, **kwargs: None)
    problem = StaticBlackHole("dc_clos")
    problem.runtime = SimpleNamespace(
        backend="kathara",
        get_connected_devices=lambda _: ["leaf_router_0_0", "client_0"],
        get_host_ip=lambda host, iface, **_: {
            ("client_0", "eth1"): "10.0.1.2/24",
        }.get((host, iface)),
        exec=Mock(return_value=""),
    )

    problem.inject_fault(StaticBlackHoleParams(host_name="leaf_router_0_0"))

    problem.runtime.exec.assert_called_once_with(
        "leaf_router_0_0", "ip route replace blackhole 10.0.1.0/24"
    )
