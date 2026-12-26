"""Scenario registry contract: canonical IDs and ISP profile wiring."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from nika.net_env.net_env_pool import (
    get_net_env_instance,
    resolve_scenario_id,
)

pytestmark = pytest.mark.unit


def test_only_canonical_scenario_ids_resolve() -> None:
    assert resolve_scenario_id("dc_clos") == "dc_clos"
    for legacy in ("dc_clos_service", "ospf_enterprise_dhcp"):
        with pytest.raises(ValueError):
            resolve_scenario_id(legacy)


def test_isp_rpki_abilene_named_scenario() -> None:
    env = get_net_env_instance("isp_abilene_ebgp_rpki", backend="kathara")
    assert env.LAB_NAME == "isp_abilene_ebgp_rpki"
    assert env.rpki is True
    assert str(env.topo) == "abilene"
    assert env.igp == "ospf"
    assert env.bgp_plan is not None
    assert env.bgp_plan.mode == "ebgp"
    assert env.bgp_plan.inventory.get("rpki") is True
    assert "routinator" in env.lab.machines
    from nika.mcp.registry import select_diagnosis_servers

    assert "kathara_frr_mcp_server" in select_diagnosis_servers(
        "isp_abilene_ebgp_rpki", backend="kathara"
    )


@pytest.mark.parametrize(
    ("scenario", "options", "backend"),
    [
        ("min3clos", {}, "containerlab"),
        ("dc_clos", {"topo_size": "s"}, "kathara"),
        ("isp_abilene", {"igp": "ospf", "bgp_mode": "ebgp"}, "kathara"),
        ("k8s_lab", {}, "kathara"),
    ],
)
def test_default_backend_and_inventory_are_available_offline(
    scenario, options, backend
):
    with patch(
        "Kathara.manager.Kathara.Kathara.get_instance",
        side_effect=AssertionError("Offline construction contacted Docker"),
    ):
        env = get_net_env_instance(scenario, **options)
        assert env.backend == backend
        assert env.get_topology()
        if scenario == "min3clos":
            assert type(env).__name__ == "ContainerlabMin3Clos"
