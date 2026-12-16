"""Combo integration: mtu_mismatch + icmp_frag_needed_filter (PMTUD black hole)."""

from __future__ import annotations

import pytest

from nika.execution.presence import bound_injected_failure
from nika.failures.rca.inventory import link_peer
from nika.failures.support.benchmark_targets import attached_end_hosts
from nika.workflows.benchmark.inject_resolve import resolve_multi_inject_params
from tests.support.integration_base import IntegrationTestCase

pytestmark = pytest.mark.e2e


def _probe_endpoints(net_env, runtime, mtu_params: dict[str, str]) -> tuple[str, str]:
    """Return ``(src_host, dst_ip)`` whose routed path must egress the shrunk port."""
    router = mtu_params["host_name"]
    intf = mtu_params["intf_name"]
    peer = link_peer(net_env, router, intf)
    assert peer is not None, f"No link peer for {router}:{intf}"
    dst_host, dst_intf = peer
    dst_ip = runtime.get_host_ip(dst_host, dst_intf, with_prefix=False)
    assert dst_ip, f"No IPv4 address on {dst_host}:{dst_intf}"
    local_hosts = set(attached_end_hosts(net_env, router))
    src_host = next(
        (host for host in sorted(net_env.hosts or []) if host not in local_hosts),
        None,
    )
    assert src_host is not None, f"No remote client outside {router}"
    return src_host, dst_ip


@pytest.mark.usefixtures("docker_daemon")
class TestPmtuBlackholeComboDcClos(IntegrationTestCase):
    """Lower path MTU then drop Frag Needed on the same router → silent large-DF fail."""

    SCENARIO = "dc_clos"
    FAILURES = ["mtu_mismatch", "icmp_frag_needed_filter_misconfiguration"]

    def test_inject_behavior_restore_cleanup(self) -> None:
        from nika.probes.network import ping_df_probe, ping_mtu_blackhole

        params = resolve_multi_inject_params(self.FAILURES, self.SCENARIO, "s", seed=42)
        session_id = None
        try:
            session_id = self._start_env(self.SCENARIO, ["-s", "s"])
            self._assert_session_ready(session_id, self.SCENARIO)

            self._inject_multi_failure(self.FAILURES, params, session_id=session_id)
            self._assert_failure_injected(self.FAILURES, session_id=session_id)

            bound = bound_injected_failure(session_id)
            assert bound is not None
            runtime = bound[0].runtime
            src, dst = _probe_endpoints(
                bound[0].net_env, runtime, params["mtu_mismatch"]
            )

            small_ok, _, _ = ping_df_probe(runtime, src, dst, packet_size=64)
            large_ok, saw_frag, _ = ping_df_probe(runtime, src, dst, packet_size=1400)
            assert small_ok is True
            assert large_ok is False
            assert saw_frag is False
            assert ping_mtu_blackhole(runtime, src, dst) is True

            recovered = bound[0].recover_fault(bound[1])
            assert recovered["verified"], recovered
            assert bound[0].recover_fault(bound[1])["verified"]
            assert ping_df_probe(runtime, src, dst, packet_size=1400)[0]
        finally:
            if session_id is not None:
                self._close_session(session_id)
