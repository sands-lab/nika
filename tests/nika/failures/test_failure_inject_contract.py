"""Parametrized failure inject + ground-truth contract across backends.

Verify-only path: inject → ``verify_fault`` → ground truth. Does not call
``evaluate_symptom``.
"""

from __future__ import annotations

import shutil

import pytest

from nika.execution.env_start import start_net_env
from nika.execution.session_close import close_session
from nika.mcp.session_context import SESSION_ID_ENV
from nika.utils.session_id import resolve_session_tag
from tests.support.ci_depth import artifact_verify_only
from tests.support.failure_contract import (
    inject_and_assert_ground_truth,
    resolve_inject_params,
)
from tests.support.prerequisites import linux_vrf_available

pytestmark = [
    pytest.mark.integration,
    pytest.mark.nightly,
    pytest.mark.usefixtures("docker_daemon"),
]

HOST = "pc1"
INTF = "eth0"
LINK_PARAMS = {"host_name": HOST, "intf_name": INTF}

SIMPLE_BGP_FAILURES = {
    "link_down": LINK_PARAMS,
    "link_flap": LINK_PARAMS,
    "link_detach": LINK_PARAMS,
    "link_capacity_bottleneck": {
        **LINK_PARAMS,
        "rate": "200kbit",
        "burst": "64kb",
        "limit": "500kb",
    },
    "host_missing_ip": LINK_PARAMS,
    "host_incorrect_gateway": {"host_name": HOST},
    "bgp_missing_route_advertisement": None,
    "host_incorrect_ip": {"host_name": HOST},
}

CAMPUS_LAN_FAILURES = (
    "link_flap",
    "link_packet_corruption",
    "link_capacity_bottleneck",
    "host_incorrect_dns",
    "ospf_neighbor_missing",
    "dhcp_service_down",
    "dns_port_blocked",
    "mtu_mismatch",
)

LINK_FAILURES = (
    "link_flap",
    "link_packet_corruption",
    "link_capacity_bottleneck",
)

MIN3CLOS_FAILURES = (
    "link_down",
    "link_detach",
    "link_flap",
    "link_capacity_bottleneck",
    "bgp_acl_block",
    "bgp_asn_misconfig",
    "bgp_missing_route_advertisement",
    "host_static_blackhole",
)


def _kathara_cases():
    for failure, params in SIMPLE_BGP_FAILURES.items():
        yield pytest.param(
            "simple_bgp", None, failure, params, id=f"kathara-simple_bgp-{failure}"
        )
    for scenario, failures in (
        ("campus_lan", CAMPUS_LAN_FAILURES),
        ("enterprise_branch", LINK_FAILURES),
        ("p4_dc_gateway", LINK_FAILURES),
    ):
        for failure in failures:
            yield pytest.param(
                scenario, "s", failure, None, id=f"kathara-{scenario}-{failure}"
            )


def _check_injection(
    scenario: str,
    size: str | None,
    failure: str,
    params: dict[str, str] | None = None,
    *,
    backend: str | None = None,
) -> None:
    if params is None:
        params = resolve_inject_params(scenario, failure, topo_size=size or "")
    session_id = start_net_env(
        scenario, size, backend=backend, session_tag=resolve_session_tag(context="test")
    )
    with pytest.MonkeyPatch.context() as context:
        try:
            context.setenv(SESSION_ID_ENV, session_id)
            inject_and_assert_ground_truth(session_id, scenario, failure, dict(params))
        finally:
            close_session(session_id=session_id)


@pytest.mark.parametrize("scenario,size,failure,inject_params", list(_kathara_cases()))
def test_kathara_failure_inject_contract(
    scenario: str,
    size: str | None,
    failure: str,
    inject_params: dict[str, str] | None,
) -> None:
    if scenario == "enterprise_branch" and not linux_vrf_available():
        pytest.skip("Host kernel lacks Linux VRF (required by enterprise_branch)")
    if artifact_verify_only() and failure in {
        "link_detach",
        "link_packet_corruption",
    }:
        pytest.skip(f"{failure} is unreliable on shared artifact-depth runners")
    _check_injection(scenario, size, failure, inject_params)


@pytest.mark.parametrize(
    "failure", MIN3CLOS_FAILURES, ids=lambda f: f"clab-min3clos-{f}"
)
@pytest.mark.skipif(not shutil.which("clab"), reason="containerlab not installed")
def test_clab_failure_inject_contract(failure: str) -> None:
    _check_injection("min3clos", None, failure, backend="containerlab")
