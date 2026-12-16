"""Native BGP hijack inject fails when the origination never appears."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from nika.failures.security.bgp import BGPHijacking, BGPHijackingParams

pytestmark = pytest.mark.unit


def test_native_inject_fails_when_prefix_is_never_advertised(monkeypatch) -> None:
    ops = MagicMock()
    ops.profile = "sonic"
    ops.bgp_advertised_to.return_value = []
    monkeypatch.setattr(
        "nika.failures.security.bgp.native_fault_ops", lambda *a, **k: ops
    )
    monkeypatch.setattr("nika.failures.security.bgp.wait_until", lambda *a, **k: False)
    failure = BGPHijacking(None)
    failure.runtime = SimpleNamespace(backend="containerlab")
    failure.net_env = SimpleNamespace(
        backend="containerlab",
        machine_identities={"stuttgart": SimpleNamespace(capabilities=["sonic"])},
    )
    params = BGPHijackingParams(host_name="stuttgart", target_network="203.0.113.0/24")
    with pytest.raises(RuntimeError, match="did not advertise hijacked prefix"):
        failure.inject_fault(params)
    ops.originate_bgp_prefix.assert_called_once_with("203.0.113.0/24")


def test_native_origination_keeps_the_interface_of_the_routers_own_prefix(
    monkeypatch,
) -> None:
    from nika.net_env.utils.iosxr.fault_ops import IosxrFaultOps
    from nika.net_env.utils.routeros.fault_ops import RouterOsFaultOps

    xr = IosxrFaultOps(None, "r1")
    applied = []
    monkeypatch.setattr(
        xr, "_show", lambda _command: "interface Loopback0\n!\ninterface Loopback1\n!"
    )
    monkeypatch.setattr(xr, "bgp_asn", lambda: 65001)
    monkeypatch.setattr(xr, "_apply", lambda *lines: applied.extend(lines))
    xr.originate_bgp_prefix("203.0.113.0/24")
    assert applied[0] == "interface Loopback2"

    ros = RouterOsFaultOps(None, "r1")
    commands = []
    monkeypatch.setattr(
        ros,
        "_rows",
        lambda command: [{"name": "lo1"}] if "/interface/" in command else [],
    )
    monkeypatch.setattr(ros, "_origin_lists", dict)
    monkeypatch.setattr(ros, "_cli", lambda command: commands.append(command) or "")
    ros.originate_bgp_prefix("203.0.113.0/24")
    assert commands[0] == "/interface bridge add name=lo2 protocol-mode=none"
    assert any(command.endswith("interface=lo2") for command in commands)

    # The saved menus do not include the bridge, so recovery removes it itself.
    monkeypatch.setattr(
        "nika.net_env.utils.routeros.fault_ops.base.routeros_restore_script",
        lambda saved, current: "",
    )
    for _ in range(2):
        ros.restore_config("saved")
    assert commands.count('/interface bridge remove [find name="lo2"]') == 1


def test_bgp_paths_read_next_hops_with_frr_hostnames() -> None:
    """FRR with hostname capability prints ``<address>(<hostname>)`` next hops."""
    from nika.failures.security.bgp import _bgp_paths, _other_origin_seen

    output = (
        "BGP routing table entry for 203.0.115.0/24, version 9\n"
        "Paths: (2 available, best #1, table default)\n"
        "  Not advertised to any peer\n"
        "  Local\n"
        "    10.255.0.1(albany) (metric 20) from albany(10.255.0.1) (10.255.0.1)\n"
        "      Origin IGP, metric 0, localpref 100, valid, internal, best (Router ID)\n"
        "  Local\n"
        "    10.255.0.26(atlanta) (metric 20) from atlanta(10.255.0.2) (10.255.0.26)\n"
        "      Origin IGP, metric 0, localpref 100, valid, internal, multipath\n"
        "      Originator: 10.255.0.26, Cluster list: 10.255.0.1\n"
    )
    assert _bgp_paths(output) == [("10.255.0.1", True), ("10.255.0.26", False)]
    own = output.replace("    10.255.0.26(atlanta)", "    0.0.0.0(albany)").replace(
        "      Originator: 10.255.0.26, Cluster list: 10.255.0.1\n", ""
    )
    own = own.replace("    10.255.0.1(albany)", "    0.0.0.0(albany)")
    assert not _other_origin_seen(own)
