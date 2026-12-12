"""Native BGP hijack inject fails when the origination never appears."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from nika.problems.security.bgp import BGPHijacking, BGPHijackingParams

pytestmark = pytest.mark.unit


def test_native_inject_fails_when_prefix_is_never_advertised(monkeypatch) -> None:
    ops = MagicMock()
    ops.profile = "sonic"
    ops.bgp_advertised_to.return_value = []
    monkeypatch.setattr(
        "nika.problems.security.bgp.native_fault_ops", lambda *a, **k: ops
    )
    monkeypatch.setattr("nika.problems.security.bgp.wait_until", lambda *a, **k: False)
    problem = BGPHijacking(None)
    problem.runtime = SimpleNamespace(backend="containerlab")
    problem.net_env = SimpleNamespace(
        backend="containerlab",
        machine_identities={"stuttgart": SimpleNamespace(capabilities=["sonic"])},
    )
    params = BGPHijackingParams(host_name="stuttgart", target_network="203.0.113.0/24")
    with pytest.raises(RuntimeError, match="did not advertise hijacked prefix"):
        problem.inject_fault(params)
    ops.originate_bgp_prefix.assert_called_once_with("203.0.113.0/24")


def test_bgp_paths_read_next_hops_with_frr_hostnames() -> None:
    """FRR with hostname capability prints ``<address>(<hostname>)`` next hops."""
    from nika.problems.security.bgp import _bgp_paths, _other_origin_seen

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
