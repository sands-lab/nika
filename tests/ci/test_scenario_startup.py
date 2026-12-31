"""Kathara light-startup smoke: env run (default depth) then close."""

from __future__ import annotations

import os

import pytest

from nika.net_env.net_env_pool import scenario_requires_topo_size
from tests.ci.constants import CI_KATHARA_STARTUP_SCENARIOS
from tests.support.integration_base import IntegrationTestCase
from tests.support.prerequisites import linux_vrf_available

pytestmark = [
    pytest.mark.integration,
    pytest.mark.ci_smoke,
    pytest.mark.usefixtures("docker_daemon"),
]


def _selected_scenarios() -> list[str]:
    selected = os.environ.get("NIKA_CI_SCENARIO", "").strip()
    if selected:
        if selected not in CI_KATHARA_STARTUP_SCENARIOS:
            raise ValueError(
                f"Unknown NIKA_CI_SCENARIO={selected!r}; "
                f"expected one of {CI_KATHARA_STARTUP_SCENARIOS}"
            )
        return [selected]
    return list(CI_KATHARA_STARTUP_SCENARIOS)


@pytest.mark.parametrize("scenario", _selected_scenarios())
def test_kathara_scenario_light_startup(scenario: str) -> None:
    """Start fixed environments as declared and scalable ones at size s."""
    if scenario == "enterprise_branch" and not linux_vrf_available():
        pytest.skip("Linux VRF unavailable on this host")
    helper = IntegrationTestCase()
    args = ["-s", "s"] if scenario_requires_topo_size(scenario) else []
    session_id = helper._start_env(scenario, args)
    try:
        helper._assert_session_ready(session_id, scenario)
    finally:
        helper._close_session(session_id)
